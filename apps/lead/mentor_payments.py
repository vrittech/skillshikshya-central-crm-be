"""Mentor payments for course batches, in every workspace (requirement 11).

B2B trainings keep their own mentor costs (MentorCost, apps.lead.b2b_views).
Here a course batch's mentors are paid the way the "Mentor Payment Update"
sheet does it:

- An external mentor has a rate per session and is paid in parts: the 1st
  payment after 20 days, the 2nd after 40, the 3rd after 60 (sessions x rate).
  Each part is To pay until marked Paid.
- An internal mentor (Mentor.in_house: a team member) is not paid per session.
  Their sessions are counted at their own rate or, without one, the average
  rate per session of the workspace's external mentors. Status: Counted.

Every payment, whatever its status, is a cost of its batch: batch profit
(apps.course.money) takes it off what the batch collected.

/api/mentor-payments/            list, add, edit (PATCH), delete
/api/mentor-payments/mark-paid/  mark several paid at once
/api/mentor-payments/summary/    totals and one row per mentor, for the same filters
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import django_filters
from django.db import IntegrityError, transaction
from django.db.models import Avg, Count, DecimalField, F, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.response import Response

from apps.course.models import CourseBatch
from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import IsStaffOrHasPermission, ReadRights, needs
from apps.global_config.search import SearchFilter
from apps.lead.b2b_views import MonthFilter
from apps.lead.models import Mentor, MentorPayment

ZERO = Decimal('0')
CENT = Decimal('0.01')
MONEY = DecimalField(max_digits=14, decimal_places=2)
# The 1st payment is due this many days after the batch starts, the 2nd twice that...
DAYS_PER_PART = 20
MAX_PART = 12
MAX_MARK = 200

Status = MentorPayment.Status


def money(value):
    return (value or ZERO).quantize(CENT, rounding=ROUND_HALF_UP)


def text(value):
    return f'{money(value):.2f}'


def ordinal(n):
    if n is None:
        return None
    suffix = 'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix} payment'


def average_rate(workspace_id=None):
    """The average rate per session of the active external mentors (of the
    workspace, or the current one), or None when none has a rate."""
    mentors = Mentor._base_manager if workspace_id else Mentor.objects
    rows = mentors.filter(in_house=False, is_active=True, rate_per_session__isnull=False)
    if workspace_id:
        rows = rows.filter(workspace_id=workspace_id)
    found = rows.aggregate(avg=Avg('rate_per_session'))['avg']
    return money(found) if found is not None else None


def due_date(batch, part):
    """When a part falls due: the batch's start + 20 days per part."""
    if not part or batch.start_date is None:
        return None
    return batch.start_date + timedelta(days=DAYS_PER_PART * part)


def batch_totals(batch_ids):
    """{batch id: {'paid', 'to_pay', 'counted', 'total'}} as Decimals, for every id."""
    batch_ids = list(batch_ids)
    totals = {pk: {'paid': ZERO, 'to_pay': ZERO, 'counted': ZERO, 'total': ZERO} for pk in batch_ids}
    if not batch_ids:
        return totals
    rows = (
        MentorPayment._base_manager.filter(course_batch_id__in=batch_ids)
        .values('course_batch_id', 'status').annotate(sum=Sum('amount')).order_by()
    )
    for row in rows:
        t = totals[row['course_batch_id']]
        t[row['status']] += row['sum']
        t['total'] += row['sum']
    return totals


def totals_json(totals):
    return {name: text(value) for name, value in totals.items()}


def _on_date():
    """The day a payment counts on, for month and date filters: paid on, else due on, else added."""
    return Coalesce('paid_on', 'due_on', TruncDate('created_at'))


# ---------------------------------------------------------------- serializer


class MentorPaymentSerializer(serializers.ModelSerializer):
    """course_batch and mentor are set when the payment is added and never change.
    `internal` follows the mentor. Left out, `rate` is the mentor's rate (an
    internal mentor without one: the external average), `amount` is sessions x
    rate, and `due_on` of a part is the batch's start + 20 days per part."""

    course_batch = serializers.PrimaryKeyRelatedField(queryset=CourseBatch.objects.all())
    course_batch_name = serializers.CharField(source='course_batch.name', read_only=True)
    course = serializers.IntegerField(source='course_batch.course_id', read_only=True)
    course_name = serializers.CharField(source='course_batch.course.name', read_only=True)
    batch_start_date = serializers.DateField(source='course_batch.start_date', read_only=True)
    mentor = serializers.PrimaryKeyRelatedField(queryset=Mentor.objects.all())
    mentor_name = serializers.CharField(source='mentor.name', read_only=True)
    part_display = serializers.SerializerMethodField()
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True)
    status = serializers.ChoiceField(choices=Status.choices, required=False)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)

    class Meta:
        model = MentorPayment
        fields = [
            'id', 'course_batch', 'course_batch_name', 'course', 'course_name', 'batch_start_date',
            'mentor', 'mentor_name', 'internal', 'part', 'part_display', 'sessions', 'rate', 'amount',
            'due_on', 'status', 'status_display', 'paid_on', 'note', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['internal', 'created_at', 'updated_at']
        # One part per mentor and batch: validate() says it in words.
        validators = []

    def get_part_display(self, obj):
        return ordinal(obj.part)

    def validate_mentor(self, mentor):
        if self.instance is None and not mentor.is_active:
            raise ValidationError(f'{mentor.name} is switched off.')
        return mentor

    def validate_part(self, value):
        if value is not None and not 1 <= value <= MAX_PART:
            raise ValidationError(f'Pick a part from 1 to {MAX_PART}.')
        return value

    def _not_negative(self, value, what):
        if value is not None and value < 0:
            raise ValidationError(f"{what} can't be below 0.")
        return value

    def validate_sessions(self, value):
        return self._not_negative(value, 'Sessions')

    def validate_rate(self, value):
        return self._not_negative(value, 'The rate')

    def validate_amount(self, value):
        return self._not_negative(value, 'The amount')

    def validate_note(self, value):
        return (value or '').strip()

    def validate(self, attrs):
        if self.instance is not None:
            # A payment stays on its batch and mentor: add a new one instead.
            for name in ('course_batch', 'mentor'):
                if name in attrs and attrs[name] != getattr(self.instance, name):
                    raise ValidationError({name: ["This can't be changed. Delete the payment and add a new one."]})
                attrs.pop(name, None)
        current = self.instance
        batch = attrs.get('course_batch') or current.course_batch
        mentor = attrs.get('mentor') or current.mentor
        if current is None:
            if mentor.workspace_id != batch.course.workspace_id:
                raise ValidationError({'mentor': ['This mentor is in another workspace than the batch.']})
            attrs['internal'] = mentor.in_house
        internal = attrs['internal'] if current is None else current.internal

        def value(name):
            return attrs[name] if name in attrs else getattr(current, name, None)

        if current is None and attrs.get('rate') is None:
            attrs['rate'] = mentor.rate_per_session
            if attrs['rate'] is None and internal:
                attrs['rate'] = average_rate(batch.course.workspace_id)
        sessions, rate = value('sessions'), value('rate')
        amount_given = attrs.get('amount') is not None
        if not amount_given and (current is None or 'sessions' in attrs or 'rate' in attrs or 'amount' in attrs):
            if sessions is None or rate is None:
                raise ValidationError({'amount': ['Give the amount, or the sessions and the rate per session.']})
            attrs['amount'] = money(sessions * rate)

        part = value('part')
        if part is not None and 'part' in attrs:
            taken = MentorPayment._base_manager.filter(course_batch=batch, mentor=mentor, part=part)
            if current is not None:
                taken = taken.exclude(pk=current.pk)
            if taken.exists():
                raise ValidationError({'part': [f'{mentor.name} already has a {ordinal(part)} for this batch.']})
            if value('due_on') is None:
                attrs['due_on'] = due_date(batch, part)

        status = value('status') or (Status.COUNTED if internal else Status.TO_PAY)
        if internal and status != Status.COUNTED:
            raise ValidationError({'status': ["An internal mentor isn't paid per session: their sessions are only counted."]})
        if not internal and status == Status.COUNTED:
            raise ValidationError({'status': ['Only an internal mentor’s sessions are counted. Pick To pay or Paid.']})
        attrs['status'] = status
        if status == Status.PAID and value('paid_on') is None:
            attrs['paid_on'] = timezone.localdate()
        elif status != Status.PAID and value('paid_on') is not None:
            if 'paid_on' in attrs and 'status' not in attrs:
                raise ValidationError({'paid_on': ['Only a paid payment has a paid date.']})
            # Back to "to pay": it wasn't paid on that day after all.
            attrs['paid_on'] = None
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['amount'] = text(instance.amount)
        return data


# ------------------------------------------------------------------- viewset


class MentorPaymentFilter(django_filters.FilterSet):
    course = django_filters.NumberFilter(field_name='course_batch__course')
    month = MonthFilter(field_name='on_date')
    date__gte = django_filters.DateFilter(field_name='on_date', lookup_expr='gte')
    date__lte = django_filters.DateFilter(field_name='on_date', lookup_expr='lte')

    class Meta:
        model = MentorPayment
        fields = ['course_batch', 'mentor', 'status', 'internal', 'part']


class MarkPaidSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=MAX_MARK)
    paid_on = serializers.DateField(required=False)


class MentorPaymentViewSet(ReadRights, viewsets.ModelViewSet):
    """Mentor payments of course batches in the open workspace. Reading needs
    lead.view_mentorpayment; adding, editing and deleting the add / change /
    delete right. No PUT: edits are PATCH."""

    read_perm = 'lead.view_mentorpayment'
    serializer_class = MentorPaymentSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = MentorPaymentFilter
    search_fields = ['mentor__name', 'course_batch__name', 'course_batch__course__name', 'note']
    ordering_fields = ['on_date', 'due_on', 'paid_on', 'amount', 'created_at', 'part']
    ordering = ['-on_date', '-id']
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        return MentorPayment.objects.select_related(
            'course_batch__course', 'mentor', 'created_by',
        ).annotate(on_date=_on_date())

    def get_permissions(self):
        if self.action == 'mark_paid':
            return [IsAuthenticated(), needs('lead.change_mentorpayment')()]
        if self.request.method in SAFE_METHODS:
            return [IsAuthenticated()]
        return [IsAuthenticated(), IsStaffOrHasPermission()]

    def perform_create(self, serializer):
        try:
            with transaction.atomic():
                serializer.save(created_by=self.request.user)
        except IntegrityError:
            raise ValidationError({'part': ['This mentor already has that payment for this batch.']})

    def perform_destroy(self, instance):
        if instance.status == Status.PAID:
            raise ValidationError({'detail': 'This payment is marked paid. Mark it To pay first if that was a mistake.'})
        instance.delete()

    @action(detail=False, methods=['post'], url_path='mark-paid')
    def mark_paid(self, request):
        """Mark external mentors' To pay payments paid on `paid_on` (today when left out)."""
        body = MarkPaidSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        ids = list(dict.fromkeys(body.validated_data['ids']))
        on = body.validated_data.get('paid_on') or timezone.localdate()
        found = {p.pk: p for p in MentorPayment.objects.filter(pk__in=ids)}
        skipped, ready = [], []
        for pk in ids:
            payment = found.get(pk)
            if payment is None:
                skipped.append({'id': pk, 'reason': 'Not found.'})
            elif payment.status == Status.PAID:
                skipped.append({'id': pk, 'reason': 'Already paid.'})
            elif payment.status == Status.COUNTED:
                skipped.append({'id': pk, 'reason': 'An internal mentor’s sessions are only counted.'})
            else:
                ready.append(pk)
        marked = MentorPayment.objects.filter(pk__in=ready, status=Status.TO_PAY).update(
            status=Status.PAID, paid_on=on, updated_at=timezone.now(),
        )
        return Response({'marked': marked, 'paid_on': on.isoformat(), 'skipped': skipped})

    @action(detail=False, methods=['get'])
    def summary(self, request):
        """Totals and one row per mentor for the list's filters (e.g. ?month=2026-12)."""
        rows = self.filter_queryset(self.get_queryset()).order_by()
        sums = {
            'payments': Count('id'),
            'total_sessions': Coalesce(Sum('sessions'), Value(ZERO), output_field=MONEY),
            'total_amount': Coalesce(Sum('amount'), Value(ZERO), output_field=MONEY),
            **{
                key: Coalesce(Sum('amount', filter=Q(status=key)), Value(ZERO), output_field=MONEY)
                for key in Status.values
            },
        }
        totals = rows.aggregate(**sums)
        by_mentor = (
            rows.values('mentor', 'mentor__name', 'mentor__in_house', 'mentor__rate_per_session')
            .annotate(batches=Count('course_batch', distinct=True), **sums)
            .order_by('mentor__in_house', F('total_amount').desc(), 'mentor__name')
        )
        average = average_rate()
        return Response({
            'average_rate': text(average) if average is not None else None,
            'totals': _sums_json(totals),
            'by_mentor': [
                {
                    'mentor': row['mentor'],
                    'mentor_name': row['mentor__name'],
                    'internal': row['mentor__in_house'],
                    'rate_per_session': (
                        text(row['mentor__rate_per_session']) if row['mentor__rate_per_session'] is not None else None
                    ),
                    'batches': row['batches'],
                    **_sums_json(row),
                }
                for row in by_mentor
            ],
        })


def _sums_json(row):
    return {
        'payments': row['payments'],
        'sessions': f"{row['total_sessions']:.2f}".rstrip('0').rstrip('.') or '0',
        'amount': text(row['total_amount']),
        'paid': text(row[Status.PAID]),
        'to_pay': text(row[Status.TO_PAY]),
        'counted': text(row[Status.COUNTED]),
    }
