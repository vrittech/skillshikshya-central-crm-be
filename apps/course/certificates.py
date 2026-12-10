"""Completion certificates.

A student gets one when their shift is marked complete, or when the batch is
closed (marked complete) while they still study in it. Reopening the shift or
the batch cancels the certificates it gave; they are never deleted, and the
public verify page then says "Cancelled".

The number is the course's initials, the year's last two digits and a 4-digit
count for that prefix and year: Full Stack MERN in 2026 gives FSM260001.
"""
import re
from pathlib import Path

from django.conf import settings
from django.db import IntegrityError, transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe

from apps.course.models import Certificate

NUMBER_TRIES = 5


def nepal_today():
    from apps.course.closing import nepal_today as today

    return today()


def initials(name):
    """'Full Stack MERN' -> 'FSM'. At most 4 letters; 'SS' when the name has none."""
    words = re.findall(r'[A-Za-z][A-Za-z0-9]*', name or '')
    return ''.join(w[0] for w in words).upper()[:4] or 'SS'


def next_number(course_name, year):
    prefix = f'{initials(course_name)}{year % 100:02d}'
    taken = Certificate._base_manager.filter(number__regex=rf'^{prefix}[0-9]{{4}}$').values_list('number', flat=True)
    last = max((int(n[-4:]) for n in taken), default=0)
    return f'{prefix}{last + 1:04d}'


def verify_link(number):
    return f"{(getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')}/certificates/{number}"


def _student_name(enrollment):
    return enrollment.student.full_name if enrollment.student_id else enrollment.lead.full_name


def _create(enrollment, course_batch, *, batch_shift, completed_on, user):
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
                )
        except IntegrityError:
            continue  # someone took the number at the same moment: count again
    raise IntegrityError('Could not give the certificate a number.')


def issue(enrollment_ids, course_batch, *, user):
    """Give a certificate to each enrollment that has no live one for the batch,
    and email it to them after commit. Returns the new certificates."""
    from apps.lead.models import Enrollment

    have = set(
        Certificate.objects.filter(
            course_batch=course_batch, enrollment_id__in=enrollment_ids, cancelled_at__isnull=True,
        ).values_list('enrollment_id', flat=True)
    )
    today = nepal_today()
    made = []
    rows = Enrollment.objects.filter(pk__in=[i for i in enrollment_ids if i not in have]).select_related(
        'lead', 'student', 'shift',
    ).order_by('id')
    for e in rows:
        shift = e.shift if e.shift_id and e.shift.course_batch_id == course_batch.pk else None
        cert = _create(e, course_batch, batch_shift=shift, completed_on=today, user=user)
        made.append(cert)
        send(cert, user=user)
    return made


class Refused(Exception):
    """A certificate can't be given or cancelled; the message says why."""


def give(enrollment_ids, course_batch, *, user):
    """Give certificates by hand to students sitting in the batch, and email them.

    Their enrollment is left as it is: completing the shift or the batch still
    completes them. A student who has a live certificate for the batch keeps it.
    Returns the new certificates and how many already had one.
    """
    from apps.lead.models import Enrollment

    ids = set(enrollment_ids)
    seated = set(
        Enrollment.objects.filter(
            pk__in=ids, current_batch=course_batch, status__in=Enrollment.SEAT_STATUSES,
        ).values_list('pk', flat=True)
    )
    if ids - seated:
        raise Refused('Only students sitting in this batch can get its certificate.')
    made = issue(sorted(ids), course_batch, user=user)
    return made, len(ids) - len(made)


def cancel_one(cert, *, reason, user):
    """Cancel one certificate, with a reason. The check page then says Cancelled."""
    if cert.is_cancelled:
        raise Refused('This certificate is already cancelled.')
    cert.cancelled_at = timezone.now()
    cert.cancelled_by = user
    cert.cancel_reason = reason
    cert.save(update_fields=['cancelled_at', 'cancelled_by', 'cancel_reason'])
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


def _date(value):
    return value.strftime('%-d %B %Y') if value else ''


def about_html(text):
    """The course's certificate text, escaped, with **text** made bold."""
    parts = escape(text or '').split('**')
    return mark_safe(''.join(f'<strong>{p}</strong>' if i % 2 else p for i, p in enumerate(parts)))


def document_context(cert):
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
        'assets': ASSETS.as_uri(),
        'logo_url': org.logo_url or design().logo_url,
        'org_name': org.name or 'Skill Shikshya',
        'signer_name': sign.signer_name if sign else '',
        'signer_title': sign.signer_title if sign else '',
        'signature_url': sign.signature_url if sign else '',
        'stamp_url': sign.stamp_url if sign else '',
        'verify_link': verify_link(cert.number),
    }


def certificate_html(cert):
    return render_to_string('course/pdf/certificate.html', document_context(cert))


def certificate_pdf(cert):
    from weasyprint import HTML

    return HTML(string=certificate_html(cert)).write_pdf()


# ---------------------------------------------------------------- email


def send(cert, *, user=None, again=False):
    """Email the certificate to the student, the PDF attached.

    The automatic email can be turned off; sending again goes out anyway.
    """
    from apps.global_config.mailer import queue_email
    from apps.global_config.models import EmailLog
    from apps.lead import auto_emails
    from apps.lead.emails import _words, enrollment_values, recipient

    kind = EmailLog.Kind.CERTIFICATE
    if not again and not auto_emails.is_on(kind):
        return None
    enrollment = cert.enrollment
    values = {
        **enrollment_values(enrollment),
        'batch': cert.batch_name,
        'certificate_number': cert.number,
        'verify_link': verify_link(cert.number),
    }
    words, texts = _words(kind, values)
    return queue_email(
        kind,
        to=recipient(enrollment),
        cc=auto_emails.cc_for(kind),
        subject=words.subject,
        template='course/emails/certificate.html',
        context={
            'name': cert.student_name,
            'course': cert.course_name,
            'rows': [
                ('Name', cert.student_name),
                ('Course', cert.course_name),
                ('Batch', cert.batch_name),
                ('Completed On', _date(cert.completed_on)),
                ('Certificate No', cert.number),
            ],
            'verify_link': verify_link(cert.number),
            **texts,
        },
        lead=enrollment.lead, enrollment=enrollment, certificate=cert, user=user,
    )
