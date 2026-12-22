from celery import shared_task
from django.conf import settings
from django.core.mail import send_mail

from apps.global_config.mailer import render_email


@shared_task
def send_reset_link_email_task(email, reset_link):
    html_message, _ = render_email('account/emails/reset_link_email.html', {'reset_link': reset_link})
    send_mail(
        'Password Reset - Skill Shikshya CRM',
        f'Click the link to reset your password: {reset_link}',
        settings.DEFAULT_FROM_EMAIL,
        [email],
        html_message=html_message,
        fail_silently=False,
    )


@shared_task
def send_invite_email_task(user_id, inviter_name=''):
    """Ask someone added in the app to confirm their email and set a password."""
    from apps.account.models import User
    from apps.account.tokens import INVITE_DAYS, invite_link

    user = User.objects.filter(pk=user_id, email_verified=False).first()
    if user is None:
        return
    if user.is_superuser:
        as_what = 'an administrator'
    else:
        roles = list(user.groups.order_by('name').values_list('name', flat=True))
        as_what = ' and '.join(filter(None, [', '.join(roles[:-1]), roles[-1]])) if roles else ''
    link = invite_link(user)
    html_message, text = render_email('account/emails/invite_email.html', {
        'name': user.name, 'inviter': inviter_name, 'as_what': as_what,
        'invite_link': link, 'days': INVITE_DAYS,
    })
    send_mail(
        'You are invited to the Skill Shikshya CRM',
        text,
        settings.DEFAULT_FROM_EMAIL,
        [user.email],
        html_message=html_message,
        fail_silently=False,
    )


@shared_task
def send_password_changed_email_task(email, name):
    html_message, _ = render_email('account/emails/password_changed_email.html', {'name': name})
    send_mail(
        'Password Changed - Skill Shikshya CRM',
        f'Hi {name}, your Skill Shikshya CRM password has been changed.',
        settings.DEFAULT_FROM_EMAIL,
        [email],
        html_message=html_message,
        fail_silently=False,
    )


@shared_task
def send_email_changed_task(name, old_email, new_email, changed_by=''):
    """Tell the old and the new address that the sign-in email changed."""
    context = {'name': name, 'old_email': old_email, 'new_email': new_email, 'changed_by': changed_by}
    html_message, text = render_email('account/emails/email_changed_email.html', context)
    for to in dict.fromkeys([old_email, new_email]):
        send_mail(
            'Your sign-in email was changed - Skill Shikshya CRM',
            text,
            settings.DEFAULT_FROM_EMAIL,
            [to],
            html_message=html_message,
            fail_silently=False,
        )
