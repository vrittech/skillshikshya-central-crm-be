"""Actions: what a call or follow-up ended with (LeadAction, Settings › Actions).

apply() makes it the lead's action, with its effect:
- Not interested / Interested in next batch: the lead moves off New and
  Responded onto that tab (parked.py); Not interested also cancels its
  pending follow-ups.
- Any other action on a lead set aside that way brings it back to Responded.
- Enrolled: nothing here; the app opens Convert to student. A lead that
  becomes a student gets the Enrolled action (on_converted).
Every change is in the lead's history: moving to a tab as "Moved to ...",
the rest as an Action row.
"""
from django.utils import timezone

from apps.lead import parked
from apps.lead.models import Lead, LeadAction, LeadChange

SETS_ASIDE = (LeadAction.Kind.NOT_INTERESTED, LeadAction.Kind.NEXT_BATCH)


def apply(lead, action, *, user):
    if action is None:
        return lead
    moves = action.kind in SETS_ASIDE and not lead.is_converted and lead.parked_as != action.kind
    if lead.action_id != action.pk:
        was = lead.action.name if lead.action_id else ''
        lead.action = action
        lead.action_at = timezone.now()
        lead.action_by = user
        lead.save(update_fields=['action', 'action_at', 'action_by', 'lead_score'])
        if not moves:
            LeadChange.objects.create(
                lead=lead, field=LeadChange.Field.ACTION, from_value=was, to_value=action.name, changed_by=user,
            )
    if moves:
        parked.park(lead, as_=action.kind, user=user)
    elif action.kind not in SETS_ASIDE and lead.parked_as:
        parked.unpark(lead, user=user)
    lead.mark_responded()
    return lead


def clear(lead, *, user, record=True):
    """No action: the lead leaves its action's tab."""
    if lead.action_id is None:
        return lead
    was = lead.action.name
    lead.action = None
    lead.action_at = timezone.now()
    lead.action_by = user
    lead.save(update_fields=['action', 'action_at', 'action_by', 'lead_score'])
    if record:
        LeadChange.objects.create(lead=lead, field=LeadChange.Field.ACTION, from_value=was, changed_by=user)
    return lead


def enrolled_action(workspace_id):
    return LeadAction._base_manager.filter(
        workspace_id=workspace_id, kind=LeadAction.Kind.ENROLLED,
    ).order_by('position', 'id').first()


def on_converted(lead, *, user):
    """A lead that became a student gets the Enrolled action, when there is one."""
    action = enrolled_action(lead.workspace_id)
    if action is not None and lead.action_id != action.pk:
        apply(Lead._base_manager.get(pk=lead.pk), action, user=user)


def remove(action):
    """Delete an action: its leads lose it, and those it set aside go back to Responded."""
    if action.kind in SETS_ASIDE:
        for lead in Lead._base_manager.filter(action=action, parked_as=action.kind):
            parked.clear(lead)
            lead.save(update_fields=['parked_as', 'parked_at', 'parked_by', 'lead_score'])
    action.delete()
