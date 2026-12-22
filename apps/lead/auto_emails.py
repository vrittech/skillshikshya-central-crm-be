"""The automatic emails, as Email templates › Automatic lists them.

Each one has built-in words (below, the website's wording) that a workspace
can change: the subject, the message above the details, the closing words
under them and the sign-off, all with {{variables}}. It can also be turned
off (when the email allows it) and copy other addresses (CC). The details
tables, Teams sign-in and payment numbers stay as built, from the record.

Payment reminder's switch and days are the workspace's ReminderConfig
(apps.lead.reminders): the email page is where they are changed.
"""
from dataclasses import dataclass, field

from apps.global_config.models import AutoEmail, EmailLog

Kind = EmailLog.Kind


def _mail():
    # Imported when used: apps.lead.lead_mail imports apps.lead.emails, which imports this.
    from apps.lead import lead_mail

    return lead_mail


@dataclass(frozen=True)
class Var:
    key: str
    label: str
    sample: str


_VARS = [
    Var('first_name', 'First name', 'Sita'),
    Var('name', 'Full name', 'Sita Sharma'),
    Var('email', 'Email', 'sita@example.com'),
    Var('phone', 'Phone', '986-0534340'),
    Var('course', 'Course', 'Cybersecurity Job Ready Program'),
    Var('batch', 'Batch', 'CS-2027-01'),
    Var('starts_on', 'Starts on', '15 Jan 2027'),
    Var('next_batch', 'Next batch starts', '15 Jan 2027'),
    Var('course_fee', 'Course fee', 'NPR 30,000'),
    Var('total_to_pay', 'Total to pay', 'NPR 25,000'),
    Var('amount', 'Amount paid', 'NPR 20,000'),
    Var('balance', 'Balance', 'NPR 5,000'),
    Var('receipt_number', 'Receipt number', 'RC-2026-000123'),
    Var('teams_account', 'Teams account', 'student1782@vrittechnologies.edu.np'),
    Var('syllabus_link', 'Syllabus link', 'https://skillshikshya.com/syllabus.pdf'),
    Var('counselor', 'Counselor', 'Ram Thapa'),
    Var('counselor_phone', 'Counselor phone', '980-1234567'),
    Var('reminder', 'Reminder', 'Payment due today'),
    Var('amount_due', 'Amount due', 'NPR 10,000'),
    Var('due_on', 'Due on', '15 Jan 2027'),
    Var('certificate_number', 'Certificate number', 'CJRP270001'),
    Var('verify_link', 'Verify link', 'https://skillshikshya.com/verify-certificates/CJRP270001'),
]
VARS = {v.key: v for v in _VARS}
PERSON = ('first_name', 'name', 'email', 'phone', 'course')
ENROLLED = (*PERSON, 'batch', 'starts_on', 'course_fee', 'total_to_pay', 'balance')
LEAD = (*PERSON, 'counselor', 'counselor_phone')


@dataclass(frozen=True)
class AutoKind:
    kind: str
    label: str
    to: str
    when: str
    subject: str = ''
    message: str = ''
    closing: str = ''
    signoff: str = ''
    variables: tuple = field(default_factory=tuple)
    can_turn_off: bool = True
    on_by_default: bool = True
    has_cc: bool = False
    # Only the on/off switch: the words are built from the record.
    words: bool = True


KINDS = [
    AutoKind(
        Kind.ENROLLMENT_PENDING, 'Enrollment received', 'Lead', 'Enrollment saved as pending',
        subject='Welcome to Skill Shikshya - Secure Your Seat in {{course}} - Skill Shikshya',
        message='<p>Thank you for your interest in Skill Shikshya! We have successfully received your '
                'registration for the {{course}}.</p>',
        closing="<p>We're excited to have you join our learning community and look forward to helping you "
                'achieve your career goals!</p>',
        variables=ENROLLED,
    ),
    AutoKind(
        Kind.ENROLLMENT_CONFIRMED, 'Enrollment confirmed', 'Student', 'Enrollment confirmed, with the invoice',
        subject='Invoice for {{course}} - Complete Your Payment - Skill Shikshya',
        message='<p>Thank you for proceeding with your enrollment for {{course}} at Skill Shikshya!</p>',
        closing='<p>We look forward to welcoming you to the Skill Shikshya family!</p>',
        signoff='SkillShikshya Accounts Department.',
        variables=ENROLLED, has_cc=True,
    ),
    AutoKind(
        Kind.PAYMENT_RECEIVED, 'Payment received', 'Student', 'Payment recorded, with the receipt',
        subject='Payment Received - Thank You for Your Payment - Skill Shikshya',
        message='<p>Thank you! We have successfully received your payment for {{course}}.</p>',
        closing='<p>Thank you for choosing Skill Shikshya for your learning journey!</p>',
        signoff='SkillShikshya Accounts Department.',
        variables=(*ENROLLED, 'amount', 'receipt_number'), has_cc=True,
    ),
    AutoKind(
        Kind.PAYMENT_REMINDER, 'Payment reminder', 'Student', 'Before a due date, on it and when late',
        subject='{{reminder}}: {{course}} - Skill Shikshya',
        message='<p>This is a reminder about your payment for {{course}} at Skill Shikshya.</p>',
        closing='<p>Already paid? Reply to this email with your payment screenshot and we will update '
                'your account.</p>',
        signoff='SkillShikshya Accounts Department.',
        variables=(*ENROLLED, 'reminder', 'amount_due', 'due_on'), on_by_default=False, has_cc=True,
    ),
    AutoKind(
        Kind.TEAMS_ACCOUNT, 'Teams sign-in', 'Student', 'Teams licence given with sign-in details',
        subject="Welcome to Skill Shikshya - You're In! {{course}} Enrollment Confirmed",
        message="<p>Woohoo you're officially enrolled in {{course}}! 🎉</p>"
                '<p>We are absolutely thrilled to welcome you to the Skill Shikshya family! This is the '
                'beginning of an exciting journey in the world of your desired career. We believe in your '
                'potential to achieve great things and are here to support you every step of the way.</p>',
        closing="<p>Welcome aboard, {{name}}! Your learning adventure begins now let's make it "
                'extraordinary! 🌟</p><p>Embrace the challenges ahead with confidence and dedication. '
                'Your hard work and passion will lead you to success!</p>',
        variables=(*ENROLLED, 'teams_account'), can_turn_off=False, has_cc=True,
    ),
    AutoKind(
        Kind.TEAMS_PENDING, 'Welcome (Teams later)', 'Student',
        'Sent by hand to a student whose Teams access waits for payment',
        subject="Welcome to Skill Shikshya - You're In! {{course}} Enrollment Confirmed",
        message="<p>Woohoo you're officially enrolled in {{course}}! 🎉</p>"
                '<p>We are absolutely thrilled to welcome you to the Skill Shikshya family! This is the '
                'beginning of an exciting journey in the world of your desired career. We believe in your '
                'potential to achieve great things and are here to support you every step of the way.</p>',
        closing="<p>Welcome aboard, {{name}}! We can't wait to see you in class. If you have any questions "
                'about your enrollment or payment, simply reply to this email and our team will be happy '
                'to help.</p>',
        variables=ENROLLED, can_turn_off=False, has_cc=True,
    ),
    AutoKind(
        Kind.COURSE_SYLLABUS, 'Course syllabus', 'Lead', 'Sent from the lead',
        subject='Your Requested Course Syllabus – {{course}} 📘',
        message="<p>Thank you for requesting the syllabus for {{course}} at Skill Shikshya. Here's your copy:</p>",
        closing='<p>We regularly update session schedules, so stay tuned for the latest dates.</p>',
        variables=(*LEAD, 'syllabus_link', 'course_fee', 'next_batch'), can_turn_off=False,
    ),
    AutoKind(
        Kind.ENQUIRY_RECEIVED, 'Enquiry received', 'Lead', 'Lead added in the CRM with an email',
        subject='Thank You for Contacting Skill Shikshya - Will Get Back to You Soon ✨',
        message='<p>Thank you for reaching out to us with your query.</p>'
                '<p>We truly value your interest and have successfully received your message. Our dedicated '
                'team is already reviewing the details you shared, and one of our representatives will get '
                'back to you shortly with the support or information you need.</p>',
        closing="<p>We'll review your query carefully and get back to you at the earliest.</p>",
        variables=LEAD, on_by_default=False,
    ),
    AutoKind(
        # The website admin's email word for word (course/emails/certificate.html).
        Kind.CERTIFICATE, 'Certificate', 'Student', 'Certificate saved and sent, with the PDF',
        variables=(*PERSON, 'batch', 'certificate_number', 'verify_link'), has_cc=True, words=False,
    ),
    AutoKind(
        Kind.LEAD_ASSIGNED, 'Lead assigned', 'Counselor', 'Lead given to a counselor', words=False,
    ),
]
BY_KIND = {k.kind: k for k in KINDS}


def settings_for(kind):
    return AutoEmail.objects.filter(kind=kind).select_related('updated_by').first()


def reminder_config():
    """The workspace's payment reminder switch and days."""
    from apps.lead.models import ReminderConfig

    return ReminderConfig.load()


REMINDER_DAYS = ('days_before', 'late_days', 'call_days')


def is_on(kind):
    if kind == Kind.PAYMENT_REMINDER:
        return reminder_config().is_active
    row = settings_for(kind)
    return row.enabled if row is not None else BY_KIND[kind].on_by_default


def cc_for(kind):
    row = settings_for(kind)
    return list(row.cc) if row is not None and BY_KIND[kind].has_cc else []


@dataclass(frozen=True)
class Words:
    subject: str
    message: str
    closing: str
    signoff: str


NAMES = ('subject', 'message', 'closing', 'signoff')
_LOOK_UP = object()


def _written(name, row, draft):
    """What the workspace wrote: the draft's when given, else the saved row's ('' = built in)."""
    if draft is not None and name in draft:
        return draft[name] or ''
    return (getattr(row, name) if row is not None else '') or ''


def words_in_use(kind, row=_LOOK_UP, draft=None):
    """The words as written (not filled): a draft's, else saved, else built in."""
    spec = BY_KIND[kind]
    row = settings_for(kind) if row is _LOOK_UP else row
    return Words(**{name: _written(name, row, draft) or getattr(spec, name) for name in NAMES})


def _styled(html, values):
    if _mail().is_blank(html):
        return ''
    return _mail().clean_html(_mail().fill(_mail().clean_html(html), values, html=True), styled=True)


def filled(kind, values, *, draft=None, subject=None):
    """The words with the record's values in place, ready for the email.

    `subject` is the built-in subject to use when none was written (some
    emails pick theirs by the record, like an invoice with nothing left to pay).
    """
    spec = BY_KIND[kind]
    row = settings_for(kind)
    written = {name: _written(name, row, draft) for name in NAMES}
    return Words(
        subject=' '.join(_mail().fill(written['subject'] or subject or spec.subject, values, html=False).split()),
        message=_styled(written['message'] or spec.message, values),
        closing=_styled(written['closing'] or spec.closing, values),
        signoff=_mail().fill(written['signoff'] or spec.signoff, values, html=False).strip(),
    )


def unknown_variables(kind, *texts):
    allowed = set(BY_KIND[kind].variables)
    found = []
    for text in texts:
        for key in _mail().TOKEN.findall(text or ''):
            if key not in allowed and key not in found:
                found.append(key)
    return found


def sample_values(kind):
    return {key: VARS[key].sample for key in BY_KIND[kind].variables}


def _person(user):
    return (user.name or user.email) if user else ''


def payload(spec, row=None):
    words = words_in_use(spec.kind, row) if spec.words else None
    enabled = row.enabled if row is not None else spec.on_by_default
    reminder = None
    if spec.kind == Kind.PAYMENT_REMINDER:
        config = reminder_config()
        enabled = config.is_active
        reminder = {name: getattr(config, name) for name in REMINDER_DAYS}
    return {
        'kind': spec.kind,
        'label': spec.label,
        'to': spec.to,
        'when': spec.when,
        'enabled': enabled,
        'reminder': reminder,
        'can_turn_off': spec.can_turn_off,
        'words': spec.words,
        'has_cc': spec.has_cc,
        'subject': words.subject if words else '',
        'message': words.message if words else '',
        'closing': words.closing if words else '',
        'signoff': words.signoff if words else '',
        'cc': list(row.cc) if row is not None else [],
        'built_in': {
            'subject': spec.subject, 'message': spec.message, 'closing': spec.closing, 'signoff': spec.signoff,
        },
        'changed': row is not None and any(getattr(row, n) for n in ('subject', 'message', 'closing', 'signoff')),
        'variables': [
            {'key': key, 'label': VARS[key].label, 'sample': VARS[key].sample} for key in spec.variables
        ],
        'updated_at': row.updated_at if row is not None else None,
        'updated_by_name': _person(row.updated_by) if row is not None else '',
    }


def all_payloads():
    rows = {row.kind: row for row in AutoEmail.objects.select_related('updated_by')}
    return [payload(spec, rows.get(spec.kind)) for spec in KINDS]


def _same(a, b):
    return ' '.join((a or '').split()) == ' '.join((b or '').split())


def save(kind, data, *, user):
    """Save the form. Words equal to the built-in ones are kept blank, so a
    later change to the built-in words reaches this workspace too."""
    spec = BY_KIND[kind]
    row = settings_for(kind) or AutoEmail(kind=kind, enabled=spec.on_by_default)
    if spec.can_turn_off and 'enabled' in data:
        row.enabled = data['enabled']
    if kind == Kind.PAYMENT_REMINDER:
        config = reminder_config()
        if 'enabled' in data:
            config.is_active = data['enabled']
        for name in REMINDER_DAYS:
            if name in data:
                setattr(config, name, data[name])
        config.save()
        row.enabled = config.is_active
    if spec.words:
        for name in ('subject', 'signoff'):
            if name in data:
                value = ' '.join((data[name] or '').split())
                setattr(row, name, '' if _same(value, getattr(spec, name)) else value)
        for name in ('message', 'closing'):
            if name in data:
                value = '' if _mail().is_blank(data[name]) else _mail().clean_html(data[name])
                setattr(row, name, '' if _same(value, _mail().clean_html(getattr(spec, name))) else value)
    if spec.has_cc and 'cc' in data:
        seen = []
        for address in data['cc']:
            address = address.strip().lower()
            if address and address not in seen:
                seen.append(address)
        row.cc = seen
    row.updated_by = user
    row.save()
    return row
