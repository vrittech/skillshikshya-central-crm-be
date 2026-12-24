"""The emails sent about leads and students, and who gets each one.

- Lead assigned: to the counselor the lead is given to. An import sends
  one email per counselor listing all the leads they got.
- Enrollment received: to the lead, when an enrollment is saved as pending.
- Enrollment confirmed: to the student, with the fee invoice attached.
- Payment received: to the student, with the receipt attached.
- Invoice: an invoice or receipt sent again.
- Payment reminder: to the student, before a due date, on it and when it is
  late (apps.lead.reminders), or sent by hand from the enrollment.
- Teams account: the student's Teams sign-in, sent straight away. The
  password is in the email only; the log keeps it hidden.
- Welcome, Teams later: the same welcome, sent by hand to a student whose
  Teams access waits for payment, with an optional note from staff. Adding
  the licence later sends the Teams sign-in email as usual.
- Course syllabus: to a lead, sent by a counselor from the lead.
- Enquiry received: to a lead added in the CRM with an email (off unless
  turned on).

Each workspace can turn these off, change their words and copy others in
(Email templates › Automatic, see apps.lead.auto_emails); the look comes from
Email templates › Design.

The emails to students copy the website's (skillshikshya.com) emails: the
same design, wording and subjects (templates in emails/student/). They have
no payment link: the website's payment page only knows website enrollments.
The emails about money link to the student's fee page instead
(apps.lead.fee_page): what is paid and due, and every invoice and receipt.

Each one is logged in EmailLog
(see apps.global_config.mailer) and shows on the lead's History tab.
"""
import re
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings

from apps.global_config.mailer import queue_email, send_now
from apps.global_config.models import EmailLog
from apps.lead import auto_emails
from apps.lead.fee_page import fee_link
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


def _first(name):
    return (name or '').strip().split(' ')[0]


def batch_rows(enrollment):
    batch = enrollment.current_batch or enrollment.batch
    if batch is None:
        return [('Batch', 'To be assigned')]
    from apps.course.models import shift_of

    shift = shift_of(enrollment, batch)
    times = ''
    if shift and shift.start_time and shift.end_time:
        times = f'{_time(shift.start_time)} – {_time(shift.end_time)}'
    return [
        ('Batch', batch.name),
        ('Class time', f'{shift.name}, {times}' if shift and times else (shift.name if shift else '')),
        ('Starts on', day(batch.start_date)),
        ('Mode', batch.mode_name),
    ]


# Left out of the two Teams emails ("You're In!" and the welcome without Teams).
NOT_IN_TEAMS_EMAILS = ('Class time', 'Starts on')


def teams_batch_rows(rows):
    """batch_rows without the class time and start date, for the Teams emails."""
    return [row for row in rows if row[0] not in NOT_IN_TEAMS_EMAILS]


def lead_assigned(lead, *, user=None):
    """To the counselor the lead was given to. Not when they gave it to themselves."""
    counselor = lead.assigned_counselor
    if counselor is None or (user is not None and user.pk == counselor.pk):
        return None
    if not auto_emails.is_on(EmailLog.Kind.LEAD_ASSIGNED):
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
    if not auto_emails.is_on(EmailLog.Kind.LEAD_ASSIGNED):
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


def _batch_values(enrollment):
    batch = enrollment.current_batch or enrollment.batch
    return {'batch': batch.name if batch else '', 'starts_on': day(batch.start_date) if batch else ''}


def enrollment_values(enrollment):
    """The {{variables}} of an email about an enrollment."""
    name = _name(enrollment)
    return {
        'first_name': _first(name),
        'name': name,
        'email': recipient(enrollment),
        'phone': _phone(enrollment),
        'course': enrollment.course.name,
        **_batch_values(enrollment),
        'course_fee': npr(enrollment.listed_fee),
        'total_to_pay': npr(enrollment.agreed_amount),
        'balance': npr(_balance(enrollment)),
    }


def _words(kind, values, subject=None):
    words = auto_emails.filled(kind, values, subject=subject)
    return words, {'message': words.message, 'closing': words.closing, 'signoff': words.signoff}


def enrollment_received(enrollment, *, user=None):
    """To the lead, when an enrollment is saved as pending: the website's "Secure your seat" email."""
    kind = EmailLog.Kind.ENROLLMENT_PENDING
    if not auto_emails.is_on(kind):
        return None
    course = enrollment.course
    discount = _discount(enrollment)
    words, texts = _words(kind, enrollment_values(enrollment))
    return queue_email(
        kind,
        to=recipient(enrollment),
        subject=words.subject,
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
            **texts,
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
    """The fee invoice, in the website's invoice email. Its PDF goes with it.

    The words and CC are Enrollment confirmed's, also when an invoice is sent again.
    """
    words_kind = EmailLog.Kind.ENROLLMENT_CONFIRMED
    course = enrollment.course.name
    student = enrollment.student
    paid, balance, discount = _paid(enrollment), _balance(enrollment), _discount(enrollment)
    created = invoice.created_at if invoice else None
    words, texts = _words(
        words_kind, enrollment_values(enrollment),
        subject=None if balance > 0 else 'Invoice for {{course}} - Skill Shikshya',
    )
    return queue_email(
        kind,
        to=to,
        subject=words.subject,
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
            'fee_link': fee_link(enrollment),
            'terms_url': settings.TERMS_URL,
            **texts,
        },
        lead=enrollment.lead, enrollment=enrollment, invoice=invoice,
        cc=auto_emails.cc_for(words_kind), user=user,
    )


def enrollment_confirmed(enrollment, invoice, *, user=None):
    """To the student, when the enrollment is confirmed: the fee invoice."""
    if not auto_emails.is_on(EmailLog.Kind.ENROLLMENT_CONFIRMED):
        return None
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
    """A payment's receipt, in the website's "Payment Received" email. The receipt PDF goes with it.

    The words and CC are Payment received's, also when a receipt is sent again.
    """
    words_kind = EmailLog.Kind.PAYMENT_RECEIVED
    course = enrollment.course.name
    discount = _discount(enrollment)
    if next_due:
        due_on = day(next_due['due_on'])
        next_payment = f"{npr(next_due['left'])} due on {due_on}" if due_on else npr(next_due['left'])
    else:
        next_payment = ''
    values = {
        **enrollment_values(enrollment),
        'amount': npr(amount),
        'balance': npr(balance),
        'receipt_number': receipt.invoice_number if receipt else '',
    }
    words, texts = _words(words_kind, values)
    return queue_email(
        kind,
        to=to,
        subject=words.subject,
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
                ('Amount to Pay', npr(enrollment.agreed_amount)),
                ('Total Paid', npr(total_paid)),
                ('Remaining Balance', npr(balance)),
                ('Next Payment', next_payment),
            ],
            'payment_status': 'Paid' if balance <= 0 else 'Partial',
            'fee_link': fee_link(enrollment),
            **texts,
        },
        lead=enrollment.lead, enrollment=enrollment, invoice=receipt,
        cc=auto_emails.cc_for(words_kind), user=user,
    )


def payment_received(payment, receipt, *, user=None):
    """To the student, when a payment is received. The receipt goes with it."""
    if not auto_emails.is_on(EmailLog.Kind.PAYMENT_RECEIVED):
        return None
    enrollment = payment.enrollment
    return _receipt_email(
        EmailLog.Kind.PAYMENT_RECEIVED, enrollment, receipt, payment, to=recipient(enrollment),
        amount=payment.amount, total_paid=_paid(enrollment), balance=_balance(enrollment),
        next_due=_next_due(enrollment), user=user,
    )


def invoice_again(invoice, *, user=None):
    """An invoice or receipt sent again, as the email it first went out with.

    Sent even when the automatic email is turned off: someone asked for it.
    """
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



def _days(n):
    return f'{n} {"day" if n == 1 else "days"}'


def due_text(due_on, days_late):
    """When a due date is, as the reminder says it: '15 Dec 2026 (7 days late)'."""
    if due_on is None:
        return 'Now'
    if days_late > 0:
        return f'{day(due_on)} ({_days(days_late)} late)'
    if days_late == 0:
        return f'{day(due_on)} (today)'
    return f'{day(due_on)} (in {_days(-days_late)})'


def reminder_title(items):
    """'Payment overdue', 'Payment due today' or 'Payment reminder', by the latest item."""
    latest = max(item['days_late'] for item in items)
    if latest > 0:
        return 'Payment overdue'
    if latest == 0:
        return 'Payment due today'
    return 'Payment reminder'


def payment_reminder(enrollment, items, *, user=None):
    """To the student: the amounts due soon, today or late, with the whole fee and the fee page.

    items: [{due_on, amount, days_late}], from apps.lead.reminders. Sent
    straight away, so the reminder knows at once whether it went.
    """
    kind = EmailLog.Kind.PAYMENT_REMINDER
    items = sorted(items, key=lambda item: (item['due_on'] is not None, item['due_on']))
    paid, balance, discount = _paid(enrollment), _balance(enrollment), _discount(enrollment)
    amount_due = sum((Decimal(item['amount']) for item in items), Decimal('0'))
    first = items[0]['due_on'] if items else None
    values = {
        **enrollment_values(enrollment),
        'reminder': reminder_title(items),
        'amount_due': npr(amount_due),
        'due_on': day(first) if first else 'now',
    }
    words, texts = _words(kind, values)
    context = {
        'name': _name(enrollment),
        'course': enrollment.course.name,
        'title': values['reminder'],
        'amount_due': values['amount_due'],
        'due_rows': [(due_text(item['due_on'], item['days_late']), npr(item['amount'])) for item in items],
        'money_rows': [
            ('Course', enrollment.course.name),
            ('Course Fee', npr(enrollment.listed_fee)),
            ('Discount Applied', npr(discount) if discount else ''),
            ('Amount to Pay', npr(enrollment.agreed_amount)),
            ('Paid So Far', npr(paid) if paid else ''),
            ('Due Amount', npr(balance)),
        ],
        'payment_status': 'Paid' if balance <= 0 else ('Partial' if paid > 0 else 'Pending'),
        'schedule': _schedule(enrollment),
        'fee_link': fee_link(enrollment),
        **texts,
    }
    return send_now(
        kind,
        to=recipient(enrollment),
        subject=words.subject,
        template='lead/emails/payment_reminder.html',
        context=context,
        hidden_context={},
        lead=enrollment.lead, enrollment=enrollment,
        cc=auto_emails.cc_for(kind), user=user,
    )

HIDDEN = '•' * 8


def teams_details(licence, password, *, user=None):
    """To the student: the website's "You're In!" email with their Teams sign-in.

    Sent now, never queued; the log keeps the password hidden. Licences marked
    coding also get the VS Code install guide.
    """
    kind = EmailLog.Kind.TEAMS_ACCOUNT
    enrollment = licence.enrollment
    course = enrollment.course
    words, texts = _words(kind, {**enrollment_values(enrollment), 'teams_account': licence.account})
    context = {
        'name': _name(enrollment),
        'course': course.name,
        'coding': licence.is_coding,
        'account': licence.account,
        'password': password,
        'rows': [
            ('Full Name', _name(enrollment)),
            ('Email Address', recipient(enrollment)),
            ('Phone', _phone(enrollment)),
            ('Course Enrolled', course.name),
            *teams_batch_rows(batch_rows(enrollment)),
        ],
        **texts,
    }
    return send_now(
        kind,
        to=recipient(enrollment),
        subject=words.subject,
        template='lead/emails/teams_account.html',
        context=context,
        hidden_context={'password': HIDDEN},
        lead=enrollment.lead, enrollment=enrollment, cc=auto_emails.cc_for(kind), user=user,
    )


def _teams_pending_email(enrollment, note):
    """What the welcome-without-Teams email is made of, for sending or previewing."""
    kind = EmailLog.Kind.TEAMS_PENDING
    course = enrollment.course
    paid, balance = _paid(enrollment), _balance(enrollment)
    words, texts = _words(kind, enrollment_values(enrollment))
    return {
        'to': recipient(enrollment),
        'subject': words.subject,
        'template': 'lead/emails/teams_pending.html',
        'context': {
            'name': _name(enrollment),
            'course': course.name,
            'rows': [
                ('Full Name', _name(enrollment)),
                ('Email Address', recipient(enrollment)),
                ('Phone', _phone(enrollment)),
                ('Course Enrolled', course.name),
                *teams_batch_rows(batch_rows(enrollment)),
            ],
            'money_rows': [
                ('Amount to Pay', npr(enrollment.agreed_amount)),
                ('Paid So Far', npr(paid) if paid else ''),
                ('Due Amount', npr(balance)),
            ],
            'due': balance > 0,
            'fee_link': fee_link(enrollment),
            'note': (note or '').strip(),
            **texts,
        },
        'cc': auto_emails.cc_for(kind),
    }


def teams_pending(enrollment, *, note='', user=None):
    """To the student: the welcome email without a Teams sign-in yet.

    Says Teams access follows once the enrollment payment is made, shows what
    is left to pay with the fee page, and the staff's note when given.
    """
    email = _teams_pending_email(enrollment, note)
    return send_now(
        EmailLog.Kind.TEAMS_PENDING,
        **email,
        hidden_context={},  # nothing secret: the log keeps it as sent
        lead=enrollment.lead, enrollment=enrollment, user=user,
    )


def teams_pending_preview(enrollment, *, note=''):
    """The same email, rendered and not sent: {to, cc, subject, html}."""
    from apps.global_config.mailer import render_email

    email = _teams_pending_email(enrollment, note)
    html, _ = render_email(email['template'], email['context'])
    return {'to': email['to'], 'cc': email['cc'], 'subject': email['subject'], 'html': html}


# Emails to leads -------------------------------------------------------------------


def lead_values(lead):
    """The {{variables}} of an email to a lead."""
    from apps.lead.lead_mail import _course, _course_fee, _course_name, _next_batch

    name = (lead.full_name or lead.username or '').strip()
    counselor = lead.assigned_counselor
    course = _course(lead)
    return {
        'first_name': _first(name),
        'name': name,
        'email': lead.email or '',
        'phone': phone_text(lead.phone),
        'course': _course_name(lead),
        'counselor': counselor.name if counselor else '',
        'counselor_phone': phone_text(counselor.phone) if counselor else '',
        'course_fee': _course_fee(lead),
        'next_batch': _next_batch(lead),
        'syllabus_link': (course.syllabus or '') if course else '',
    }


def lead_rows(values):
    return [
        ('Full Name', values['name']),
        ('Email Address', values['email']),
        ('Phone Number', values['phone']),
        ('Course', values['course']),
    ]


def enquiry_received(lead, *, user=None):
    """To a lead added in the CRM with an email, when Enquiry received is turned on."""
    kind = EmailLog.Kind.ENQUIRY_RECEIVED
    if not lead.email or not auto_emails.is_on(kind):
        return None
    values = lead_values(lead)
    words, texts = _words(kind, values)
    return queue_email(
        kind,
        to=lead.email,
        subject=words.subject,
        template='lead/emails/enquiry_received.html',
        context={'name': values['name'], 'course': values['course'], 'rows': lead_rows(values), **texts},
        lead=lead, user=user,
    )


def course_syllabus(lead, *, user=None):
    """To a lead: their course's syllabus. Replies go to the counselor who sent it."""
    from apps.lead.lead_mail import _course

    kind = EmailLog.Kind.COURSE_SYLLABUS
    course = _course(lead)
    values = lead_values(lead)
    words, texts = _words(kind, values)
    return queue_email(
        kind,
        to=lead.email or '',
        subject=words.subject,
        template='lead/emails/course_syllabus.html',
        context={
            'name': values['name'],
            'course': values['course'],
            'syllabus': course.syllabus if course else '',
            'rows': [
                ('Course', values['course']),
                ('Course Fee', values['course_fee']),
                ('Next Batch Starts', values['next_batch']),
            ],
            **texts,
        },
        lead=lead, user=user, reply_to=(user.email if user else '') or '',
    )
