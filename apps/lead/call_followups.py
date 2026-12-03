"""A call's "next follow-up" becomes a real follow-up, so it shows on the Follow-ups page.

It goes to the lead's counselor (or whoever logged the call), with a reminder
an hour before (or that morning, for a day with no time; see followup_time.py),
like one scheduled by hand. Editing the call moves it; clearing the date
cancels it.
"""
from rest_framework.exceptions import ValidationError

from apps.lead.followup_time import reminder_for
from apps.lead.models import FollowUp
from apps.lead.serializers import check_assignee


def _owner(call, user):
    counselor = call.lead.assigned_counselor
    if counselor is not None:
        try:
            check_assignee(counselor, call.branch, 'assigned_to')
            return counselor
        except ValidationError:
            pass
    return user


def sync_call_followup(call, user):
    """Create, move or cancel the follow-up the call asks for. Returns it, or None."""
    followup = call.followups.filter(status=FollowUp.Status.PENDING).order_by('-created_at').first()
    when = call.next_followup_at
    if when is None:
        if followup is not None:
            followup.status = FollowUp.Status.CANCELLED
            followup.updated_by = user
            followup.save(update_fields=['status', 'updated_by', 'updated_at'])
        return None
    purpose = (call.next_action or '').strip() or None
    if followup is None:
        return FollowUp.objects.create(
            lead=call.lead, call=call, scheduled_at=when, reminder_at=reminder_for(when),
            assigned_to=_owner(call, user), purpose=purpose, branch=call.branch, created_by=user,
        )
    if followup.scheduled_at != when:
        followup.scheduled_at = when
        followup.reminder_at = reminder_for(when)
        followup.reminder_sent = False
    followup.purpose = purpose
    followup.updated_by = user
    followup.save()
    return followup
