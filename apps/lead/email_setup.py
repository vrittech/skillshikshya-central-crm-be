"""Email templates › Automatic and Design: admins only.

GET emails/automatic/            every automatic email: on or off, its words, CC and variables
PUT emails/automatic/<kind>/     save one (words equal to the built-in ones stay built in)
POST emails/automatic/<kind>/reset/   back to the built-in words (the switch and CC stay)
POST emails/automatic/<kind>/test/    send it to me with example values (draft words and design allowed)
GET/PUT emails/design/           the look of every email
POST emails/preview/             one email with example values, with unsaved words or design
"""
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from rest_framework import serializers, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from apps.global_config.email_design import FIELDS, NETWORKS, as_dict, design, design_with, saved_design
from apps.global_config.mailer import _from_address, error_text, organisation, render_email
from apps.global_config.models import EmailDesign, EmailLog
from apps.lead import auto_emails
from apps.lead.emails import npr, teams_batch_rows

Kind = EmailLog.Kind

# Sample emails ----------------------------------------------------------------------

SAMPLE_PASSWORD = 'Welcome#2027'
SAMPLE_FEE_LINK = 'https://leads.skillshikshya.com/fees/sample'


def sample_email(kind, *, words=None, look=None, password=SAMPLE_PASSWORD):
    """(subject, html, text) of an automatic email filled with example values."""
    values = auto_emails.sample_values(kind)
    filled = auto_emails.filled(kind, values, draft=words)
    texts = {'message': filled.message, 'closing': filled.closing, 'signoff': filled.signoff}
    person = {'name': values.get('name', 'Sita Sharma'), 'course': values.get('course', '')}
    batch_rows = [
        ('Batch', values.get('batch', '')), ('Class time', 'Morning, 7:00 AM – 9:00 AM'),
        ('Starts on', values.get('starts_on', '')), ('Mode', 'Physical'),
    ]
    contact = [
        ('Email Address', values.get('email', '')), ('Phone', values.get('phone', '')),
    ]
    if kind == Kind.ENROLLMENT_PENDING:
        template = 'lead/emails/enrollment_received.html'
        context = {
            'rows': [('Name', person['name']), *contact, ('Course Selected', person['course']), *batch_rows,
                     ('Course Fee', values['course_fee']), ('Discount', npr(5000)),
                     ('Amount to Pay', values['total_to_pay'])],
            'syllabus': values.get('syllabus_link') or 'https://skillshikshya.com',
        }
    elif kind == Kind.ENROLLMENT_CONFIRMED:
        template = 'lead/emails/invoice.html'
        context = {
            'invoice_number': 'INV-2026-000123',
            'invoice_rows': [('Invoice Number', 'INV-2026-000123'), ('Date', '7 Dec 2026'),
                             ('Course', person['course']), ('Student ID', 'SS-2026-0042'),
                             ('Student Name', person['name']), *contact, *batch_rows],
            'money_rows': [('Course Fee', values['course_fee']), ('Discount Applied', npr(5000)),
                           ('Amount to Pay', values['total_to_pay']), ('Paid So Far', npr(20000)),
                           ('Due Amount', values['balance'])],
            'payment_status': 'Partial',
            'schedule': [],
            'due': True,
            'fee_link': SAMPLE_FEE_LINK,
            'terms_url': settings.TERMS_URL,
        }
    elif kind == Kind.PAYMENT_RECEIVED:
        template = 'lead/emails/payment_received.html'
        context = {
            'amount': values['amount'],
            'receipt_number': values['receipt_number'],
            'confirmation_rows': [('Receipt Number', values['receipt_number']), ('Transaction ID', '136449'),
                                  ('Date', '7 Dec 2026, 11:30 AM'), ('Amount Paid', values['amount']),
                                  ('Payment Method', 'FonePay')],
            'info_rows': [('Course', person['course']), ('Course Fee', values['course_fee']),
                          ('Discount Applied', npr(5000)), ('Amount to Pay', values['total_to_pay']),
                          ('Total Paid', values['amount']),
                          ('Remaining Balance', values['balance']), ('Next Payment', f"{values['balance']} due on 7 Jan 2027")],
            'payment_status': 'Partial',
            'fee_link': SAMPLE_FEE_LINK,
        }
    elif kind == Kind.PAYMENT_REMINDER:
        template = 'lead/emails/payment_reminder.html'
        context = {
            'title': values['reminder'],
            'amount_due': values['amount_due'],
            'due_rows': [(f"{values['due_on']} (today)", values['amount_due'])],
            'money_rows': [('Course', person['course']), ('Course Fee', values['course_fee']),
                           ('Discount Applied', npr(5000)), ('Amount to Pay', values['total_to_pay']),
                           ('Paid So Far', npr(15000)), ('Due Amount', values['amount_due'])],
            'payment_status': 'Partial',
            'schedule': [
                {'due_on': '15 Dec 2026', 'amount': npr(15000), 'left': npr(0), 'paid': True},
                {'due_on': values['due_on'], 'amount': values['amount_due'], 'left': values['amount_due'],
                 'paid': False},
            ],
            'fee_link': SAMPLE_FEE_LINK,
        }
    elif kind == Kind.TEAMS_ACCOUNT:
        template = 'lead/emails/teams_account.html'
        context = {
            'coding': True,
            'account': values['teams_account'],
            'password': password,
            'rows': [('Full Name', person['name']), *contact, ('Course Enrolled', person['course']),
                     *teams_batch_rows(batch_rows)],
        }
    elif kind == Kind.TEAMS_PENDING:
        template = 'lead/emails/teams_pending.html'
        context = {
            'rows': [('Full Name', person['name']), *contact, ('Course Enrolled', person['course']),
                     *teams_batch_rows(batch_rows)],
            'money_rows': [('Amount to Pay', values['total_to_pay']), ('Paid So Far', npr(20000)),
                           ('Due Amount', values['balance'])],
            'due': True,
            'fee_link': SAMPLE_FEE_LINK,
            'note': 'Your batch starts this Sunday. Please complete the first instalment before then so '
                    'you can join from day one.',
        }
    elif kind == Kind.COURSE_SYLLABUS:
        template = 'lead/emails/course_syllabus.html'
        context = {
            'syllabus': values['syllabus_link'],
            'rows': [('Course', person['course']), ('Course Fee', values['course_fee']),
                     ('Next Batch Starts', values['next_batch'])],
        }
    elif kind == Kind.ENQUIRY_RECEIVED:
        template = 'lead/emails/enquiry_received.html'
        context = {'rows': [('Full Name', person['name']), ('Email Address', values['email']),
                            ('Phone Number', values['phone']), ('Course', person['course'])]}
    elif kind == Kind.CERTIFICATE:
        template = 'course/emails/certificate.html'
        # The website admin's email: only the subject is the workspace's.
        context = {
            'student_name': person['name'],
            'course_name': person['course'],
            'certificate_number': values['certificate_number'],
            'verify_link': values['verify_link'],
            'verify_page': values['verify_link'].rsplit('/', 1)[0],
        }
        from apps.course.certificates import email_subject

        filled = auto_emails.Words(subject=email_subject(person['course']), message='', closing='', signoff='')
    elif kind == Kind.LEAD_ASSIGNED:
        template = 'lead/emails/lead_assigned.html'
        context = {
            'counselor_name': 'Ram Thapa',
            'lead': {'full_name': 'Sita Sharma', 'phone': '986-0534340'},
            'lead_url': '#',
            'assigned_by': 'Admin',
            'rows': [('Name', 'Sita Sharma'), ('Reference', 'LD-2026-000123'), ('Phone', '986-0534340'),
                     ('Email', 'sita@example.com'), ('Course', 'Cybersecurity Job Ready Program'),
                     ('Source', 'Website')],
        }
        filled = auto_emails.Words(
            subject='New lead assigned: Sita Sharma', message='', closing='', signoff='',
        )
    else:
        raise ValueError(kind)
    html, text = render_email(template, {
        **person, **context, **texts, 'subject': filled.subject, 'design': look or design(),
    })
    return filled.subject, html, text


# Serializers --------------------------------------------------------------------------


class SocialSerializer(serializers.Serializer):
    network = serializers.ChoiceField(choices=list(NETWORKS))
    url = serializers.URLField(max_length=500)
    icon = serializers.URLField(max_length=500, required=False, allow_blank=True)


class DesignSerializer(serializers.ModelSerializer):
    socials = SocialSerializer(many=True, required=False)
    help_phones = serializers.ListField(
        child=serializers.CharField(max_length=30, allow_blank=True), required=False, max_length=8,
    )
    brand_color = serializers.RegexField(r'^#[0-9a-fA-F]{6}$', error_messages={'invalid': 'Use a colour like #1da077.'})

    class Meta:
        model = EmailDesign
        fields = FIELDS

    def validate_help_phones(self, value):
        return [p.strip() for p in value if p.strip()]

    def validate_socials(self, value):
        from apps.global_config.email_design import NETWORKS as KNOWN

        out = []
        for social in value:
            icon = (social.get('icon') or '').strip()
            if icon == KNOWN[social['network']][1]:
                icon = ''  # the built-in icon: kept blank so it follows later changes
            out.append({'network': social['network'], 'url': social['url'].strip(), 'icon': icon})
        return out

    def validate(self, data):
        if data.get('signature_on') and not (data.get('signature_name') or '').strip():
            raise serializers.ValidationError({'signature_name': ['Enter the name for the signature.']})
        return data


class WordsSerializer(serializers.Serializer):
    subject = serializers.CharField(max_length=255, required=False, allow_blank=True)
    message = serializers.CharField(max_length=100_000, required=False, allow_blank=True)
    closing = serializers.CharField(max_length=100_000, required=False, allow_blank=True)
    signoff = serializers.CharField(max_length=120, required=False, allow_blank=True)


class AutoEmailSerializer(WordsSerializer):
    enabled = serializers.BooleanField(required=False)
    cc = serializers.ListField(child=serializers.EmailField(), required=False, max_length=20)
    # Payment reminder only: when each step goes out.
    days_before = serializers.IntegerField(min_value=1, max_value=30, required=False)
    late_days = serializers.IntegerField(min_value=1, max_value=90, required=False)
    call_days = serializers.IntegerField(min_value=2, max_value=180, required=False)


def _check_reminder_days(data):
    config = auto_emails.reminder_config()
    late = data.get('late_days', config.late_days)
    call = data.get('call_days', config.call_days)
    if late >= call:
        raise serializers.ValidationError({'call_days': ['The call must come after the overdue email.']})


class DesignDraftSerializer(DesignSerializer):
    """The design form as typed, for a preview: nothing is required."""

    class Meta(DesignSerializer.Meta):
        extra_kwargs = {name: {'required': False} for name in FIELDS}

    def validate(self, data):
        return data


class PreviewSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=[k.kind for k in auto_emails.KINDS])
    words = WordsSerializer(required=False)
    design = serializers.DictField(required=False)


class TestSerializer(serializers.Serializer):
    words = WordsSerializer(required=False)
    design = serializers.DictField(required=False)


# Views ---------------------------------------------------------------------------------


def _kind_or_404(kind):
    spec = auto_emails.BY_KIND.get(kind)
    if spec is None:
        from django.http import Http404

        raise Http404
    return spec


def _check_variables(kind, data):
    unknown = auto_emails.unknown_variables(kind, *(data.get(n, '') for n in auto_emails.NAMES))
    if unknown:
        listed = ', '.join('{{' + key + '}}' for key in unknown)
        raise serializers.ValidationError({'detail': f'Not a variable of this email: {listed}'})


def _draft_design(data):
    if not data:
        return None
    draft = DesignDraftSerializer(data=data, partial=True)
    draft.is_valid(raise_exception=True)
    return design_with(draft.validated_data)


@api_view(['GET'])
@permission_classes([IsAdminUser])
def automatic_list(request):
    return Response(auto_emails.all_payloads())


@api_view(['PUT'])
@permission_classes([IsAdminUser])
def automatic_save(request, kind):
    spec = _kind_or_404(kind)
    body = AutoEmailSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    _check_variables(kind, body.validated_data)
    if kind == Kind.PAYMENT_REMINDER:
        _check_reminder_days(body.validated_data)
    with transaction.atomic():
        row = auto_emails.save(kind, body.validated_data, user=request.user)
    return Response(auto_emails.payload(spec, row))


@api_view(['POST'])
@permission_classes([IsAdminUser])
def automatic_reset(request, kind):
    spec = _kind_or_404(kind)
    row = auto_emails.settings_for(kind)
    if row is not None:
        row.subject = row.message = row.closing = row.signoff = ''
        row.updated_by = request.user
        row.save()
    return Response(auto_emails.payload(spec, row))


@api_view(['POST'])
@permission_classes([IsAdminUser])
def automatic_test(request, kind):
    """Send the email to me, filled with example values."""
    _kind_or_404(kind)
    body = TestSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    words = body.validated_data.get('words')
    if words:
        _check_variables(kind, words)
    to = request.user.email
    if not to:
        return Response({'detail': 'Your account has no email address.'}, status=status.HTTP_400_BAD_REQUEST)
    subject, html, text = sample_email(kind, words=words, look=_draft_design(body.validated_data.get('design')))
    message = EmailMultiAlternatives(
        subject=f'[Test] {subject}', body=text, from_email=_from_address(organisation()), to=[to],
    )
    message.attach_alternative(html, 'text/html')
    try:
        message.send(fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - the reason is shown on the page
        return Response({'ok': False, 'to': to, 'error': error_text(exc)})
    return Response({'ok': True, 'to': to, 'error': ''})


@api_view(['POST'])
@permission_classes([IsAdminUser])
def preview(request):
    body = PreviewSerializer(data=request.data)
    body.is_valid(raise_exception=True)
    data = body.validated_data
    subject, html, _ = sample_email(
        data['kind'], words=data.get('words'), look=_draft_design(data.get('design')),
        password='•' * 8,
    )
    return Response({'subject': subject, 'html': html})


def _person(user):
    return (user.name or user.email) if user else ''


def _design_payload():
    row, shared = saved_design()
    in_use = as_dict(design())
    in_use['socials'] = [
        {**s, 'icon': s['icon'] if s['icon'] != NETWORKS.get(s['network'], ('', ''))[1] else ''}
        for s in in_use['socials']
    ]
    return {
        **in_use,
        'networks': [{'network': key, 'label': label, 'icon': icon} for key, (label, icon) in NETWORKS.items()],
        'saved': row is not None and not shared,
        'shared_from': row.workspace.name if shared else '',
        'updated_at': row.updated_at if row is not None and not shared else None,
        'updated_by_name': _person(row.updated_by) if row is not None and not shared else '',
    }


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def design_settings(request):
    if request.method == 'GET':
        return Response(_design_payload())
    row = EmailDesign.load()
    body = DesignSerializer(row, data=request.data)
    body.is_valid(raise_exception=True)
    body.save(updated_by=request.user)
    return Response(_design_payload())
