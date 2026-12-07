"""The emails sent about leads and students, and who gets each one.

- Lead assigned: to the counselor the lead is given to. An import sends
  one email per counselor listing all the leads they got.
- Enrollment received: to the lead, when an enrollment is saved as pending.
- Enrollment confirmed: to the student, with the fee invoice attached.
- Payment received: to the student, with the receipt attached.
- Invoice: an invoice or receipt sent again.
- Teams account: the student's Teams sign-in, sent straight away. The
  password is in the email only; the log keeps it hidden.

The emails to students copy the website's (skillshikshya.com) emails: the
same design, wording and subjects (templates in emails/student/). They have
no payment link: the website's payment page only knows website enrollments.

No email goes out when a lead is created. Each one is logged in EmailLog
(see apps.global_config.mailer) and shows on the lead's History tab.
"""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.global_config.mailer import queue_email, send_now
from apps.global_config.models import EmailLog
from apps.workspace.models import Workspace

NEPAL = ZoneInfo('Asia/Kathmandu')

# Sent a little later, so "Save and confirm" sends only the confirmation.
PENDING_DELAY_SECONDS = 120


def npr(amount):
    amount = Decimal(amount or 0)
    text = f'{amount:,.2f}'
    return f'NPR {text[:-3] if text.endswith(".00") else text}'


def day(value):
    return value.strftime('%-d %b %Y') if value else ''


def when(value):
    return value.astimezone(NEPAL).strftime('%-d %b %Y, %-I:%M %p') if value else ''


def _time(value):
    return value.strftime('%-I:%M %p') if value else ''


def _frontend():
    return (getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')


def lead_link(lead, workspace_slug=None):
    """The lead's page in the CRM, for emails.

    It names the lead's workspace: someone with Master class open would
    otherwise land on "Lead not found" for a B2C lead, and the other way round.
    """
    return f'{_frontend()}/leads/{lead.pk}?workspace={workspace_slug or lead.workspace.slug}'


def recipient(enrollment):
    """The student's email, else the lead's."""
    student = enrollment.student
    if student and student.email:
        return student.email
    return enrollment.lead.email or ''


def _name(enrollment):
    return enrollment.student.full_name if enrollment.student else enrollment.lead.display_name


def _invoice_cc():
    """Addresses copied on invoices and receipts (Invoices › Email settings)."""
    from apps.invoices.services import invoice_cc

    return invoice_cc()


def batch_rows(enrollment):
    batch = enrollment.current_batch or enrollment.batch
    if batch is None:
        return [('Batch', 'To be assigned')]
    shift = batch.batch
    times = ''
    if shift and shift.start_time and shift.end_time:
        times = f'{_time(shift.start_time)} – {_time(shift.end_time)}'
    return [
        ('Batch', batch.name),
        ('Class time', f'{shift.name}, {times}' if shift and times else (shift.name if shift else '')),
        ('Starts on', day(batch.start_date)),
        ('Mode', batch.get_mode_display()),
    ]


def lead_assigned(lead, *, user=None):
    """To the counselor the lead was given to. Not when they gave it to themselves."""
    counselor = lead.assigned_counselor
    if counselor is None or (user is not None and user.pk == counselor.pk):
        return None
    course = lead.primary_course.name if lead.primary_course_id else ''
    return queue_email(
        EmailLog.Kind.LEAD_ASSIGNED,
        to=counselor.email,
        subject=f'New lead assigned: {lead.display_name}',
        template='lead/emails/lead_assigned.html',
        context={
            'counselor_name': counselor.name or counselor.email,
            'lead': lead,
            'lead_url': lead_link(lead),
            'assigned_by': (user.name or user.email) if user else '',
            'rows': [
                ('Name', lead.display_name),
                ('Reference', lead.reference_number),
                ('Phone', lead.phone),
                ('Email', lead.email),
                ('Course', course),
                ('Source', lead.source.name if lead.source_id else ''),
            ],
        },
        lead=lead, user=user,
    )



def leads_assigned(counselor, leads, *, user=None):
    """To a counselor given several leads at once (an import): one email for all."""
    if user is not None and user.pk == counselor.pk:
        return None
    shown = leads[:50]
    slugs = dict(
        Workspace.objects.filter(pk__in={lead.workspace_id for lead in leads}).values_list('pk', 'slug')
    )
    return queue_email(
        EmailLog.Kind.LEAD_ASSIGNED,
        to=counselor.email,
        subject=f'{len(leads)} new leads assigned to you',
        template='lead/emails/leads_assigned.html',
        context={
            'counselor_name': counselor.name or counselor.email,
            'count': len(leads),
            'leads': [
                {
                    'name': lead.display_name,
                    'phone': lead.phone or '',
                    'course': lead.primary_course.name if lead.primary_course_id else '',
                    'url': lead_link(lead, slugs.get(lead.workspace_id)),
                }
                for lead in shown
            ],
            'more': len(leads) - len(shown),
            'leads_url': f'{_frontend()}/leads' + (f'?workspace={slugs[leads[0].workspace_id]}' if leads else ''),
            'assigned_by': (user.name or user.email) if user else '',
        },
        user=user,
    )

def phone_text(phone):
    """A Nepali number the standard way, as the CRM pages show it: 986-0534340, 01-4123456."""
    if not phone:
        return ''
    digits = re.sub(r'\D', '', phone)
    if digits.startswith('00977'):
        digits = digits[5:]
    elif digits.startswith('977') and len(digits) > 10:
        digits = digits[3:]
    elif phone.strip().startswith('+'):
        return phone
    if len(digits) == 10 and digits.startswith('9'):
        return f'{digits[:3]}-{digits[3:]}'
    if len(digits) == 8 and digits[0] in '12345678':
        digits = f'0{digits}'
    if len(digits) == 9 and digits.startswith('01'):
        return f'01-{digits[2:]}'
    if len(digits) == 9 and digits.startswith('0'):
        return f'{digits[:3]}-{digits[3:]}'
    return phone


def _phone(enrollment):
    student = enrollment.student
    return phone_text((student.phone if student else '') or enrollment.lead.phone)


def _discount(enrollment):
    return Decimal(enrollment.standard_discount or 0) + Decimal(enrollment.additional_discount or 0)


def _paid(enrollment):
    return Decimal(enrollment.total_paid) - enrollment.refunds_total


def _balance(enrollment):
    return max(enrollment.remaining_amount, Decimal('0'))


def enrollment_received(enrollment, *, user=None):
    """To the lead, when an enrollment is saved as pending: the website's "Secure your seat" email."""
    course = enrollment.course
    discount = _discount(enrollment)
    return queue_email(
        EmailLog.Kind.ENROLLMENT_PENDING,
        to=recipient(enrollment),
        subject=f'Welcome to Skill Shikshya - Secure Your Seat in {course.name} - Skill Shikshya',
        template='lead/emails/enrollment_received.html',
        context={
            'name': _name(enrollment),
            'course': course.name,
            'rows': [
                ('Name', _name(enrollment)),
                ('Email Address', recipient(enrollment)),
                ('Phone', _phone(enrollment)),
                ('Course Selected', course.name),
                *batch_rows(enrollment),
                ('Course Fee', npr(enrollment.listed_fee)),
                ('Discount', npr(discount) if discount else ''),
                ('Amount to Pay', npr(enrollment.agreed_amount)),
            ],
            'syllabus': course.syllabus or '',
        },
        lead=enrollment.lead, enrollment=enrollment, user=user,
        countdown=PENDING_DELAY_SECONDS,
    )


def _schedule(enrollment):
    """The payment plan, when there is more than one payment or a due date to show."""
    from apps.lead.services import due_rows

    rows = [
        {'due_on': day(r['due_on']) or 'On joining', 'amount': npr(r['amount']), 'left': npr(r['left']),
         'paid': r['status'] == 'paid'}
        for r in due_rows(enrollment)
    ]
    return rows if len(rows) > 1 or (rows and rows[0]['due_on'] != 'On joining') else []


def _invoice_email(kind, enrollment, invoice, *, to, user):
    """The fee invoice, in the website's invoice email. Its PDF goes with it."""
    course = enrollment.course.name
    student = enrollment.student
    paid, balance, discount = _paid(enrollment), _balance(enrollment), _discount(enrollment)
    created = invoice.created_at if invoice else None
    return queue_email(
        kind,
        to=to,
        subject=(
            f'Invoice for {course} - Complete Your Payment - Skill Shikshya' if balance > 0
            else f'Invoice for {course} - Skill Shikshya'
        ),
        template='lead/emails/invoice.html',
        context={
            'name': _name(enrollment),
            'course': course,
            'invoice_number': invoice.invoice_number if invoice else '',
            'invoice_rows': [
                ('Invoice Number', invoice.invoice_number if invoice else ''),
                ('Date', day(created.astimezone(NEPAL)) if created else ''),
                ('Course', course),
                ('Student ID', student.student_id if student else ''),
                ('Student Name', _name(enrollment)),
                ('Email', recipient(enrollment)),
                ('Phone', _phone(enrollment)),
                *batch_rows(enrollment),
            ],
            'money_rows': [
                ('Course Fee', npr(enrollment.listed_fee)),
                ('Discount Applied', npr(discount) if discount else ''),
                ('Amount to Pay', npr(enrollment.agreed_amount)),
                ('Paid So Far', npr(paid) if paid else ''),
                ('Due Amount', npr(balance)),
            ],
            'payment_status': 'Paid' if balance <= 0 else ('Partial' if paid > 0 else 'Pending'),
            'schedule': _schedule(enrollment),
            'due': balance > 0,
        },
        lead=enrollment.lead, enrollment=enrollment, invoice=invoice, cc=_invoice_cc(), user=user,
    )


def enrollment_confirmed(enrollment, invoice, *, user=None):
    """To the student, when the enrollment is confirmed: the fee invoice."""
    return _invoice_email(
        EmailLog.Kind.ENROLLMENT_CONFIRMED, enrollment, invoice, to=recipient(enrollment), user=user,
    )


def _next_due(enrollment):
    from apps.lead.services import due_rows

    for row in due_rows(enrollment):
        if row['left'] > 0:
            return row
    return None


def _receipt_email(kind, enrollment, receipt, payment, *, to, amount, total_paid, balance, next_due, user):
    """A payment's receipt, in the website's "Payment Received" email. The receipt PDF goes with it."""
    course = enrollment.course.name
    discount = _discount(enrollment)
    if next_due:
        due_on = day(next_due['due_on'])
        next_payment = f"{npr(next_due['left'])} due on {due_on}" if due_on else npr(next_due['left'])
    else:
        next_payment = ''
    return queue_email(
        kind,
        to=to,
        subject='Payment Received - Thank You for Your Payment - Skill Shikshya',
        template='lead/emails/payment_received.html',
        context={
            'name': _name(enrollment),
            'course': course,
            'amount': npr(amount),
            'receipt_number': receipt.invoice_number if receipt else '',
            'confirmation_rows': [
                ('Receipt Number', receipt.invoice_number if receipt else ''),
                ('Transaction ID', (payment.transaction_reference or '') if payment else ''),
                ('Date', when(payment.payment_date) if payment else ''),
                ('Amount Paid', npr(amount)),
                ('Payment Method', payment.account_name if payment else ''),
            ],
            'info_rows': [
                ('Course', course),
                ('Course Fee', npr(enrollment.listed_fee)),
                ('Discount Applied', npr(discount) if discount else ''),
                ('Total Paid', npr(total_paid)),
                ('Remaining Balance', npr(balance)),
                ('Next Payment', next_payment),
            ],
            'payment_status': 'Paid' if balance <= 0 else 'Partial',
        },
        lead=enrollment.lead, enrollment=enrollment, invoice=receipt, cc=_invoice_cc(), user=user,
    )


def payment_received(payment, receipt, *, user=None):
    """To the student, when a payment is received. The receipt goes with it."""
    enrollment = payment.enrollment
    return _receipt_email(
        EmailLog.Kind.PAYMENT_RECEIVED, enrollment, receipt, payment, to=recipient(enrollment),
        amount=payment.amount, total_paid=_paid(enrollment), balance=_balance(enrollment),
        next_due=_next_due(enrollment), user=user,
    )


def invoice_again(invoice, *, user=None):
    """An invoice or receipt sent again, as the email it first went out with."""
    enrollment = invoice.enrollment
    to = invoice.emailed_to or recipient(enrollment)
    if invoice.type == 'payment':
        # The numbers as they were when this payment came in, like the receipt PDF.
        return _receipt_email(
            EmailLog.Kind.INVOICE, enrollment, invoice, invoice.payment, to=to,
            amount=invoice.amount, total_paid=invoice.total_paid_so_far,
            balance=max(invoice.remaining_balance, Decimal('0')), next_due=None, user=user,
        )
    return _invoice_email(EmailLog.Kind.INVOICE, enrollment, invoice, to=to, user=user)


HIDDEN = '•' * 8


def _teams_cc():
    """Addresses copied on Teams sign-in emails (Invoices › Email settings)."""
    from apps.invoices.services import teams_cc

    return teams_cc()


def teams_details(licence, password, *, user=None):
    """To the student: the website's "You're In!" email with their Teams sign-in.

    Sent now, never queued; the log keeps the password hidden. Courses ticked
    Coding also get the VS Code install guide.
    """
    enrollment = licence.enrollment
    course = enrollment.course
    context = {
        'name': _name(enrollment),
        'course': course.name,
        'coding': course.is_coding,
        'account': licence.account,
        'password': password,
        'rows': [
            ('Full Name', _name(enrollment)),
            ('Email Address', recipient(enrollment)),
            ('Phone', _phone(enrollment)),
            ('Course Enrolled', course.name),
            *batch_rows(enrollment),
        ],
    }
    return send_now(
        EmailLog.Kind.TEAMS_ACCOUNT,
        to=recipient(enrollment),
        subject=f"Welcome to Skill Shikshya - You're In! {course.name} Enrollment Confirmed",
        template='lead/emails/teams_account.html',
        context=context,
        hidden_context={'password': HIDDEN},
        lead=enrollment.lead, enrollment=enrollment, cc=_teams_cc(), user=user,
    )
