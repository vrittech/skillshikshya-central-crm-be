"""Refunds (requirement 22).

A refund case is opened for one enrollment by someone with lead.add_refundcase:
the student is searched and picked (with their course, batch and money), then
the amount asked for, a reason, optional files and the counselor it is given to
(assigned_to). The counselor calls the student, or a parent whose number the
student gave, and logs each call on the case; the calls are lead calls, so they
also show on the lead and use call minutes like any call.

Someone with lead.decide_refundcase then:
- approves it, with the amount refunded (it can differ from the amount asked)
  and a reason: a refund money entry is added to the enrollment, so paid, left
  to pay and batch money follow, and the student shows in the batch's Refund
  section. Optionally the enrollment is cancelled at the same time;
- or rejects it, with a reason: nothing is refunded.

Who sees what:
- lead.view_refundcase: every case of the workspace, and the report.
- Without it: only the cases given to them (assigned_to), to call and log,
  and the ones they opened.
- lead.change_refundcase: edit an open case (amount, reason, parent's number,
  who it is given to, files) and log calls on any open case. The person it is
  given to logs calls and adds files on it too.
- lead.delete_refundcase: delete a case that wasn't approved.
"""
import csv
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncMonth
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django_filters import rest_framework as filters
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import OrderingFilter, SearchFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import OPEN, ReadRights, can
from apps.lead.models import (
    Adjustment, Enrollment, LeadCall, Notification, RefundCase, RefundCaseFile, validate_file_address,
)

VIEW = 'lead.view_refundcase'
ADD = 'lead.add_refundcase'
EDIT = 'lead.change_refundcase'
DELETE = 'lead.delete_refundcase'
DECIDE = 'lead.decide_refundcase'
Status = RefundCase.Status
ZERO = Decimal('0')


def _npr(amount):
    from apps.lead.emails import npr

    return npr(amount)


# ---------------------------------------------------------------- money and checks


def money_of(enrollment):
    """What was paid, refunded, can still be refunded, and is left to pay."""
    paid = Decimal(enrollment.total_paid)
    refunded = Decimal(enrollment.refunds_total)
    return {
        'agreed': enrollment.agreed_amount,
        'paid': paid,
        'refunded': refunded,
        'refundable': max(paid - refunded, ZERO),
        'left': Decimal(enrollment.remaining_amount),
    }


def why_not(enrollment):
    """Why no case can be opened for this enrollment, or None."""
    if enrollment.ledger_repeat or enrollment.repeat_of_id:
        return 'This is a repeat seat: its money is on the first enrollment. Open the case there.'
    if money_of(enrollment)['refundable'] <= 0:
        return 'Nothing was paid on this enrollment that wasn’t refunded, so there is nothing to refund.'
    open_case = RefundCase._base_manager.filter(enrollment=enrollment, status=Status.OPEN).first()
    if open_case is not None:
        return f'This enrollment already has an open refund case ({open_case.reference}).'
    return None


def check_amount(enrollment, amount, field):
    if amount is None or amount <= 0:
        raise ValidationError({field: ['The amount must be more than 0.']})
    refundable = money_of(enrollment)['refundable']
    if amount > refundable:
        raise ValidationError({field: [
            f'Only {_npr(refundable)} can be refunded: what was paid and not refunded yet.',
        ]})


def check_assignee(user, enrollment):
    """The case goes to an active user who can open the enrollment's workspace."""
    from apps.workspace.access import can_open_q

    if user is None:
        return
    ok = get_user_model().objects.filter(
        can_open_q(enrollment.course.workspace_id), pk=user.pk, is_active=True,
    ).exists()
    if not ok:
        raise ValidationError({'assigned_to': ['Pick an active user who works in this workspace.']})


def is_assignee(user, case):
    return user is not None and case.assigned_to_id == user.pk


def can_work(user, case):
    """Log calls and add files: the person it is given to, or lead.change_refundcase."""
    return is_assignee(user, case) or can(user, EDIT)


def _open(case):
    if case.status != Status.OPEN:
        raise ValidationError(f'This case was already {case.get_status_display().lower()}.')


def _note(case, user, what, detail=''):
    case.history = [*case.history, {
        'at': timezone.now().isoformat(),
        'by': user.pk if user else None,
        'by_name': user.name if user else '',
        'what': what,
        'detail': detail,
    }]


def _lock(case):
    return RefundCase._base_manager.select_for_update().get(pk=case.pk)


# ---------------------------------------------------------------- notices


def _notify(case, user, title, message):
    if user is None or not user.is_active:
        return
    Notification._base_manager.create(
        workspace_id=case.enrollment.course.workspace_id,
        recipient=user,
        title=title,
        message=message,
        link=f'/refunds/{case.pk}',
    )


def _name(case):
    enrollment = case.enrollment
    return enrollment.student.full_name if enrollment.student_id else enrollment.lead.display_name


def notify_assigned(case, actor):
    if case.assigned_to_id and case.assigned_to_id != getattr(actor, 'pk', None):
        _notify(
            case, case.assigned_to, 'Refund case given to you',
            f'{case.reference}: {_name(case)} asks for a refund of {_npr(case.requested_amount)}. '
            f'Call them and note what they say. Reason: {case.reason}',
        )


def notify_decided(case, actor):
    decided = 'approved' if case.status == Status.APPROVED else 'rejected'
    message = f'{actor.name} {decided} {case.reference} ({_name(case)}).'
    if case.status == Status.APPROVED:
        message += f' Refund: {_npr(case.approved_amount)}.'
    if case.decision_reason:
        message += f' Reason: {case.decision_reason}'
    for user in {case.assigned_to, case.created_by} - {None, actor}:
        _notify(case, user, f'Refund case {decided}', message)


# ---------------------------------------------------------------- actions


@transaction.atomic
def open_case(*, enrollment, requested_amount, reason, assigned_to, parent, files, actor):
    enrollment = Enrollment.objects.select_for_update().get(pk=enrollment.pk)
    refusal = why_not(enrollment)
    if refusal:
        raise ValidationError({'enrollment': [refusal]})
    check_amount(enrollment, requested_amount, 'requested_amount')
    check_assignee(assigned_to, enrollment)
    student = enrollment.student
    case = RefundCase(
        enrollment=enrollment,
        batch_id=enrollment.current_batch_id or enrollment.batch_id,
        requested_amount=requested_amount,
        reason=reason,
        assigned_to=assigned_to,
        parent_name=parent.get('parent_name', student.guardian_name if student else '') or '',
        parent_phone=parent.get('parent_phone', student.guardian_phone if student else '') or '',
        parent_relation=parent.get('parent_relation', student.guardian_relation if student else '') or '',
        created_by=actor,
    )
    _note(case, actor, 'opened', f'{_npr(requested_amount)} asked'
          + (f', given to {assigned_to.name}' if assigned_to else ''))
    case.save()
    case.reference = f'RF-{case.created_at.year}-{case.pk:05d}'
    case.save(update_fields=['reference'])
    for item in files:
        RefundCaseFile.objects.create(case=case, uploaded_by=actor, **item)
    transaction.on_commit(lambda: notify_assigned(case, actor))
    return case


@transaction.atomic
def edit_case(case, *, data, actor):
    if not can(actor, EDIT):
        raise PermissionDenied('You can’t edit refund cases.')
    case = _lock(case)
    _open(case)
    enrollment = case.enrollment
    changes = []
    if 'requested_amount' in data and data['requested_amount'] != case.requested_amount:
        check_amount(enrollment, data['requested_amount'], 'requested_amount')
        changes.append(f'amount {_npr(case.requested_amount)} → {_npr(data["requested_amount"])}')
        case.requested_amount = data['requested_amount']
    reassigned = False
    if 'assigned_to' in data and data['assigned_to'] != case.assigned_to:
        check_assignee(data['assigned_to'], enrollment)
        before = case.assigned_to.name if case.assigned_to else 'nobody'
        after = data['assigned_to'].name if data['assigned_to'] else 'nobody'
        changes.append(f'given to {before} → {after}')
        case.assigned_to = data['assigned_to']
        reassigned = True
    for field, label in (('reason', 'reason'), ('parent_name', 'parent'), ('parent_phone', 'parent’s number'),
                         ('parent_relation', 'relation')):
        if field in data and (data[field] or '') != getattr(case, field):
            setattr(case, field, data[field] or '')
            changes.append(f'{label} changed')
    if not changes:
        return case
    _note(case, actor, 'edited', '; '.join(changes))
    case.save()
    if reassigned:
        transaction.on_commit(lambda: notify_assigned(case, actor))
    return case


@transaction.atomic
def approve(case, *, amount, reason, cancel_enrollment, actor):
    from apps.lead import services

    if not can(actor, DECIDE):
        raise PermissionDenied('You can’t approve or reject refund cases.')
    case = _lock(case)
    _open(case)
    enrollment = Enrollment.objects.select_for_update().get(pk=case.enrollment_id)
    check_amount(enrollment, amount, 'approved_amount')
    try:
        adjustment = services.add_adjustment(
            enrollment, kind=Adjustment.Kind.REFUND, amount=amount,
            reason=f'Refund case {case.reference}: {reason}', user=actor,
        )
    except services.ActionRefused as refused:
        raise ValidationError({'approved_amount': [str(refused.detail)]})
    if cancel_enrollment and enrollment.status != Enrollment.Status.CANCELLED:
        services.cancel_enrollment(
            Enrollment.objects.get(pk=enrollment.pk), reason=f'Refunded ({case.reference}): {reason}', user=actor,
        )
    case.status = Status.APPROVED
    case.approved_amount = amount
    case.decision_reason = reason
    case.decided_by = actor
    case.decided_at = timezone.now()
    case.adjustment = adjustment
    _note(case, actor, 'approved', f'{_npr(amount)} refunded' + ('; enrollment cancelled' if cancel_enrollment else ''))
    case.save()
    transaction.on_commit(lambda: notify_decided(case, actor))
    return case


@transaction.atomic
def reject(case, *, reason, actor):
    if not can(actor, DECIDE):
        raise PermissionDenied('You can’t approve or reject refund cases.')
    case = _lock(case)
    _open(case)
    case.status = Status.REJECTED
    case.decision_reason = reason
    case.decided_by = actor
    case.decided_at = timezone.now()
    _note(case, actor, 'rejected', reason)
    case.save()
    transaction.on_commit(lambda: notify_decided(case, actor))
    return case


def log_call(case, *, data, actor):
    """A lead call about the case: on the case and on the lead, charged like any call."""
    from apps.callminutes.services import charge_for_call

    if not can_work(actor, case):
        raise PermissionDenied('Only the person the case is given to, or someone who can edit cases, logs calls.')
    _open(case)
    lead = case.enrollment.lead
    contact = data.get('contact') or 'student'
    number = (data.get('phone_number') or '').strip()
    if not number:
        number = case.parent_phone if contact == 'parent' else (lead.phone or '')
    if contact == 'parent' and not number:
        raise ValidationError({'phone_number': ['Add the parent’s number to the case, or type the number called.']})

    def create():
        return LeadCall.objects.create(
            lead=lead, refund_case=case, contact=contact, phone_number=number,
            call_timestamp=data.get('call_timestamp') or timezone.now(),
            direction=data.get('direction') or LeadCall.Direction.OUTBOUND,
            caller=actor.name, duration_seconds=data.get('duration_seconds') or 0,
            outcome=data.get('outcome') or None, notes=data.get('notes') or None,
            recording_url=data.get('recording_url') or None, created_by=actor,
        )

    with transaction.atomic():
        if data.get('direction') == LeadCall.Direction.WHATSAPP:
            call = create()
        else:
            call = charge_for_call(user=actor, duration_seconds=data.get('duration_seconds') or 0, create_call=create)
        if lead.last_contact_at is None or call.call_timestamp > lead.last_contact_at:
            lead.last_contact_at = call.call_timestamp
            lead.save(update_fields=['last_contact_at'])
    return call


# ---------------------------------------------------------------- batch sheet


def approved_enrollment_ids(enrollment_ids):
    return set(RefundCase._base_manager.filter(
        enrollment_id__in=enrollment_ids, status=Status.APPROVED,
    ).values_list('enrollment_id', flat=True))


def batch_rows(batch):
    """The batch sheet's Refund section: approved cases of the batch, and the open ones."""
    cases = RefundCase._base_manager.filter(batch=batch).exclude(status=Status.REJECTED).select_related(
        'enrollment__lead', 'enrollment__student', 'assigned_to', 'decided_by',
    ).order_by('-created_at', '-id')

    def row(case):
        e = case.enrollment
        return {
            'case': case.pk,
            'reference': case.reference,
            'enrollment': e.pk,
            'lead': e.lead_id,
            'name': e.student.full_name if e.student_id else e.lead.display_name,
            'phone': e.lead.phone,
            'student_id': e.student.student_id if e.student_id else None,
            'enrollment_status': e.status,
            'still_seated': e.current_batch_id == batch.pk,
            'requested_amount': str(case.requested_amount),
            'approved_amount': str(case.approved_amount) if case.approved_amount is not None else None,
            'reason': case.reason,
            'decision_reason': case.decision_reason,
            'assigned_to_name': case.assigned_to.name if case.assigned_to_id else None,
            'decided_by_name': case.decided_by.name if case.decided_by_id else None,
            'decided_at': case.decided_at,
            'opened_at': case.created_at,
        }

    rows = [row(case) for case in cases]
    return {
        'refunded': [r for r, c in zip(rows, cases) if c.status == Status.APPROVED],
        'refund_open': [r for r, c in zip(rows, cases) if c.status == Status.OPEN],
    }


# ---------------------------------------------------------------- serializers


class FileSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.CharField(source='uploaded_by.name', read_only=True, default=None)
    file = serializers.CharField(max_length=500, validators=[validate_file_address])
    name = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')

    class Meta:
        model = RefundCaseFile
        fields = ['id', 'name', 'file', 'uploaded_by', 'uploaded_by_name', 'uploaded_at']
        read_only_fields = ['id', 'uploaded_by', 'uploaded_at']


class CallSerializer(serializers.ModelSerializer):
    """A call on the case. duration_input takes "5:30" or "2m 10s", like lead calls."""
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)
    contact = serializers.ChoiceField(choices=['student', 'parent', 'other'], required=False, default='student')
    phone_number = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    call_timestamp = serializers.DateTimeField(required=False)
    duration_input = serializers.CharField(write_only=True, required=False, allow_blank=True)
    duration_seconds = serializers.IntegerField(required=False, min_value=0, default=0)
    duration_formatted = serializers.SerializerMethodField()

    class Meta:
        model = LeadCall
        fields = [
            'id', 'lead', 'refund_case', 'contact', 'phone_number', 'call_timestamp', 'direction',
            'duration_seconds', 'duration_input', 'duration_formatted', 'outcome', 'notes', 'recording_url',
            'caller', 'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'lead', 'refund_case', 'caller', 'created_by', 'created_at']

    def get_duration_formatted(self, call):
        from apps.callminutes.utils import format_duration

        return format_duration(call.duration_seconds)

    def validate(self, attrs):
        from django.core.exceptions import ValidationError as DjangoValidationError

        from apps.callminutes.utils import parse_duration_to_seconds

        typed = attrs.pop('duration_input', '')
        if typed:
            try:
                attrs['duration_seconds'] = parse_duration_to_seconds(typed)
            except DjangoValidationError as exc:
                raise ValidationError({'duration_input': exc.messages[0] if exc.messages else str(exc)})
        return attrs


class CaseSerializer(serializers.ModelSerializer):
    """A case, for the list and the detail. Writes go through CreateSerializer / EditSerializer."""
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    student = serializers.IntegerField(source='enrollment.student_id', read_only=True)
    student_code = serializers.CharField(source='enrollment.student.student_id', read_only=True, default=None)
    name = serializers.SerializerMethodField()
    phone = serializers.CharField(source='enrollment.lead.phone', read_only=True)
    email = serializers.SerializerMethodField()
    course = serializers.IntegerField(source='enrollment.course_id', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    batch_name = serializers.CharField(source='batch.name', read_only=True, default=None)
    current_batch = serializers.IntegerField(source='enrollment.current_batch_id', read_only=True)
    current_batch_name = serializers.CharField(source='enrollment.current_batch.name', read_only=True, default=None)
    enrollment_status = serializers.CharField(source='enrollment.status', read_only=True)
    enrollment_date = serializers.DateField(source='enrollment.enrollment_date', read_only=True)
    counselor_name = serializers.CharField(source='enrollment.lead.assigned_counselor.name', read_only=True, default=None)
    money = serializers.SerializerMethodField()
    assigned_to_name = serializers.CharField(source='assigned_to.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)
    files = FileSerializer(many=True, read_only=True)
    calls_count = serializers.SerializerMethodField()
    last_call_at = serializers.SerializerMethodField()
    can_edit = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()
    can_work = serializers.SerializerMethodField()
    can_delete = serializers.SerializerMethodField()

    class Meta:
        model = RefundCase
        fields = [
            'id', 'reference', 'status', 'status_display',
            'enrollment', 'lead', 'student', 'student_code', 'name', 'phone', 'email',
            'course', 'course_name', 'batch', 'batch_name', 'current_batch', 'current_batch_name',
            'enrollment_status', 'enrollment_date', 'counselor_name', 'money',
            'requested_amount', 'reason', 'parent_name', 'parent_phone', 'parent_relation',
            'assigned_to', 'assigned_to_name',
            'approved_amount', 'decision_reason', 'decided_by', 'decided_by_name', 'decided_at',
            'adjustment', 'files', 'calls_count', 'last_call_at', 'history',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
            'can_edit', 'can_decide', 'can_work', 'can_delete',
        ]
        read_only_fields = fields

    def _user(self):
        request = self.context.get('request')
        return request.user if request else None

    def get_name(self, case):
        return _name(case)

    def get_email(self, case):
        e = case.enrollment
        return (e.student.email if e.student_id else None) or e.lead.email

    def get_money(self, case):
        return {key: str(value) for key, value in money_of(case.enrollment).items()}

    def get_calls_count(self, case):
        return case.n_calls if hasattr(case, 'n_calls') else case.calls.count()

    def get_last_call_at(self, case):
        if hasattr(case, 'last_call'):
            return case.last_call
        return case.calls.aggregate(last=Max('call_timestamp'))['last']

    def get_can_edit(self, case):
        return case.status == Status.OPEN and can(self._user(), EDIT)

    def get_can_decide(self, case):
        return case.status == Status.OPEN and can(self._user(), DECIDE)

    def get_can_work(self, case):
        return case.status == Status.OPEN and can_work(self._user(), case)

    def get_can_delete(self, case):
        return case.status != Status.APPROVED and can(self._user(), DELETE)


def _assignable():
    return get_user_model().objects.filter(is_active=True)


class CreateSerializer(serializers.Serializer):
    enrollment = serializers.PrimaryKeyRelatedField(queryset=Enrollment.objects.all())
    requested_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    reason = serializers.CharField(allow_blank=True)
    assigned_to = serializers.PrimaryKeyRelatedField(queryset=_assignable(), required=False, allow_null=True)
    parent_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    parent_phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    parent_relation = serializers.CharField(max_length=100, required=False, allow_blank=True)
    files = FileSerializer(many=True, required=False)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the student wants a refund.')
        return value.strip()


class EditSerializer(serializers.Serializer):
    requested_amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    reason = serializers.CharField(required=False, allow_blank=True)
    assigned_to = serializers.PrimaryKeyRelatedField(queryset=_assignable(), required=False, allow_null=True)
    parent_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    parent_phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    parent_relation = serializers.CharField(max_length=100, required=False, allow_blank=True)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the student wants a refund.')
        return value.strip()


class ApproveSerializer(serializers.Serializer):
    approved_amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    reason = serializers.CharField(allow_blank=True)
    cancel_enrollment = serializers.BooleanField(required=False, default=False)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the refund is approved.')
        return value.strip()


class RejectSerializer(serializers.Serializer):
    reason = serializers.CharField(allow_blank=True)

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the refund is rejected.')
        return value.strip()


# ---------------------------------------------------------------- filters


class CaseFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    assigned_to = filters.NumberFilter(field_name='assigned_to_id')
    batch = filters.NumberFilter(field_name='batch_id')
    course = filters.NumberFilter(field_name='enrollment__course_id')
    enrollment = filters.NumberFilter(field_name='enrollment_id')
    lead = filters.NumberFilter(field_name='enrollment__lead_id')
    mine = filters.BooleanFilter(method='filter_mine')
    opened_from = filters.DateFilter(field_name='created_at', lookup_expr='date__gte')
    opened_to = filters.DateFilter(field_name='created_at', lookup_expr='date__lte')

    class Meta:
        model = RefundCase
        fields = ['status', 'assigned_to', 'batch', 'course', 'enrollment', 'lead']

    def filter_mine(self, queryset, name, value):
        return queryset.filter(assigned_to=self.request.user) if value else queryset


# ---------------------------------------------------------------- report


def _months_back(n, today):
    year, month = today.year, today.month
    for _ in range(n - 1):
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return date(year, month, 1)


def _counts():
    return {
        'cases': Count('id'),
        'open': Count('id', filter=Q(status=Status.OPEN)),
        'approved': Count('id', filter=Q(status=Status.APPROVED)),
        'rejected': Count('id', filter=Q(status=Status.REJECTED)),
        'requested_total': Coalesce(Sum('requested_amount'), ZERO),
        'approved_total': Coalesce(Sum('approved_amount', filter=Q(status=Status.APPROVED)), ZERO),
    }


def _money_str(row):
    return {
        key: (str(value) if isinstance(value, Decimal) else value)
        for key, value in row.items()
    }


def report(cases, calls, *, start, end):
    """Cases opened between start and end (dates), by month, counselor, batch and course."""
    cases = cases.filter(created_at__date__gte=start, created_at__date__lte=end).order_by()
    counts = _counts()
    totals = cases.aggregate(**counts)

    by_month = {
        row['month'].strftime('%Y-%m'): _money_str({k: v for k, v in row.items() if k != 'month'})
        for row in cases.annotate(month=TruncMonth('created_at')).values('month').annotate(**counts)
    }
    months = []
    cursor = date(start.year, start.month, 1)
    while cursor <= end:
        key = cursor.strftime('%Y-%m')
        empty = {'cases': 0, 'open': 0, 'approved': 0, 'rejected': 0, 'requested_total': '0', 'approved_total': '0'}
        months.append({'month': key, **by_month.get(key, empty)})
        cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)

    call_counts = dict(
        calls.filter(refund_case__in=cases).order_by().values('created_by').annotate(n=Count('id')).values_list(
            'created_by', 'n',
        )
    )
    by_counselor = [
        _money_str({
            'user': row['assigned_to'],
            'name': row['assigned_to__name'] or 'Not given to anyone',
            **{k: row[k] for k in counts},
            'calls': call_counts.get(row['assigned_to'], 0),
        })
        for row in cases.values('assigned_to', 'assigned_to__name').annotate(**counts).order_by('-cases', 'assigned_to__name')
    ]
    by_batch = [
        _money_str({
            'batch': row['batch'],
            'name': row['batch__name'] or 'No batch',
            'course_name': row['enrollment__course__name'],
            **{k: row[k] for k in counts},
        })
        for row in cases.values('batch', 'batch__name', 'enrollment__course__name').annotate(**counts).order_by(
            '-cases', 'batch__name',
        )
    ]
    by_course = [
        _money_str({'course': row['enrollment__course'], 'name': row['enrollment__course__name'],
                    **{k: row[k] for k in counts}})
        for row in cases.values('enrollment__course', 'enrollment__course__name').annotate(**counts).order_by('-cases')
    ]
    return {
        'from': start, 'to': end,
        'totals': _money_str(totals),
        'by_month': months,
        'by_counselor': by_counselor,
        'by_batch': by_batch,
        'by_course': by_course,
    }


# ---------------------------------------------------------------- API


class RefundCaseViewSet(ReadRights, viewsets.GenericViewSet):
    """Refund cases.

    GET    refund-cases/                    list (filters: status, assigned_to, batch, course, enrollment,
                                            lead, mine, opened_from, opened_to; search; ordering)
    POST   refund-cases/                    open a case (lead.add_refundcase)
    GET    refund-cases/{id}/               one case
    PATCH  refund-cases/{id}/               edit an open case (lead.change_refundcase)
    DELETE refund-cases/{id}/               delete a case that wasn't approved (lead.delete_refundcase)
    POST   refund-cases/{id}/approve/       {approved_amount, reason, cancel_enrollment} (lead.decide_refundcase)
    POST   refund-cases/{id}/reject/        {reason} (lead.decide_refundcase)
    GET    refund-cases/{id}/calls/         its calls, newest first
    POST   refund-cases/{id}/calls/         log a call (the person it is given to, or lead.change_refundcase)
    POST   refund-cases/{id}/files/         add a file {file, name}
    DELETE refund-cases/{id}/files/{file}/  remove a file
    GET    refund-cases/students/?search=   pick the student: enrollments with course, batch and money
    GET    refund-cases/report/             counts by month, counselor, batch and course (lead.view_refundcase)
    GET    refund-cases/export/             the list's cases as CSV (lead.view_refundcase)
    """
    # Any signed-in user reads the list, a case and its calls: without "See all"
    # they get only the cases given to them or that they opened (get_queryset).
    read_perm = OPEN
    read_perms = {'students': ADD, 'report': VIEW, 'export': VIEW}
    serializer_class = CaseSerializer
    pagination_class = CustomPagination
    permission_classes = [IsAuthenticated]
    filter_backends = [filters.DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = CaseFilter
    search_fields = [
        'reference', 'enrollment__lead__full_name', 'enrollment__lead__phone',
        'enrollment__student__full_name', 'enrollment__student__student_id', 'parent_phone',
    ]
    ordering_fields = ['created_at', 'decided_at', 'requested_amount', 'approved_amount']
    ordering = ['-created_at', '-id']

    def _cases(self):
        return RefundCase.objects.select_related(
            'enrollment__lead__assigned_counselor', 'enrollment__student', 'enrollment__course',
            'enrollment__current_batch', 'batch', 'assigned_to', 'decided_by', 'created_by',
        ).prefetch_related(
            'files__uploaded_by', 'enrollment__payments', 'enrollment__adjustments',
        ).annotate(n_calls=Count('calls', distinct=True), last_call=Max('calls__call_timestamp'))

    def get_queryset(self):
        cases = self._cases()
        if not can(self.request.user, VIEW):
            # Without the right to see every case: the ones given to them, or that they opened.
            user = self.request.user
            cases = cases.filter(Q(assigned_to=user) | Q(created_by=user))
        return cases

    def _reply(self, case):
        return Response(self.get_serializer(self._cases().get(pk=case.pk)).data)

    def _need(self, right, message):
        if not can(self.request.user, right):
            raise PermissionDenied(message)

    def list(self, request):
        page = self.paginate_queryset(self.filter_queryset(self.get_queryset()))
        return self.get_paginated_response(self.get_serializer(page, many=True).data)

    def retrieve(self, request, pk=None):
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request):
        self._need(ADD, 'You can’t open refund cases.')
        body = CreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        parent = {key: data[key] for key in ('parent_name', 'parent_phone', 'parent_relation') if key in data}
        case = open_case(
            enrollment=data['enrollment'], requested_amount=data['requested_amount'], reason=data['reason'],
            assigned_to=data.get('assigned_to'), parent=parent, files=data.get('files', []), actor=request.user,
        )
        reply = self._reply(case)
        reply.status_code = status.HTTP_201_CREATED
        return reply

    def partial_update(self, request, pk=None):
        body = EditSerializer(data=request.data, partial=True)
        body.is_valid(raise_exception=True)
        return self._reply(edit_case(self.get_object(), data=body.validated_data, actor=request.user))

    def destroy(self, request, pk=None):
        self._need(DELETE, 'You can’t delete refund cases.')
        case = self.get_object()
        if case.status == Status.APPROVED:
            raise ValidationError('An approved case added a refund, so it can’t be deleted.')
        case.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        body = ApproveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        case = approve(
            self.get_object(), amount=body.validated_data['approved_amount'], reason=body.validated_data['reason'],
            cancel_enrollment=body.validated_data['cancel_enrollment'], actor=request.user,
        )
        return self._reply(case)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        body = RejectSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return self._reply(reject(self.get_object(), reason=body.validated_data['reason'], actor=request.user))

    @action(detail=True, methods=['get', 'post'])
    def calls(self, request, pk=None):
        case = self.get_object()
        if request.method == 'GET':
            calls = case.calls.select_related('created_by').order_by('-call_timestamp', '-id')
            return Response(CallSerializer(calls, many=True).data)
        body = CallSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        call = log_call(case, data=body.validated_data, actor=request.user)
        return Response(CallSerializer(call).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def files(self, request, pk=None):
        case = self.get_object()
        if not can_work(request.user, case):
            raise PermissionDenied('Only the person the case is given to, or someone who can edit cases, adds files.')
        _open(case)
        body = FileSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        item = RefundCaseFile.objects.create(case=case, uploaded_by=request.user, **body.validated_data)
        return Response(FileSerializer(item).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['delete'], url_path=r'files/(?P<file_id>\d+)')
    def remove_file(self, request, pk=None, file_id=None):
        case = self.get_object()
        if not can_work(request.user, case):
            raise PermissionDenied('Only the person the case is given to, or someone who can edit cases, removes files.')
        _open(case)
        get_object_or_404(RefundCaseFile._base_manager, case=case, pk=file_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'])
    def students(self, request):
        """Enrollments to open a case for: search by name, phone, email, student ID or lead number."""
        self._need(ADD, 'You can’t open refund cases.')
        text = (request.query_params.get('search') or '').strip()
        if len(text) < 2:
            return Response({'results': []})
        match = (
            Q(lead__full_name__icontains=text) | Q(lead__phone__icontains=text) | Q(lead__email__icontains=text)
            | Q(lead__reference_number__icontains=text) | Q(student__full_name__icontains=text)
            | Q(student__student_id__icontains=text) | Q(student__phone__icontains=text)
        )
        enrollments = Enrollment.objects.filter(match, lead__is_deleted=False).exclude(
            status=Enrollment.Status.PENDING,
        ).select_related(
            'lead__assigned_counselor', 'student', 'course', 'batch', 'current_batch',
        ).prefetch_related('payments', 'adjustments').order_by('-enrollment_date', '-id')[:20]
        open_cases = {
            c.enrollment_id: c for c in RefundCase._base_manager.filter(
                enrollment__in=[e.pk for e in enrollments], status=Status.OPEN,
            )
        }
        rows = []
        for e in enrollments:
            student = e.student
            refusal = why_not(e)
            case = open_cases.get(e.pk)
            rows.append({
                'enrollment': e.pk,
                'lead': e.lead_id,
                'student': e.student_id,
                'student_code': student.student_id if student else None,
                'name': student.full_name if student else e.lead.display_name,
                'phone': e.lead.phone,
                'email': (student.email if student else None) or e.lead.email,
                'guardian_name': student.guardian_name if student else None,
                'guardian_phone': (student.guardian_phone if student else None) or e.lead.secondary_phone,
                'guardian_relation': student.guardian_relation if student else None,
                'course': e.course_id,
                'course_name': e.course.name,
                'batch': e.current_batch_id or e.batch_id,
                'batch_name': (e.current_batch or e.batch).name if (e.current_batch_id or e.batch_id) else None,
                'enrollment_status': e.status,
                'enrollment_date': e.enrollment_date,
                'join_type': e.join_type,
                'counselor': e.lead.assigned_counselor_id,
                'counselor_name': e.lead.assigned_counselor.name if e.lead.assigned_counselor_id else None,
                'money': {key: str(value) for key, value in money_of(e).items()},
                'open_case': {'id': case.pk, 'reference': case.reference} if case else None,
                'can_open': refusal is None,
                'why_not': refusal,
            })
        return Response({'results': rows})

    def _range(self):
        from django.utils.dateparse import parse_date

        today = timezone.localdate()
        start = parse_date(self.request.query_params.get('from') or '') or _months_back(12, today)
        end = parse_date(self.request.query_params.get('to') or '') or today
        if start > end:
            raise ValidationError({'from': ['The start is after the end.']})
        return start, end

    @action(detail=False, methods=['get'])
    def report(self, request):
        self._need(VIEW, 'You can’t see the refund report.')
        start, end = self._range()
        cases = self.filter_queryset(RefundCase.objects.all())
        return Response(report(cases, LeadCall.objects.all(), start=start, end=end))

    @action(detail=False, methods=['get'])
    def export(self, request):
        self._need(VIEW, 'You can’t export refund cases.')
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="refund-cases.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Reference', 'Opened', 'Student', 'Student ID', 'Phone', 'Course', 'Batch', 'Asked', 'Reason',
            'Given to', 'Calls', 'Status', 'Refunded', 'Decision reason', 'Decided by', 'Decided on',
        ])
        for case in self.filter_queryset(self.get_queryset()):
            writer.writerow([
                case.reference, timezone.localtime(case.created_at).strftime('%Y-%m-%d'), _name(case),
                case.enrollment.student.student_id if case.enrollment.student_id else '',
                case.enrollment.lead.phone, case.enrollment.course.name, case.batch.name if case.batch_id else '',
                case.requested_amount, case.reason, case.assigned_to.name if case.assigned_to_id else '',
                case.n_calls, case.get_status_display(), case.approved_amount if case.approved_amount is not None else '',
                case.decision_reason, case.decided_by.name if case.decided_by_id else '',
                timezone.localtime(case.decided_at).strftime('%Y-%m-%d') if case.decided_at else '',
            ])
        return response
