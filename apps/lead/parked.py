"""Not interested and Interested in next batch: two lead tabs beside Dead leads.

Either one takes the lead off the New and Responded tabs and onto its own
tab. Not interested also cancels the lead's pending follow-ups, so nobody is
reminded to call it; a next-batch lead keeps any it has. Bringing the lead
back puts it on Responded. Both are kept in the lead's history.
"""
from django.utils import timezone

from apps.lead.models import FollowUp, Lead, LeadChange
from apps.lead.services import ActionRefused

NOT_INTERESTED, NEXT_BATCH = Lead.Parked.NOT_INTERESTED, Lead.Parked.NEXT_BATCH


def park(lead, *, as_, user):
    label = Lead.Parked(as_).label
    if lead.is_converted:
        raise ActionRefused(f'A student cannot be moved to {label}.')
    if lead.parked_as == as_:
        raise ActionRefused(f'This lead is already in {label}.')
    was = lead.get_parked_as_display() if lead.parked_as else ''
    lead.parked_as = as_
    lead.parked_at = timezone.now()
    lead.parked_by = user
    lead.save(update_fields=['parked_as', 'parked_at', 'parked_by', 'lead_score'])
    if as_ == NOT_INTERESTED:
        FollowUp.objects.filter(lead=lead, status=FollowUp.Status.PENDING).update(
            status=FollowUp.Status.CANCELLED, updated_by=user, updated_at=timezone.now(),
        )
        lead.sync_followup_dates()
    lead.mark_responded()
    LeadChange.objects.create(
        lead=lead, field=LeadChange.Field.PARKED, from_value=was, to_value=label, changed_by=user,
    )
    return lead


def unpark(lead, *, user):
    """Take the lead back to Responded."""
    if not lead.parked_as:
        raise ActionRefused('This lead is not set aside.')
    was = lead.get_parked_as_display()
    clear(lead)
    lead.save(update_fields=['parked_as', 'parked_at', 'parked_by', 'lead_score'])
    lead.mark_responded()
    LeadChange.objects.create(lead=lead, field=LeadChange.Field.PARKED, from_value=was, changed_by=user)
    return lead


def clear(lead):
    """Forget the tab (not saved): the lead moves to Dead leads or back to Responded."""
    lead.parked_as = ''
    lead.parked_at = None
    lead.parked_by = None
