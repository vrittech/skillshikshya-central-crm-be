"""The public lead intake: the website and forms post new enquiries here.

It needs the LEAD_INTAKE_TOKEN value in an X-Intake-Token header (without a
token set, it only works while DEBUG is on), and is limited per IP. A course
name that matches no course is kept on the enquiry as text; the intake never
makes new courses. A source name the CRM doesn't have yet is added. visited_office (yes/no) says the
form was filled at the office; a yes also marks a lead found by phone.
workspace (a slug, in the body or the query string) picks the workspace the
lead lands in; without it, the default workspace (B2C).

The Google Forms script uses its own token (FORM_INTAKE_TOKEN) and sends two
more fields. submitted_at (ISO date and time) dates a new lead from when the
form was sent, so old answers sent later keep their date. answers (text) goes
on each enquiry the intake adds, so it is kept for a known number too.
"""
import hmac

from django.conf import settings
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.global_config.throttles import LeadIntakeThrottle

from apps.lead.enquiries import add_enquiry, open_enquiry_for
from apps.lead.followup_time import NEPAL
from apps.lead.ledger import back_to_new
from apps.lead.models import LeadCourseInterest, LeadSource, Lead
from apps.lead.phones import phone_matches
from apps.course.matching import match_or_create_course
from apps.workspace.context import default_workspace_id, use_workspace
from apps.workspace.models import Workspace


def _course_names(data):
    """The course names sent: a list, or one text with names split by commas.
    A text that is exactly one course's name stays whole, even with commas in it
    ("Public Speaking Masterclass: Speak, Connect & Influence")."""
    from apps.course.models import Course

    courses_raw = data.get('course_interests') or data.get('course') or data.get('courses', '')
    if isinstance(courses_raw, str):
        whole = courses_raw.strip()
        if ',' in whole and Course.objects.filter(name__iexact=whole).exists():
            return [whole]
        return [c.strip() for c in courses_raw.split(',') if c.strip()]
    if isinstance(courses_raw, list):
        return [str(c).strip() for c in courses_raw if str(c).strip()]
    return []


def token_ok(request):
    """The website's token or the forms' one. With neither set, only while DEBUG is on."""
    expected = [t for t in (settings.LEAD_INTAKE_TOKEN, settings.FORM_INTAKE_TOKEN) if t]
    if not expected:
        return settings.DEBUG
    given = request.headers.get('X-Intake-Token', '').encode()
    # Check every one, so the time taken doesn't say which matched.
    return any([hmac.compare_digest(given, t.encode()) for t in expected])


def _submitted_at(value):
    """The form's send time, or None. A time in the future counts as now."""
    if not value:
        return None
    when = parse_datetime(str(value).strip())
    if when is None:
        raise ValueError
    if timezone.is_naive(when):
        when = timezone.make_aware(when, NEPAL)
    return min(when, timezone.now())


def _source(name):
    name = (name or '').strip()[:LeadSource._meta.get_field('name').max_length]
    if not name:
        return None
    return LeadSource.objects.filter(name__iexact=name).first() or LeadSource.objects.create(name=name)


def _course(name):
    return match_or_create_course(name, create_unknown=False)


def _is_yes(value):
    """A form's "false", "0", "no", "off" or "" is False."""
    if isinstance(value, str):
        return value.strip().lower() not in ('false', '0', 'no', 'off', '')
    return bool(value)


def _too_long(*, full_name, phone, email, heard_from, course_names):
    """Field errors for values longer than the CRM keeps (a 400, not a database error)."""
    def limit(model, field):
        return model._meta.get_field(field).max_length

    checks = [
        ('name', 'Name', [full_name], limit(Lead, 'full_name')),
        ('phone_number', 'Phone number', [phone], limit(Lead, 'phone')),
        ('email', 'Email', [email], limit(Lead, 'email')),
        ('heard_from', 'Heard from', [heard_from], limit(Lead, 'heard_from')),
        ('course_interests', 'A course name', course_names, limit(LeadCourseInterest, 'course_name')),
    ]
    return {
        key: [f'{label} is longer than {most} characters.']
        for key, label, texts, most in checks
        if any(len(str(text or '')) > most for text in texts)
    }


@api_view(['POST'])
@permission_classes([AllowAny])
@throttle_classes([LeadIntakeThrottle])
def lead_intake(request):
    if not token_ok(request):
        return Response({'detail': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)
    data = request.data

    slug = str(data.get('workspace') or request.query_params.get('workspace') or '').strip()
    workspace_id = default_workspace_id()
    if slug:
        workspace_id = Workspace.objects.filter(slug=slug).values_list('id', flat=True).first()
        if workspace_id is None:
            return Response({'workspace': ['Unknown workspace.']}, status=status.HTTP_400_BAD_REQUEST)
    with use_workspace(workspace_id):
        return _take_lead(data)


def _take_lead(data):

    full_name = data.get('name') or data.get('full_name')
    if not full_name:
        return Response({'detail': 'name is required.'}, status=status.HTTP_400_BAD_REQUEST)

    phone = data.get('phone_number') or data.get('phone')
    if not phone:
        return Response({'detail': 'phone_number is required.'}, status=status.HTTP_400_BAD_REQUEST)

    email = data.get('email', '')
    address = data.get('address', '')
    heard_from = data.get('heard_from', '')

    errors = _too_long(
        full_name=full_name, phone=phone, email=email, heard_from=heard_from,
        course_names=_course_names(data),
    )
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        submitted_at = _submitted_at(data.get('submitted_at'))
    except ValueError:
        return Response(
            {'submitted_at': ['Use an ISO date and time, e.g. 2026-12-01T10:30:00Z.']},
            status=status.HTTP_400_BAD_REQUEST,
        )
    answers = str(data.get('answers') or '').strip()

    source = _source(data.get('source_name') or data.get('source', ''))

    custom_data = {}
    if data.get('education_level'):
        custom_data['education_level'] = data['education_level']
    if data.get('learning_format'):
        custom_data['preferred_learning_mode'] = data['learning_format']
    if data.get('has_laptop') is not None:
        custom_data['has_laptop'] = _is_yes(data['has_laptop'])
    if data.get('referred_by'):
        custom_data['referral'] = {
            'referred_by_name': data['referred_by'],
            'notes': 'Auto-created from external intake',
        }

    visited_office = data.get('visited_office') is not None and _is_yes(data['visited_office'])

    existing = phone_matches(phone).first()
    if existing is not None:
        # The same person asking again: add the new courses to their lead.
        # Someone from the old sheet (Ledger) asking again is new again.
        back_to_new(existing)
        if visited_office and not existing.visited_office:
            existing.visited_office = True
            existing.save(update_fields=['visited_office', 'updated_at'])
        for name in _course_names(data):
            course, _ = _course(name)
            if open_enquiry_for(existing, course, name):
                continue
            add_enquiry(
                existing, course=course, course_name=name, source=source, interest_level='high',
                description=answers,
            )
        return Response(
            {'reference_number': existing.reference_number, 'id': existing.id, 'existing': True},
            status=status.HTTP_200_OK,
        )

    lead = Lead.objects.create(
        full_name=full_name,
        phone=phone,
        email=email,
        address=address,
        source=source,
        heard_from=heard_from,
        visited_office=visited_office,
        custom_data=custom_data,
        notes=data.get('notes', ''),
    )

    for i, name in enumerate(_course_names(data)):
        course, _ = _course(name)
        if open_enquiry_for(lead, course, name):
            continue
        add_enquiry(
            lead, course=course, course_name=name, is_primary=(i == 0), interest_level='high',
            description=answers,
        )
        if i == 0 and course and lead.primary_course_id is None:
            lead.primary_course = course
            lead.save(update_fields=['primary_course', 'lead_score'])

    if submitted_at is not None:
        # Dated from the form, with its enquiries.
        Lead._base_manager.filter(pk=lead.pk).update(created_at=submitted_at)
        LeadCourseInterest._base_manager.filter(lead=lead).update(created_at=submitted_at)

    return Response(
        {'reference_number': lead.reference_number, 'id': lead.id},
        status=status.HTTP_201_CREATED,
    )
