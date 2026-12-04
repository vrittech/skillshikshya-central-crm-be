"""Dead leads: off the New and Responded tabs, onto the Dead leads tab, with a reason.

Marking a lead dead cancels its pending follow-ups, so nobody is reminded to
call it. Bringing it back puts it on Responded. Both are kept in the lead's
history as LeadChange rows.
"""
from django.utils import timezone

from apps.lead import parked
from apps.lead.models import FollowUp, LeadChange
from apps.lead.services import ActionRefused


def mark_dead(lead, *, reason, user):
    if lead.is_converted:
        raise ActionRefused('A student cannot be moved to Dead leads.')
    if lead.dead_at is not None:
        raise ActionRefused('This lead is already in Dead leads.')
    lead.dead_at = timezone.now()
    lead.dead_reason = reason
    lead.dead_by = user
    # Off Not interested / next batch too: brought back, it goes to Responded.
    parked.clear(lead)
    lead.save(update_fields=[
        'dead_at', 'dead_reason', 'dead_by', 'parked_as', 'parked_at', 'parked_by', 'lead_score',
    ])
    FollowUp.objects.filter(lead=lead, status=FollowUp.Status.PENDING).update(
        status=FollowUp.Status.CANCELLED, updated_by=user, updated_at=timezone.now(),
    )
    lead.sync_followup_dates()
    LeadChange.objects.create(lead=lead, field=LeadChange.Field.DEAD, to_value=reason, changed_by=user)
    return lead


def bring_back(lead, *, user):
    if lead.dead_at is None:
        raise ActionRefused('This lead is not in Dead leads.')
    reason = lead.dead_reason
    lead.dead_at = None
    lead.dead_reason = ''
    lead.dead_by = None
    lead.save(update_fields=['dead_at', 'dead_reason', 'dead_by', 'lead_score'])
    lead.mark_responded()
    LeadChange.objects.create(lead=lead, field=LeadChange.Field.DEAD, from_value=reason, changed_by=user)
    return lead
