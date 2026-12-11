"""Google Chat notices about certificates, in the website admin's card layout.

Every certificate given posts a card to the space saved on Settings ›
Certificate: saved only, saved and emailed, emailed later, emailed again, or
cancelled. A certificate dated after today also posts a red warning card for
the senior management team. The cards copy the admin's
(skillshikshya-backend certificates/utilities/chat_notifications.py), with
the buttons opening the CRM instead.

The card is built when the event happens and posted by the worker after
commit, so a refused step posts nothing and a slow Chat never holds a request.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

logger = logging.getLogger(__name__)

CHAT_IMAGE_URL = 'https://pub-3a712783614d44db9c5b349676a4cff8.r2.dev/uploads/converted_image.png'

GREEN = {'red': 0.11, 'green': 0.63, 'blue': 0.47, 'alpha': 1}


def webhook_url():
    from apps.global_config.models import CertificateSettings

    row = CertificateSettings.load()
    return (row.chat_webhook if row else '') or getattr(settings, 'CERTIFICATE_CHAT_WEBHOOK_URL', '')


def post(payload):
    """Post one card. Returns whether Chat took it."""
    import requests

    url = webhook_url()
    if not url:
        return False
    try:
        response = requests.post(
            url, json=payload, headers={'Content-Type': 'application/json; charset=UTF-8'}, timeout=10,
        )
        response.raise_for_status()
        return True
    except Exception as exc:  # a Chat outage must not break anything else
        logger.warning('Certificate chat card not posted: %s', exc)
        return False


def _today():
    from apps.course.closing import nepal_today

    return nepal_today()


def _date(value):
    return value.strftime('%d %b %Y') if value else 'N/A'


def _datetime(value):
    if not value:
        return 'N/A'
    return timezone.localtime(value).strftime('%d %b %Y, %I:%M %p')


def _person(user):
    if not user:
        return 'System'
    name = getattr(user, 'name', '') or user.email or ''
    return f'{name} ({user.email})' if user.email and name != user.email else (name or 'System')


def _data(cert):
    from apps.lead.emails import recipient

    enrollment = cert.enrollment
    lead = enrollment.lead
    student = enrollment.student
    base = (getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')
    workspace = getattr(lead, 'workspace', None)
    slug = getattr(workspace, 'slug', '') if workspace else ''
    return {
        'id': cert.id,
        'number': cert.number,
        'student_name': cert.student_name,
        'student_email': recipient(enrollment) or 'No email',
        'student_phone': (student.phone if student and student.phone else lead.phone) or '',
        'course_batch': f'{cert.course_name} · {cert.batch_name}',
        'start_date': cert.start_date,
        'completed_on': cert.completed_on,
        'issued_by': _person(cert.issued_by),
        'issued_at': cert.issued_at,
        'email_sent_at': cert.email_sent_at,
        'email_attempts': cert.email_attempts,
        'certificate_link': f'{base}/certificates?search={cert.number}',
        'lead_link': f'{base}/leads/{lead.pk}' + (f'?workspace={slug}' if slug else ''),
    }


def _text(label, text, icon, *, wrap=False):
    widget = {'decoratedText': {'startIcon': {'knownIcon': icon}, 'topLabel': label, 'text': text}}
    if wrap:
        widget['decoratedText']['wrapText'] = True
    return widget


def _paragraph(text):
    return {'widgets': [{'textParagraph': {'text': text}}]}


def _student(d):
    return {
        'header': 'Student', 'collapsible': False,
        'widgets': [
            _text('Name', f"<b>{d['student_name']}</b>", 'PERSON'),
            _text('Email', d['student_email'], 'EMAIL'),
            _text('Phone', d['student_phone'], 'PHONE'),
        ],
    }


def _certificate(d):
    return {
        'header': 'Certificate', 'collapsible': False,
        'widgets': [
            _text('Number', f"<b>{d['number']}</b>", 'CONFIRMATION_NUMBER_ICON'),
            _text('Period', f"{_date(d['start_date'])} → {_date(d['completed_on'])}", 'CLOCK'),
            _text('Course · Batch', d['course_batch'], 'BOOKMARK'),
        ],
    }


def _audit(d):
    delivery = (
        '<b><font color="#1DA077">Emailed to the student</font></b>' if d['email_sent_at']
        else '<b><font color="#B25E02">Awaiting delivery</font></b>'
    )
    return {
        'header': 'Audit', 'collapsible': False,
        'widgets': [
            _text('Issued by', f"<b>{d['issued_by']}</b>", 'MEMBERSHIP'),
            _text('Issued on', _datetime(d['issued_at']), 'CLOCK'),
            _text('Delivery', delivery, 'EMAIL'),
        ],
    }


def _links(d, *, with_student=True):
    buttons = [{'text': 'Open in CRM', 'color': GREEN, 'onClick': {'openLink': {'url': d['certificate_link']}}}]
    if with_student:
        buttons.append({'text': 'Open student', 'onClick': {'openLink': {'url': d['lead_link']}}})
    return {'widgets': [{'buttonList': {'buttons': buttons}}]}


def _card(card_id, title, subtitle, sections):
    logo = {'widgets': [{'image': {'imageUrl': CHAT_IMAGE_URL, 'altText': 'Skill Shikshya'}}]}
    return {
        'text': title,
        'cardsV2': [{
            'cardId': card_id,
            'card': {'header': {'title': title, 'subtitle': subtitle}, 'sections': [logo, *sections]},
        }],
    }


def saved_card(cert):
    d = _data(cert)
    return _card(
        f"cert-save-only-{d['id']}", 'Certificate saved', d['course_batch'],
        [
            _paragraph('<b><font color="#B25E02">Awaiting delivery</font></b> — saved without emailing the student.'),
            _student(d), _certificate(d), _audit(d), _links(d, with_student=False),
        ],
    )


def sent_card(cert):
    d = _data(cert)
    return _card(
        f"cert-save-and-send-{d['id']}", 'Certificate issued and emailed', d['course_batch'],
        [
            _paragraph(
                f"<b><font color=\"#1DA077\">Delivered</font></b> to <b>{d['student_email']}</b>"
                f"<br><font color=\"#5F6368\">{_datetime(d['email_sent_at'])}</font>"
            ),
            _student(d), _certificate(d), _audit(d), _links(d),
        ],
    )


def first_send_card(cert):
    d = _data(cert)
    return _card(
        f"cert-send-{d['id']}", 'Certificate emailed', d['course_batch'],
        [
            _paragraph(
                f"<b><font color=\"#1DA077\">First delivery</font></b> to <b>{d['student_email']}</b>"
                f"<br><font color=\"#5F6368\">Saved {_datetime(d['issued_at'])} · sent from the CRM</font>"
            ),
            _student(d), _certificate(d), _audit(d), _links(d),
        ],
    )


def resend_card(cert, previous):
    d = _data(cert)
    return _card(
        f"cert-resend-{d['id']}", 'Certificate re-sent', d['course_batch'],
        [
            _paragraph(
                f"<b><font color=\"#1F6FEB\">Re-sent</font></b> to <b>{d['student_email']}</b>"
                f"<br><font color=\"#5F6368\">Previously emailed {_datetime(previous)} · "
                f"attempt #{d['email_attempts']}</font>"
            ),
            _student(d), _certificate(d), _audit(d), _links(d),
        ],
    )


def cancelled_card(cert):
    d = _data(cert)
    return _card(
        f"cert-cancel-{d['id']}", 'Certificate cancelled', d['course_batch'],
        [
            _paragraph(
                f"<b><font color=\"#B3261E\">Cancelled</font></b> by <b>{_person(cert.cancelled_by)}</b>"
                f"<br>{cert.cancel_reason}"
            ),
            _student(d), _certificate(d), _links(d),
        ],
    )


def future_date_card(cert):
    d = _data(cert)
    ahead = (d['completed_on'] - _today()).days
    s = 'S' if ahead != 1 else ''
    return _card(
        f"cert-future-alert-{d['id']}", '⚠️ Future completion date',
        f"{d['number']} · review before this reaches the student",
        [
            {'widgets': [
                {'textParagraph': {'text': '🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥'}},
                {'textParagraph': {'text': (
                    f'<b><font color="#B3261E">COMPLETION DATE IS {ahead} DAY{s} IN THE FUTURE</font></b>'
                )}},
                {'textParagraph': {'text': (
                    f'<font color="#B3261E">This certificate states the student completes on '
                    f"<b>{_date(d['completed_on'])}</b>, but it was issued on <b>{_date(_today())}</b>. "
                    'A certificate dated ahead of today can be disputed once the student shares it '
                    'publicly — correct the date or confirm it is intentional.</font>'
                )}},
                {'textParagraph': {'text': '🟥🟥🟥🟥🟥🟥🟥🟥🟥🟥'}},
            ]},
            {
                'header': 'Certificate', 'collapsible': False,
                'widgets': [
                    _text('Number', f"<b>{d['number']}</b>", 'CONFIRMATION_NUMBER_ICON'),
                    _text(
                        'Enrolment → Completion',
                        f"{_date(d['start_date'])} → <b><font color=\"#B3261E\">{_date(d['completed_on'])}</font></b>",
                        'CLOCK',
                    ),
                    _text('Days ahead of today', f'<b><font color="#B3261E">+{ahead} day{s.lower()}</font></b>', 'STAR'),
                    _text('Course · Batch', d['course_batch'], 'BOOKMARK'),
                    *([_text('Why early', escape(cert.early_reason), 'DESCRIPTION', wrap=True)]
                      if cert.early_reason else []),
                ],
            },
            _student(d), _audit(d), _links(d),
        ],
    )


def left_early_card(cert, enrollment):
    """An early certificate whose student left the batch before its completion date."""
    d = _data(cert)
    if enrollment.status not in enrollment.SEAT_STATUSES:
        what = f'is now {enrollment.get_status_display().lower()}'
    elif enrollment.current_batch_id is None:
        what = 'left the batch'
    else:
        what = 'moved to another batch'
    return _card(
        f"cert-left-early-{d['id']}", '⚠️ Student left before the completion date',
        f"{d['number']} · issued early",
        [
            {'widgets': [{'textParagraph': {'text': (
                f"<b><font color=\"#B3261E\">{escape(d['student_name'])} {what}</font></b>, but certificate "
                f"<b>{d['number']}</b> says they complete on <b>{_date(d['completed_on'])}</b>. "
                'Cancel it if they will not finish.'
            )}}]},
            _student(d), _certificate(d), _audit(d), _links(d),
        ],
    )


def is_future(cert):
    return bool(cert.completed_on and cert.completed_on > _today())


def queue(payload):
    """Post the card from the worker once the step is saved."""
    from apps.course.tasks import post_certificate_card

    if not webhook_url():
        return
    transaction.on_commit(lambda: post_certificate_card.delay(payload))


def notify_given(cert):
    """A new certificate: the future-date warning when it applies, then saved or emailed."""
    if is_future(cert):
        queue(future_date_card(cert))
    queue(sent_card(cert) if cert.email_sent_at else saved_card(cert))
