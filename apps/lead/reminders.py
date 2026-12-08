"""Daily payment reminders.

Every morning each unpaid due date is checked once. It gets the step it has
reached: an email a few days before, an email from the due day, an overdue
email, and in the end a call follow-up for the counselor. Each step goes out
once per due date (see ReminderLog). Reminders are off until they are turned
on, with their days, in Email templates › Automatic › Payment reminder
(ReminderConfig). The email is apps.lead.emails.payment_reminder, kept in
EmailLog like the other emails; staff can also send one by hand.
"""
import logging
from collections import defaultdict
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone

from apps.global_config.models import EmailLog
from apps.lead.followup_time import skip_day_off
from apps.lead.models import (
    Enrollment, FollowUp, Payment, Placement, PaymentPlan, ReminderConfig, ReminderLog,
)
from apps.lead.services import due_rows

logger = logging.getLogger(__name__)

NEPAL_TZ = ZoneInfo('Asia/Kathmandu')
Step = ReminderLog.Step



def step_for(days_late, config):
    """The step a due date has reached, or None. days_late < 0 means not due yet."""
    if days_late >= config.call_days:
        return Step.CALL
    if days_late >= config.late_days:
        return Step.LATE
    if days_late >= 0:
        return Step.DUE_TODAY
    if -days_late <= config.days_before:
        return Step.BEFORE_DUE
    return None


def _enrollments():
    """Enrollments that can owe money and have due dates, ready for due_rows()."""
    from apps.course.money import _per_enrollment

    # Subqueries, not joins: joining the plans and the payments together
    # would count each payment once per plan.
    return (
        Enrollment.objects.filter(
            Exists(PaymentPlan.objects.filter(enrollment=OuterRef('pk'))),
            status__in=Enrollment.SEAT_STATUSES,
        )
        .select_related('lead', 'lead__assigned_counselor', 'student', 'course')
        .annotate(paid_total=_per_enrollment(Payment.objects.filter(status=Payment.Status.SUCCESSFUL)))
        .prefetch_related(
            'adjustments',
            Prefetch('payment_plans', queryset=PaymentPlan.objects.prefetch_related('installments')),
            Prefetch('placements', queryset=Placement.objects.order_by('-created_at', '-id')),
            Prefetch(
                'reminders',
                queryset=ReminderLog.objects.exclude(status=ReminderLog.Status.FAILED),
                to_attr='done_reminders',
            ),
        )
    )


def _is_paused(enrollment):
    if enrollment.current_batch_id:
        return False
    placements = list(enrollment.placements.all())
    return bool(placements) and placements[0].kind == Placement.Kind.PAUSE


def plan_reminders(enrollment, *, today, config):
    """What this enrollment should get today: a list of {due_on, amount, days_late, step}."""
    if _is_paused(enrollment):
        return []
    done = {(r.due_on, r.step) for r in enrollment.done_reminders}
    left_by_day = defaultdict(Decimal)
    for row in due_rows(enrollment, today=today, paid=enrollment.paid_total):
        if row['left'] > 0 and row['due_on'] is not None:
            left_by_day[row['due_on']] += row['left']

    due = []
    for day, amount in sorted(left_by_day.items()):
        days_late = (today - day).days
        step = step_for(days_late, config)
        if step and (day, step) not in done:
            due.append({'due_on': day, 'amount': amount, 'days_late': days_late, 'step': step})
    return due


def _reserve(enrollment, item, *, channel, sent_to):
    """Write the log row first, so two runs can't send the same step twice."""
    try:
        with transaction.atomic():
            return ReminderLog.objects.create(
                enrollment=enrollment,
                due_on=item['due_on'],
                amount=item['amount'],
                step=item['step'],
                channel=channel,
                sent_to=sent_to,
            )
    except IntegrityError:
        return None


def _finish(logs, status, *, error='', followup=None):
    ReminderLog.objects.filter(pk__in=[log.pk for log in logs]).update(
        status=status, error=error, followup=followup,
    )


def _recipient(enrollment):
    student = enrollment.student
    return (student.email if student and student.email else None) or enrollment.lead.email


def _days(n):
    return f'{n} {"day" if n == 1 else "days"}'


def _line(item):
    """One due date as text, e.g. 'NPR 10,000 due on 15 Dec 2026 (7 days late)'."""
    amount = f'NPR {item["amount"]:,.0f}'
    day = item['due_on'].strftime('%-d %b %Y')
    if item['days_late'] > 0:
        return f'{amount} due on {day} ({_days(item["days_late"])} late)'
    if item['days_late'] == 0:
        return f'{amount} due today, {day}'
    return f'{amount} due on {day}'


def _send_email(enrollment, items):
    from apps.lead.emails import payment_reminder

    to = _recipient(enrollment)
    logs = [
        log for log in (
            _reserve(enrollment, item, channel=ReminderLog.Channel.EMAIL, sent_to=to or '')
            for item in items
        ) if log
    ]
    if not logs:
        return
    if not to:
        _finish(logs, ReminderLog.Status.SKIPPED, error='No email address.')
        return
    email = payment_reminder(enrollment, items)
    if email.status == EmailLog.Status.SENT:
        _finish(logs, ReminderLog.Status.SENT)
    else:
        # A failed step is tried again tomorrow.
        logger.warning('Payment reminder to %s failed: %s', to, email.error)
        _finish(logs, ReminderLog.Status.FAILED, error=(email.error or 'Not sent.')[:1000])


def _make_call(enrollment, items):
    counselor = enrollment.lead.assigned_counselor
    logs = [
        log for log in (
            _reserve(
                enrollment, item, channel=ReminderLog.Channel.FOLLOW_UP,
                sent_to=counselor.name if counselor else '',
            )
            for item in items
        ) if log
    ]
    if not logs:
        return
    # Due now, or on Sunday when the job runs on a Saturday.
    when = skip_day_off(timezone.now())
    followup = FollowUp.objects.create(
        lead=enrollment.lead,
        enrollment=enrollment,
        assigned_to=counselor,
        scheduled_at=when,
        reminder_at=when,  # the follow-up reminder job tells the counselor
        purpose=f'Payment late ({enrollment.course.name}): '
                + '; '.join(_line(item) for item in items),
    )
    _finish(logs, ReminderLog.Status.SENT, followup=followup)


def send_payment_reminders(*, today=None, dry_run=False, config=None):
    """Run today's reminders. Returns what was (or, with dry_run, would be) sent."""
    config = config or ReminderConfig.load()
    today = today or timezone.now().astimezone(NEPAL_TZ).date()
    report = []
    for enrollment in _enrollments():
        items = plan_reminders(enrollment, today=today, config=config)
        if not items:
            continue
        report += [{**item, 'enrollment': enrollment.id} for item in items]
        if dry_run:
            continue
        emails = [item for item in items if item['step'] != Step.CALL]
        calls = [item for item in items if item['step'] == Step.CALL]
        if emails:
            _send_email(enrollment, emails)
        if calls:
            _make_call(enrollment, calls)
    return report


def items_now(enrollment, *, today=None):
    """What a reminder sent by hand lists: every unpaid amount due by today, else the next one.

    An amount with no due date (no payment plan) is due now.
    """
    today = today or timezone.now().astimezone(NEPAL_TZ).date()
    left_by_day = defaultdict(Decimal)
    for row in due_rows(enrollment, today=today):
        if row['left'] > 0:
            left_by_day[row['due_on']] += row['left']
    items = [
        {'due_on': day, 'amount': amount, 'days_late': (today - day).days if day else 0}
        for day, amount in left_by_day.items()
    ]
    due = [item for item in items if item['days_late'] >= 0]
    if due:
        return sorted(due, key=lambda item: (item['due_on'] is not None, item['due_on']))
    upcoming = sorted(items, key=lambda item: item['due_on'])
    return upcoming[:1]


def send_now(enrollment, *, user):
    """Send the student a reminder now, by hand. Returns the EmailLog row, or None when nothing is due."""
    from apps.lead.emails import payment_reminder

    items = items_now(enrollment)
    if not items:
        return None
    return payment_reminder(enrollment, items, user=user)
