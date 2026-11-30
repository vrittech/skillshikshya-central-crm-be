from celery import shared_task


@shared_task
def poll_orbitchat_leads_task(days=None):
    """New Orbit chat contacts with a phone number become leads (see services.py).

    Runs every 5 minutes over the last 2 days, and nightly over the last 30.
    Does nothing while the switch on Settings › Orbit chat is off.
    """
    from apps.orbitchat.services import RECENT_DAYS, run_sync

    return run_sync(days=days or RECENT_DAYS)
