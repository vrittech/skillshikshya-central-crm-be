"""Completion certificates.

A student gets one when their shift is marked complete, or when the batch is
closed (marked complete) while they still study in it. Reopening the shift or
the batch cancels the certificates it gave; they are never deleted, and the
public verify page then says "Cancelled".

The number is the course's initials, the year's last two digits and a 4-digit
count for that prefix and year: Full Stack MERN in 2026 gives FSM260001.
"""
import base64
import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe

from apps.course.models import CHAT_SEND, CHAT_TRIGGERS, Certificate, CourseBatch, all_chat_triggers

NUMBER_TRIES = 5


def nepal_today():
    from apps.course.closing import nepal_today as today

    return today()


def initials(name):
    """'Full Stack MERN' -> 'FSM'. At most 4 letters; 'SS' when the name has none."""
    words = re.findall(r'[A-Za-z][A-Za-z0-9]*', name or '')
    return ''.join(w[0] for w in words).upper()[:4] or 'SS'


def on_website(number):
    """Whether the website (the admin's certificates) has this number already.

    The website's verify page looks there first, so a CRM certificate with the
    same number could never be checked. Not asked when CERTIFICATE_WEBSITE_API
    is empty, and taken as free when the website doesn't answer.
    """
    import requests

    api = (getattr(settings, 'CERTIFICATE_WEBSITE_API', '') or '').rstrip('/')
    if not api:
        return False
    try:
        response = requests.get(f'{api}/certificate/', params={'certificate_number': number}, timeout=5)
        response.raise_for_status()
        return any(
            (row.get('certificate_number') or '').upper() == number for row in response.json().get('results', [])
        )
    except Exception:
        return False


def next_number(course_name, year):
    prefix = f'{initials(course_name)}{year % 100:02d}'
    taken = Certificate._base_manager.filter(number__regex=rf'^{prefix}[0-9]{{4}}$').values_list('number', flat=True)
    count = max((int(n[-4:]) for n in taken), default=0) + 1
    for _ in range(20):
        number = f'{prefix}{count:04d}'
        if not on_website(number):
            break
        count += 1
    return number


def verify_link(number):
    """Where anyone checks the certificate: the website's verify page, like the admin's."""
    return f"{(getattr(settings, 'CERTIFICATE_VERIFY_URL', '') or '').rstrip('/')}/{number}"


def _student_name(enrollment):
    return enrollment.student.full_name if enrollment.student_id else enrollment.lead.full_name


def _create(enrollment, course_batch, *, batch_shift, completed_on, user, early_reason='', template=None,
            chat_triggers=None):
    for _ in range(NUMBER_TRIES):
        try:
            with transaction.atomic():
                return Certificate.objects.create(
                    number=next_number(course_batch.course.name, completed_on.year),
                    enrollment=enrollment,
                    course_batch=course_batch,
                    batch_shift=batch_shift,
                    student_name=_student_name(enrollment),
                    course_name=course_batch.course.name,
                    batch_name=course_batch.name,
                    start_date=course_batch.start_date,
                    completed_on=completed_on,
                    issued_by=user,
                    early_reason=early_reason,
                    template=template,
                    chat_triggers=all_chat_triggers() if chat_triggers is None else list(chat_triggers),
                )
        except IntegrityError:
            continue  # someone took the number at the same moment: count again
    raise IntegrityError('Could not give the certificate a number.')


def auto_email_on():
    """Whether the automatic Certificate email is on in the current workspace."""
    from apps.global_config.models import EmailLog
    from apps.lead import auto_emails

    return auto_emails.is_on(EmailLog.Kind.CERTIFICATE)


def issue(enrollment_ids, course_batch, *, user, completed_on=None, email=None, early_reason='', template=None,
          chat_triggers=None, before_batch_end=False):
    """Give a certificate to each enrollment that has no live one for the batch.

    completed_on is the date on the certificate (today when not given; a later
    day is issuing early, with early_reason, and warns the Chat space). email:
    True emails it after commit ("Save and send"), False only saves it ("Save
    only"), None follows the automatic certificate email switch. template: the
    design (else the course's or the default one, see certificate_templates.pick).
    chat_triggers: the Google Chat notices it posts (None: all of them).
    before_batch_end: given while the batch is still running ("Save for
    future"). Returns the new certificates.
    """
    from apps.course import certificate_chat, certificate_templates

    from apps.lead.models import Enrollment

    have = set(
        Certificate.objects.filter(
            course_batch=course_batch, enrollment_id__in=enrollment_ids, cancelled_at__isnull=True,
        ).values_list('enrollment_id', flat=True)
    )
    day = completed_on or nepal_today()
    template = certificate_templates.pick(course_batch, template)
    made = []
    rows = Enrollment.objects.filter(pk__in=[i for i in enrollment_ids if i not in have]).select_related(
        'lead', 'student', 'shift',
    ).order_by('id')
    for e in rows:
        shift = e.shift if e.shift_id and e.shift.course_batch_id == course_batch.pk else None
        cert = _create(
            e, course_batch, batch_shift=shift, completed_on=day, user=user, early_reason=early_reason,
            template=template, chat_triggers=chat_triggers,
        )
        made.append(cert)
        if email is not False:
            send(cert, user=user, again=bool(email))
        certificate_chat.notify_given(cert, before_batch_end=before_batch_end)
    return made


class Refused(Exception):
    """A certificate can't be given or cancelled; the message says why."""


def can_choose_chat(user):
    """Users with course.choose_chat_notices (and the super admin) choose the Google Chat notices."""
    return bool(user and user.is_authenticated and user.has_perm('course.choose_chat_notices'))


def chat_choice(user, triggers):
    """The Google Chat notices asked for, in a fixed order. None (not asked)
    keeps them all on; choosing needs can_choose_chat."""
    if triggers is None:
        return None
    if not can_choose_chat(user):
        raise Refused("You can't choose the Google Chat notices of certificates.")
    asked = set(triggers)
    return [t for t in CHAT_TRIGGERS if t in asked]


def template_choice(course_batch, template_id):
    """The template asked for by id: active and of the course's workspace. None when not asked."""
    from apps.course.models import CertificateTemplate

    if template_id is None:
        return None
    template = CertificateTemplate._base_manager.filter(
        pk=template_id, workspace_id=course_batch.course.workspace_id,
    ).first()
    if template is None:
        raise Refused('That certificate template was not found.')
    if not template.is_active:
        raise Refused(f'The certificate template "{template.name}" is turned off.')
    return template


def batch_running(course_batch, today=None):
    """The batch hasn't finished: not closed, and its end date (when set) is after today."""
    if course_batch.status == CourseBatch.Status.CLOSED:
        return False
    end = course_batch.end_date
    return end is None or end > (today or nepal_today())


def give(enrollment_ids, course_batch, *, user, completed_on=None, email=True, early_reason='', template=None,
         chat_triggers=None):
    """Give certificates by hand to students sitting in the batch: saved only,
    or saved and emailed (email=True). template and chat_triggers: see issue
    (check them first with template_choice and chat_choice). Given while the
    batch is still running, it is "Save for future" and warns the Chat space.

    A completion date after today is issuing early: it needs the right to
    (course.issue_early) and a reason. No date before the batch started.
    Their enrollment is left as it is: completing the shift or the batch still
    completes them. A student who has a live certificate for the batch keeps it.
    Returns the new certificates and how many already had one.
    """
    from apps.lead.models import Enrollment

    early_reason = (early_reason or '').strip()
    start = course_batch.start_date
    if completed_on and start and completed_on < start:
        raise Refused(f"The completion date can't be before the batch started ({start:%-d %b %Y}).")
    if completed_on and completed_on > nepal_today():
        if not user.has_perm('course.issue_early'):
            raise Refused("You can't issue certificates early.")
        if not early_reason:
            raise Refused('Say why the certificate is issued early.')
    else:
        early_reason = ''
    ids = set(enrollment_ids)
    seated = set(
        Enrollment.objects.filter(
            pk__in=ids, current_batch=course_batch, status__in=Enrollment.SEAT_STATUSES,
        ).values_list('pk', flat=True)
    )
    if ids - seated:
        raise Refused('Only students sitting in this batch can get its certificate.')
    made = issue(
        sorted(ids), course_batch, user=user, completed_on=completed_on, email=email, early_reason=early_reason,
        template=template, chat_triggers=chat_triggers, before_batch_end=batch_running(course_batch),
    )
    return made, len(ids) - len(made)


def notice_left_early(enrollment_id):
    """After a change to an enrollment: each live certificate dated after today
    whose student no longer sits in that batch (cancelled, paused, dropped out,
    moved to another batch...) warns the Chat space and its issuer, once."""
    from apps.course import certificate_chat
    from apps.lead.models import Enrollment, Notification

    enrollment = Enrollment._base_manager.filter(pk=enrollment_id).first()
    if enrollment is None:
        return
    certs = Certificate._base_manager.filter(
        enrollment_id=enrollment_id, cancelled_at__isnull=True, left_early_noticed_at__isnull=True,
        completed_on__gt=nepal_today(),
    ).select_related('issued_by', 'course_batch')
    for cert in certs:
        if enrollment.current_batch_id == cert.course_batch_id and enrollment.status in Enrollment.SEAT_STATUSES:
            continue
        cert.left_early_noticed_at = timezone.now()
        cert.save(update_fields=['left_early_noticed_at'])
        certificate_chat.queue(certificate_chat.left_early_card(cert, enrollment))
        if cert.issued_by_id and cert.issued_by.is_active:
            Notification.objects.create(
                workspace_id=enrollment.course.workspace_id,
                recipient=cert.issued_by,
                title='Certificate issued early: student left',
                message=(
                    f'{cert.student_name} left {cert.batch_name} before {cert.completed_on:%-d %b %Y}, the '
                    f'completion date on certificate {cert.number}. Cancel it if they will not finish.'
                ),
                link=f'/certificates?search={cert.number}',
            )


def cancel_one(cert, *, reason, user):
    """Cancel one certificate, with a reason. The check page then says Cancelled."""
    if cert.is_cancelled:
        raise Refused('This certificate is already cancelled.')
    cert.cancelled_at = timezone.now()
    cert.cancelled_by = user
    cert.cancel_reason = reason
    cert.save(update_fields=['cancelled_at', 'cancelled_by', 'cancel_reason'])
    from apps.course import certificate_chat

    certificate_chat.queue(certificate_chat.cancelled_card(cert))
    return cert


def cancel(enrollment_ids, course_batch, *, reason, user):
    """Cancel the live certificates these enrollments got for the batch. Returns how many."""
    return Certificate.objects.filter(
        course_batch=course_batch, enrollment_id__in=enrollment_ids, cancelled_at__isnull=True,
    ).update(cancelled_at=timezone.now(), cancelled_by=user, cancel_reason=reason)


# ---------------------------------------------------------------- PDF
#
# The layout is the website admin's certificate template, so a student gets
# the same certificate from either. Its leaf image and the Outfit font are kept
# in certificate_assets, so the PDF needs nothing from the web but the logo,
# signature and stamp.

ASSETS = Path(__file__).resolve().parent / 'certificate_assets'
WEIGHTS = (400, 500, 600, 700, 900)
WEB_FONTS = (
    '@import url("https://fonts.googleapis.com/css2?family=Outfit:wght@'
    + ';'.join(map(str, WEIGHTS)) + '&display=swap");'
)


def _pdf_fonts():
    return mark_safe(''.join(
        f'@font-face {{ font-family: "Outfit"; font-weight: {w}; src: url("{ASSETS.as_uri()}/Outfit-{w}.ttf"); }}\n'
        for w in WEIGHTS
    ))


@lru_cache(maxsize=1)
def _leaf_inline():
    return 'data:image/jpeg;base64,' + base64.b64encode((ASSETS / 'leaf.jpg').read_bytes()).decode()


def _date(value):
    return value.strftime('%-d %B %Y') if value else ''


def about_html(text):
    """The course's certificate text, escaped, with **text** made bold."""
    parts = escape(text or '').split('**')
    return mark_safe(''.join(f'<strong>{p}</strong>' if i % 2 else p for i, p in enumerate(parts)))


def document_context(cert, *, web=False):
    from apps.global_config.models import CertificateSettings
    from apps.global_config.mailer import organisation
    from apps.global_config.email_design import design

    sign = CertificateSettings.load()
    org = organisation()
    course = cert.course_batch.course if cert.course_batch_id else None
    return {
        'cert': cert,
        'completed_on': _date(cert.completed_on),
        'start_date': _date(cert.start_date),
        'about': about_html(course.certificate_text if course else ''),
        # long names get a smaller size so they stay on the page
        'name_size': 28 if len(cert.student_name) <= 30 else 22,
        # The PDF reads the fonts and leaf from certificate_assets; the website
        # (web=True) gets the fonts from Google Fonts and the leaf inline.
        'fonts_css': mark_safe(WEB_FONTS) if web else _pdf_fonts(),
        'leaf_url': _leaf_inline() if web else f'{ASSETS.as_uri()}/leaf.jpg',
        'logo_url': org.logo_url or design().logo_url,
        'org_name': org.name or 'Skill Shikshya',
        'signer_name': sign.signer_name if sign else '',
        'signer_title': sign.signer_title if sign else '',
        'signature_url': sign.signature_url if sign else '',
        'stamp_url': sign.stamp_url if sign else '',
        'verify_link': verify_link(cert.number),
    }


def certificate_html(cert):
    if cert.template_id:
        from apps.course.certificate_templates import render

        return render(cert)
    return render_to_string('course/pdf/certificate.html', document_context(cert))


def web_html(cert):
    """The certificate as skillshikshya.com/verify-certificates shows it (the
    public check's ?html=1): the same page as the PDF, needing nothing from here."""
    if cert.template_id:
        from apps.course.certificate_templates import render

        return render(cert)
    return render_to_string('course/pdf/certificate.html', document_context(cert, web=True))


def certificate_pdf(cert):
    if cert.template_id:
        from apps.course import certificate_templates

        return certificate_templates.pdf(certificate_templates.render(cert))
    from weasyprint import HTML

    return HTML(string=certificate_html(cert)).write_pdf()


# ---------------------------------------------------------------- email


def email_subject(course_name):
    """The website admin's subject line."""
    return f'Mission Accomplished! Your {course_name} Certificate is Ready - Skill Shikshya'


def send(cert, *, user=None, again=False):
    """Email the certificate to the student: the website admin's email, the PDF attached.

    The automatic email can be turned off; sending by hand (again=True) goes
    out anyway. When it is queued, the certificate notes when and how often.
    """
    from apps.global_config.mailer import queue_email
    from apps.global_config.models import EmailLog
    from apps.lead import auto_emails
    from apps.lead.emails import recipient

    kind = EmailLog.Kind.CERTIFICATE
    if not again and not auto_emails.is_on(kind):
        return None
    enrollment = cert.enrollment
    log = queue_email(
        kind,
        to=recipient(enrollment),
        cc=auto_emails.cc_for(kind),
        subject=email_subject(cert.course_name),
        template='course/emails/certificate.html',
        context={
            'student_name': cert.student_name,
            'course_name': cert.course_name,
            'certificate_number': cert.number,
            'verify_link': verify_link(cert.number),
            'verify_page': (getattr(settings, 'CERTIFICATE_VERIFY_URL', '') or '').rstrip('/'),
        },
        lead=enrollment.lead, enrollment=enrollment, certificate=cert, user=user,
    )
    if log is not None and log.status == EmailLog.Status.QUEUED:
        cert.email_sent_at = timezone.now()
        cert.email_attempts += 1
        cert.save(update_fields=['email_sent_at', 'email_attempts'])
    return log


def send_by_hand(cert, *, user):
    """Send (or send again) from the list or the lead, and tell the Chat space
    when the certificate's "Send" notice is on."""
    from apps.course import certificate_chat

    before = cert.email_sent_at
    log = send(cert, user=user, again=True)
    if cert.email_sent_at != before and cert.posts_to_chat(CHAT_SEND):
        certificate_chat.queue(
            certificate_chat.resend_card(cert, before) if before else certificate_chat.first_send_card(cert)
        )
    return log
