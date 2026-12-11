from celery import shared_task


@shared_task(ignore_result=True)
def post_certificate_card(payload):
    """Post a certificate card to the Google Chat space (apps.course.certificate_chat)."""
    from apps.course.certificate_chat import post

    post(payload)
