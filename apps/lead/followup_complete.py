"""Complete a follow-up and say what comes next, in one step.

What comes next (`next`) is one of:
- follow_up: a new follow-up, for the same person and purpose unless given;
- dead:      the lead moves to Dead leads with a reason;
- student:   the page opens Convert to student after this (nothing more here);
- not_interested / next_batch: the lead moves to that tab (apps/lead/parked.py);
- done:      nothing more.

An action (`action`, apps/lead/actions.py) can be picked too, e.g. Seems
interested; Not interested and next-batch actions move the lead the same way.
The lead's status can change at the same time, the way a call's outcome
sets it. Talk time (`talk_seconds`) logs a call of that length, charged to the
caller's call minutes like Log call. Every part shows in the lead's history.
All of it is saved, or none.
"""
from dataclasses import dataclass

from django.utils import timezone

from apps.lead import actions, dead, parked
from apps.lead.followup_time import reminder_for
from apps.lead.models import FollowUp, Lead, LeadAction, LeadCall
from apps.lead.services import ActionRefused

FOLLOW_UP, DEAD, STUDENT, DONE = 'follow_up', 'dead', 'student', 'done'
NOT_INTERESTED, NEXT_BATCH = parked.NOT_INTERESTED.value, parked.NEXT_BATCH.value
PARK = (NOT_INTERESTED, NEXT_BATCH)
NEXT_CHOICES = [
    (FOLLOW_UP, 'Next follow-up'), (NOT_INTERESTED, 'Not interested'),
    (NEXT_BATCH, 'Interested in next batch'), (STUDENT, 'Convert to student'),
    (DEAD, 'Move to Dead leads'), (DONE, 'Nothing more'),
]
OPEN = (FollowUp.Status.PENDING, FollowUp.Status.MISSED)


@dataclass
class Completed:
    followup: FollowUp
    next_followup: FollowUp | None
    lead: Lead


def complete(followup, *, user, next=DONE, notes='', status=None, scheduled_at=None,
             reminder_at=None, purpose=None, dead_reason='', talk_seconds=0, action=None):
    if followup.status not in OPEN:
        raise ActionRefused('This follow-up is already closed.')
    lead = Lead.objects.get(pk=followup.lead_id)
    if next in (DEAD, STUDENT, *PARK) and lead.is_converted:
        raise ActionRefused('This lead is already a student.')

    followup.status = FollowUp.Status.COMPLETED
    followup.completed_at = timezone.now()
    if notes and notes.strip():
        followup.notes = notes.strip()
    followup.updated_by = user
    followup.save()

    if talk_seconds:
        _log_call(lead, user=user, seconds=talk_seconds, notes=followup.notes, phone=followup.phone)

    lead.refresh_from_db()
    if status is not None and status.pk != lead.status_id:
        lead.status = status
        lead._changed_by = user
        lead.save(update_fields=['status', 'lead_score'])

    if action is None and next in PARK:
        # The old way to say it: the action of that kind, if there is one.
        action = lead.action if lead.action and lead.action.kind == next else (
            LeadAction._base_manager.filter(workspace_id=lead.workspace_id, kind=next).order_by('position', 'id').first()
        )
    if action is not None:
        actions.apply(lead, action, user=user)
        lead.refresh_from_db()

    created = None
    if next == FOLLOW_UP:
        assignee = followup.assigned_to if followup.assigned_to and followup.assigned_to.is_active else None
        created = FollowUp.objects.create(
            lead=lead,
            scheduled_at=scheduled_at,
            reminder_at=reminder_at or reminder_for(scheduled_at),
            purpose=(purpose.strip() if purpose and purpose.strip() else followup.purpose),
            assigned_to=assignee,
            phone=followup.phone,
            created_by=user,
        )
        lead.mark_responded()
    elif next == DEAD:
        dead.mark_dead(lead, reason=dead_reason.strip(), user=user)
    elif next in PARK and lead.parked_as != next and not lead.is_converted:
        parked.park(lead, as_=next, user=user)

    lead.refresh_from_db()
    return Completed(followup=followup, next_followup=created, lead=lead)


def _log_call(lead, *, user, seconds, notes, phone=''):
    """The call this follow-up was (on its number): charged to the caller's call minutes, like Log call."""
    from apps.callminutes.services import charge_for_call

    now = timezone.now()
    charge_for_call(user, seconds, lambda: LeadCall.objects.create(
        lead=lead, call_timestamp=now, direction=LeadCall.Direction.OUTBOUND,
        caller=user.name or user.email, phone_number=(phone or lead.phone or '')[:20],
        duration_seconds=seconds, notes=notes or None, created_by=user,
    ))
    if lead.last_contact_at is None or now > lead.last_contact_at:
        Lead._base_manager.filter(pk=lead.pk).update(last_contact_at=now)
    lead.mark_responded()
