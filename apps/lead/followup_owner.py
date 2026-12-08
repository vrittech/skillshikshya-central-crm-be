"""Who may change a follow-up, and the lead history row for each change.

Only the person a follow-up is assigned to completes, moves, cancels, edits or
deletes it. Anyone else who may edit follow-ups takes it over first (it is
then theirs), and may also hand it to someone else. Every change a person
makes writes a LeadChange row, so no one changes another person's follow-up
without it showing in the lead's history. An unassigned follow-up is taken
over first too.

Jobs (the missed follow-up mover, reminders, Dead leads, transfer) don't come
through here.
"""
from rest_framework.exceptions import PermissionDenied

from apps.lead.followup_time import describe_due
from apps.lead.models import FollowUp, LeadChange

OWNER_NEEDED = 'followup_owner_needed'
Field = LeadChange.Field


def check_owner(followup, user, doing='change'):
    """Stop anyone but the follow-up's person: they take it over first."""
    if followup.assigned_to_id is not None and followup.assigned_to_id == user.pk:
        return
    owner = followup.assigned_to.name if followup.assigned_to_id else None
    detail = (
        f'{owner} has this follow-up. Take it over to {doing} it.' if owner
        else f'Take this follow-up over to {doing} it.'
    )
    raise PermissionDenied({'detail': detail, 'code': OWNER_NEEDED, 'owner': owner})


def snapshot(followup):
    """What the history compares against: take it before changing the follow-up."""
    return {
        'assigned_to_id': followup.assigned_to_id,
        'owner': followup.assigned_to.name if followup.assigned_to_id else '',
        'scheduled_at': followup.scheduled_at,
        'status': followup.status,
        'purpose': (followup.purpose or '').strip(),
    }


def _status_name(status):
    return FollowUp.Status(status).label


def record(followup, before, user, *, deleted=False):
    """A history row for each thing that changed since `before` (see snapshot)."""
    now = snapshot(followup)
    rows = []
    if now['assigned_to_id'] != before['assigned_to_id']:
        took = now['assigned_to_id'] is not None and now['assigned_to_id'] == user.pk
        rows.append((Field.FOLLOWUP_TAKEN if took else Field.FOLLOWUP_OWNER, before['owner'], now['owner']))
    if now['scheduled_at'] != before['scheduled_at']:
        rows.append((Field.FOLLOWUP_DUE, describe_due(before['scheduled_at']), describe_due(now['scheduled_at'])))
    if deleted:
        rows.append((Field.FOLLOWUP_STATUS, _status_name(before['status']), 'Deleted'))
    elif now['status'] != before['status'] and now['status'] != FollowUp.Status.COMPLETED:
        # Done has its own "Follow-up done" row in the history.
        rows.append((Field.FOLLOWUP_STATUS, _status_name(before['status']), _status_name(now['status'])))
    if now['purpose'] != before['purpose']:
        rows.append((Field.FOLLOWUP_PURPOSE, before['purpose'][:255], now['purpose'][:255]))
    note = now['purpose'] or before['purpose']
    for field, old, new in rows:
        LeadChange.objects.create(
            lead_id=followup.lead_id, field=field, from_value=old or '', to_value=new or '',
            note=note, changed_by=user,
        )
    return len(rows)
