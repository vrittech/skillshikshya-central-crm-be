import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail
from django.utils import timezone

from apps.global_config.mailer import render_email
from apps.workspace.context import use_workspace

NEPAL_TZ = ZoneInfo('Asia/Kathmandu')
logger = logging.getLogger(__name__)


def followup_link(fup):
    """Opens the follow-up in its side panel on the Follow-ups page."""
    return f'/follow-ups?followup={fup.pk}&lead={fup.lead_id}'


@shared_task
def send_followup_reminders_task():
    from apps.lead.models import FollowUp

    now = timezone.now()
    window_start = now - timedelta(minutes=5)

    followups = FollowUp.objects.filter(
        status='pending',
        reminder_at__gte=window_start,
        reminder_at__lte=now,
        reminder_sent=False,
    ).select_related('lead', 'assigned_to', 'lead__assigned_counselor')

    for fup in followups:
        user = fup.assigned_to or fup.lead.assigned_counselor
        if not user:
            continue
        # The notification and email belong to the lead's workspace (its email account).
        with use_workspace(fup.lead.workspace_id):
            _remind(fup, user)


def _remind(fup, user):
    """The in-app notification and the email for one follow-up reminder."""
    from apps.lead.followup_time import is_any_time
    from apps.lead.models import FollowUp
    from apps.lead.models import Notification

    any_time = is_any_time(fup.scheduled_at)
    local_scheduled = fup.scheduled_at.astimezone(NEPAL_TZ).strftime(
        '%Y-%m-%d' if any_time else '%Y-%m-%d %H:%M',
    )
    Notification.objects.create(
        recipient=user,
        kind=Notification.Kind.FOLLOWUP_REMINDER,
        title='Follow-up Reminder',
        message=(
            f'Follow-up for {fup.lead.display_name} ({fup.lead.reference_number}) is due on {local_scheduled}.'
            if any_time else
            f'Follow-up for {fup.lead.display_name} '
            f'({fup.lead.reference_number}) is scheduled at {local_scheduled} (Nepal Time).'
        ),
        link=followup_link(fup),
    )

    if user.email:
        from apps.lead.emails import lead_link

        lead_url = lead_link(fup.lead)
        html_message, _ = render_email('lead/emails/followup_reminder_email.html', {
            'user_name': user.name,
            'lead_name': fup.lead.display_name,
            'scheduled_at': local_scheduled,
            'lead_url': lead_url,
            'rows': [
                ('Lead', fup.lead.display_name),
                ('Reference', fup.lead.reference_number),
                ('Phone', fup.lead.phone),
                ('When', f'{local_scheduled} (any time)' if any_time else f'{local_scheduled} (Nepal time)'),
                ('Purpose', fup.purpose or ''),
            ],
        })
        send_mail(
            'Follow-up Reminder - Skill Shikshya CRM',
            f'Reminder: Follow-up with {fup.lead.display_name} ({fup.lead.reference_number}) on {local_scheduled}.',
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            html_message=html_message,
            fail_silently=False,
        )

    FollowUp.objects.filter(pk=fup.pk).update(reminder_sent=True)


# A follow-up still open this long after its time counts as missed.
MISSED_AFTER = timedelta(minutes=15)
# Older misses get no alert (the job was down, or the feature was new).
MISSED_LOOKBACK = timedelta(days=1)


@shared_task
def send_missed_followup_alerts_task():
    """Every 5 minutes (beat): an in-app alert for each follow-up whose time has passed while it is still open.

    It goes to the follow-up's owner (else the lead's counselor), once for each
    due time: moving the follow-up to a new time can alert again. The web app
    plays a sound for these. A follow-up with no time gets its alert at 6 PM,
    when it moves to the next working day (missed.py). Nothing is emailed.
    """
    from django.db.models import F

    from apps.lead.models import FollowUp

    now = timezone.now()
    followups = FollowUp.objects.filter(
        status=FollowUp.Status.PENDING,
        scheduled_at__lte=now - MISSED_AFTER,
        scheduled_at__gte=now - MISSED_AFTER - MISSED_LOOKBACK,
        lead__is_deleted=False,
    ).exclude(
        missed_alert_for=F('scheduled_at'),
    ).select_related('lead', 'assigned_to', 'lead__assigned_counselor')

    sent = 0
    for fup in followups:
        user = fup.assigned_to or fup.lead.assigned_counselor
        if user is not None and user.is_active:
            with use_workspace(fup.lead.workspace_id):
                _alert_missed(fup, user)
            sent += 1
        FollowUp.objects.filter(pk=fup.pk).update(missed_alert_for=fup.scheduled_at)
    return sent


@shared_task
def carry_over_missed_followups_task():
    """Every 5 minutes (beat): follow-ups still open at 6 PM move to the next working day (missed.py)."""
    from apps.lead.missed import carry_over

    return carry_over()


def _alert_missed(fup, user):
    from apps.lead.followup_time import describe_due
    from apps.lead.models import Notification

    detail = f' ({fup.purpose.strip()})' if (fup.purpose or '').strip() else ''
    Notification.objects.create(
        recipient=user,
        kind=Notification.Kind.FOLLOWUP_MISSED,
        title='Missed follow-up',
        message=(
            f'Follow-up with {fup.lead.display_name} ({fup.lead.reference_number}) '
            f'was due {describe_due(fup.scheduled_at)}{detail}.'
        ),
        link=followup_link(fup),
    )


@shared_task
def send_payment_reminders_task():
    """Daily at 09:00 Nepal time, for each workspace that has payment reminders on."""
    from apps.lead.models import ReminderConfig
    from apps.lead.reminders import send_payment_reminders
    from apps.workspace.models import Workspace

    sent = 0
    for workspace_id in Workspace.objects.values_list('id', flat=True):
        with use_workspace(workspace_id):
            config = ReminderConfig.load()
            if config.is_active:
                sent += len(send_payment_reminders(config=config))
    return sent


@shared_task(
    autoretry_for=(Exception,),
    retry_backoff=30,        # wait 30s, then 60s, 120s, ... between tries
    retry_backoff_max=3600,  # never wait more than an hour
    retry_jitter=True,       # spread the waits so retries don't all land at once
    max_retries=8,           # about 2 hours of trying in all
    acks_late=True,          # if the worker dies mid-job, Redis hands the job out again
    ignore_result=True,      # nothing to read back, so don't store a result in Redis
)
def delete_voice_note_file_task(key):
    """Remove a deleted voice note's recording from R2 (or the local media folder).

    Queued by apps.lead.voice_notes once the delete is saved. Deleting a file
    that is already gone is not an error, so running this twice is harmless:
    that is what makes the retries and acks_late safe.
    """
    from apps.lead.voice_notes import delete_file

    delete_file(key)


@shared_task(autoretry_for=(Exception,), retry_backoff=30, retry_backoff_max=3600, retry_jitter=True, max_retries=8, acks_late=True, ignore_result=True)
def upload_voice_note_file_task(key, content_type):
    """Move a just-saved recording from the local media folder to R2."""
    from apps.lead.voice_notes import upload_file

    result = upload_file(key, content_type)
    logger.info('Voice note %s: %s', key, result)
    return result


@shared_task(ignore_result=True)
def sweep_voice_note_files_task():
    """Nightly (beat): delete recordings no voice note points to. See apps.lead.voice_sweep.

    No retries: if storage is down tonight, tomorrow night's run picks it up.
    """
    from apps.lead.voice_sweep import queue_waiting_uploads, sweep_orphan_files

    result = sweep_orphan_files()
    logger.info('Voice note sweep: %s', result.summary())
    queued = queue_waiting_uploads()
    if queued:
        logger.info('Voice note sweep: queued %s local recordings to move to R2', queued)
    return result.summary()


@shared_task(ignore_result=True)
def refresh_counseling_bookings(workspace_id=None):
    """Read the TidyCal bookings into the cache after a webhook, so the next page visit is quick."""
    from apps.global_config.tidycal import TidyCalError, tidycal_config
    from apps.lead import counseling
    from apps.workspace.context import use_workspace

    with use_workspace(workspace_id):
        cfg = tidycal_config()
    if not cfg.ready:
        return
    try:
        counseling.snapshot(cfg)
    except TidyCalError as exc:
        logger.warning('Could not read the TidyCal bookings: %s', exc.message)


@shared_task(ignore_result=True)
def recheck_online_payments_task():
    """Every 10 minutes: ask Fonepay again about online payments waiting as checking."""
    from apps.lead.online_pay import recheck_online_payments

    return recheck_online_payments()
