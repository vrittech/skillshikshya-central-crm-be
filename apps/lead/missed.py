"""Missed follow-ups move to the next working day.

The working day ends at 6 PM (business_day.py). A follow-up still open then
is missed: it moves to the next working day at the same time of day (Saturday
is skipped, a day with no time stays a day with no time), and it keeps a
mark: how many times it was missed and the day it was first due. Its owner
gets a "Missed follow-up" alert, unless the timed alert already went out.

A follow-up set for after 6 PM is missed once its own time has passed. One
added for today after 6 PM is for the next working day.
The job runs every 5 minutes (tasks.carry_over_missed_followups_task), so a
follow-up left from a day the job was down moves too.
"""
from datetime import datetime, timedelta

from django.utils import timezone

from apps.lead import business_day
from apps.lead.followup_time import NEPAL, describe_due, is_any_time, reminder_for


def deadline(scheduled_at, set_at=None):
    """When a follow-up due at `scheduled_at` counts as missed.

    One set (`set_at`) after that is for the working day it was set on: a
    follow-up for "today" set at 7 PM is missed at 6 PM tomorrow.
    """
    local = scheduled_at.astimezone(NEPAL)
    day_end = datetime.combine(local.date(), business_day.DAY_END, tzinfo=NEPAL)
    due = day_end if is_any_time(scheduled_at) or local <= day_end else scheduled_at
    if set_at is not None and set_at >= due:
        return business_day.end_of(business_day.day_of(set_at))
    return due


def moved_to(scheduled_at, now):
    """The same time of day on the next working day that is still to come."""
    local = scheduled_at.astimezone(NEPAL)
    day = max(business_day.today(now), local.date() + timedelta(days=1))
    day = business_day.next_working_day(day)
    return datetime.combine(day, local.timetz().replace(tzinfo=None), tzinfo=NEPAL)


def carry_over(now=None):
    """Move every missed follow-up on; returns how many moved."""
    from apps.lead.models import FollowUp, Notification
    from apps.lead.tasks import followup_link
    from apps.workspace.context import use_workspace

    now = now or timezone.now()
    # Nothing due after today can be missed yet.
    tomorrow = datetime.combine(now.astimezone(NEPAL).date() + timedelta(days=1), datetime.min.time(), tzinfo=NEPAL)
    candidates = FollowUp.objects.filter(
        status=FollowUp.Status.PENDING, scheduled_at__lt=tomorrow, lead__is_deleted=False,
    ).select_related('lead', 'assigned_to', 'lead__assigned_counselor')

    moved = 0
    for fup in candidates:
        if deadline(fup.scheduled_at, fup.updated_at) > now:
            continue
        was = fup.scheduled_at
        fup.scheduled_at = moved_to(was, now)
        fup.reminder_at = reminder_for(fup.scheduled_at)
        fup.reminder_sent = False
        fup.missed_count += 1
        fup.missed_since = fup.missed_since or was.astimezone(NEPAL).date()
        # The timed alert may have gone out already; else the one below is for this miss.
        alerted = fup.missed_alert_for == was
        fup.missed_alert_for = was
        fup.save(update_fields=[
            'scheduled_at', 'reminder_at', 'reminder_sent', 'missed_count', 'missed_since',
            'missed_alert_for', 'updated_at',
        ])
        moved += 1
        user = fup.assigned_to or fup.lead.assigned_counselor
        if alerted or user is None or not user.is_active:
            continue
        detail = f' ({fup.purpose.strip()})' if (fup.purpose or '').strip() else ''
        with use_workspace(fup.lead.workspace_id):
            Notification.objects.create(
                recipient=user,
                kind=Notification.Kind.FOLLOWUP_MISSED,
                title='Missed follow-up',
                message=(
                    f'Follow-up with {fup.lead.display_name} ({fup.lead.reference_number}) '
                    f'was due {describe_due(was)}{detail}. It moved to {describe_due(fup.scheduled_at)}.'
                ),
                link=followup_link(fup),
            )
    return moved
