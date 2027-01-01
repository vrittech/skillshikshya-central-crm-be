from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

NEPAL = ZoneInfo('Asia/Kathmandu')

import django_filters
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.lead import business_day
from apps.lead.origin import ORIGIN_CHOICES, origin_case
from apps.lead.models import (
    LearningMode, Institution, Province, City, LeadSource, Campaign, LeadStatus, LeadPriority,
    LeadTag, Lead, LeadCourseInterest, Enrollment, Payment,
    LeadCall, LeadActivity, FollowUp, LeadDocument, Notification, TeamsLicence, LeadSheetRow, JoinType,
)


class LearningModeFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LearningMode
        fields = ['name', 'code', 'is_active']


class InstitutionFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = Institution
        fields = ['name', 'code', 'phone', 'is_active']


class ProvinceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = Province
        fields = ['name', 'code', 'is_active']


class CityFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = City
        fields = ['name', 'province', 'is_active']


class LeadSourceFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LeadSource
        fields = ['name', 'is_active']


class CampaignFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = Campaign
        fields = ['name', 'source', 'is_active']


class LeadStatusFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LeadStatus
        fields = ['name', 'is_active', 'is_final']


class LeadPriorityFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LeadPriority
        fields = ['name', 'is_active']


class LeadTagFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LeadTag
        fields = ['name', 'is_active']


# "(Blank)" in a filter: leads with nothing in that field (requirement 3).
BLANK = {'blank', 'none', 'null'}


class AnyOfFilter(django_filters.CharFilter):
    """One value or a comma list ("12,34,blank"): leads matching any of them, like
    ticking several boxes in an Excel filter. The word "blank" matches leads with
    the field empty. A single id ("12") works as before.

    ids=True: the values are ids (others are refused with 400); choices: the allowed
    words otherwise. many=True for a many-to-many field (tags).
    """

    def __init__(self, *args, ids=True, choices=None, many=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.ids, self.choices, self.many = ids, choices, many

    def parse(self, value):
        from rest_framework.exceptions import ValidationError

        parts = [p.strip() for p in str(value).split(',') if p.strip()]
        blank = any(p.lower() in BLANK for p in parts)
        values = [p for p in parts if p.lower() not in BLANK]
        if self.ids and not all(v.isdigit() for v in values):
            raise ValidationError({self.field_name: 'Give ids, separated by commas, or "blank".'})
        if self.choices is not None and not set(values) <= set(self.choices):
            raise ValidationError({self.field_name: f'Choose from: {", ".join(self.choices)}.'})
        return values, blank

    def filter(self, qs, value):
        if value in (None, ''):
            return qs
        values, blank = self.parse(value)
        match = Q()
        if values:
            match |= Q(**{f'{self.field_name}__in': values})
        if blank:
            match |= Q(**{f'{self.field_name}__isnull': True})
        if not match:
            return qs
        qs = qs.filter(match)
        return qs.distinct() if self.many else qs


def has_enrollment_in(status):
    """Condition for leads with an enrollment in `status`."""
    return Exists(Enrollment.objects.filter(lead=OuterRef('pk'), status=status))


class LeadFilter(django_filters.FilterSet):
    full_name = django_filters.CharFilter(lookup_expr='icontains')
    phone = django_filters.CharFilter(lookup_expr='icontains')
    email = django_filters.CharFilter(lookup_expr='icontains')
    notes = django_filters.CharFilter(lookup_expr='icontains')
    lead_score__gte = django_filters.NumberFilter(field_name='lead_score', lookup_expr='gte')
    lead_score__lte = django_filters.NumberFilter(field_name='lead_score', lookup_expr='lte')
    expected_revenue__gte = django_filters.NumberFilter(field_name='expected_revenue', lookup_expr='gte')
    expected_revenue__lte = django_filters.NumberFilter(field_name='expected_revenue', lookup_expr='lte')
    created_at__gte = django_filters.DateTimeFilter(field_name='created_at', lookup_expr='gte')
    created_at__lte = django_filters.DateTimeFilter(field_name='created_at', lookup_expr='lte')
    next_followup_at__gte = django_filters.DateTimeFilter(field_name='next_followup_at', lookup_expr='gte')
    next_followup_at__lte = django_filters.DateTimeFilter(field_name='next_followup_at', lookup_expr='lte')
    # Days are working days: a lead that came after 6 PM is the next day's (business_day.py).
    created_date = django_filters.DateFilter(method='filter_created_date')
    from_date = django_filters.DateFilter(method='filter_from_date')
    to_date = django_filters.DateFilter(method='filter_to_date')
    # Leads with at least one enrollment in this status: ?enrollment_status=pending,
    # or any of several: ?enrollment_status=pending,confirmed.
    enrollment_status = AnyOfFilter(
        ids=False, choices=Enrollment.Status.values, method='filter_enrollment_status',
    )
    # Several values at once, "blank" for none (requirement 3): ?primary_course=12,34,blank.
    # One value works as before; the __in / __isnull filters below stay too.
    primary_course = AnyOfFilter()
    assigned_counselor = AnyOfFilter()
    status = AnyOfFilter()
    priority = AnyOfFilter()
    source = AnyOfFilter()
    campaign = AnyOfFilter()
    province = AnyOfFilter()
    city = AnyOfFilter()
    sector = AnyOfFilter()
    tags = AnyOfFilter(many=True)
    # The lead tabs. A lead starts in New (nobody has answered yet), moves to
    # Responded once someone answers (Lead.responded_at), and leaves both
    # once enrolled: a student shows on Students, not here. A lead marked
    # dead leaves both for Dead (?dead=true) until it is brought back, and so
    # does one marked Not interested or Interested in next batch
    # (?parked=not_interested or next_batch).
    responded = django_filters.BooleanFilter(method='filter_responded')
    dead = django_filters.BooleanFilter(method='filter_dead')
    parked = django_filters.ChoiceFilter(choices=Lead.Parked.choices, method='filter_parked')
    # An action's tab on the Leads page (Settings › Actions).
    action = django_filters.NumberFilter(method='filter_action')
    # Where the lead came from: walk_in, counseling, social, website or other (apps/lead/origin.py).
    # Several: ?origin=walk_in,social.
    origin = AnyOfFilter(ids=False, choices=[c for c, _ in ORIGIN_CHOICES], method='filter_origin')
    # Ledger (apps/lead/ledger.py): from the old sheet and not answered yet.
    # The sheet_ filters match any of the lead's sheet rows.
    ledger = django_filters.BooleanFilter(method='filter_ledger')
    sheet_enrolled = django_filters.BooleanFilter(method='filter_sheet_enrolled')
    sheet_highlight = django_filters.CharFilter(method='filter_sheet_value')
    sheet_call_status = django_filters.CharFilter(method='filter_sheet_value')
    sheet_course = django_filters.CharFilter(method='filter_sheet_value')
    ledger_year = django_filters.NumberFilter(field_name='ledger_at', lookup_expr='year')
    # Normal, JRP or OTJ (?join_type=otj), and OTJ leads of one partner or OTJ batch.
    join_type = AnyOfFilter(ids=False, choices=JoinType.values)
    otj_partner = django_filters.NumberFilter(field_name='otj_memberships__otj_batch__partner', distinct=True)
    otj_batch = django_filters.NumberFilter(field_name='otj_memberships__otj_batch', distinct=True)
    # Interested in next batch (requirement 21): leads waiting for this batch, or for a
    # batch starting in a date range (their active interest).
    interested_batch = django_filters.NumberFilter(method='filter_interested')
    interested_start_from = django_filters.DateFilter(method='filter_interested')
    interested_start_to = django_filters.DateFilter(method='filter_interested')

    def filter_interested(self, queryset, name, value):
        from apps.lead.models import NextBatchInterest

        field = {
            'interested_batch': 'course_batch_id', 'interested_start_from': 'start_date__gte',
            'interested_start_to': 'start_date__lte',
        }[name]
        active = NextBatchInterest._base_manager.filter(
            lead=OuterRef('pk'), status=NextBatchInterest.Status.ACTIVE, **{field: value},
        )
        return queryset.filter(Exists(active))

    def filter_ledger(self, queryset, name, value):
        from apps.lead.ledger import ON_LEDGER

        if value is None:
            return queryset
        return queryset.filter(ON_LEDGER) if value else queryset.exclude(ON_LEDGER)

    def filter_sheet_enrolled(self, queryset, name, value):
        if value is None:
            return queryset
        enrolled = Exists(LeadSheetRow.objects.filter(lead=OuterRef('pk'), enrollment_status__iexact='enrolled'))
        return queryset.filter(enrolled if value else ~enrolled)

    def filter_sheet_value(self, queryset, name, value):
        field = {'sheet_highlight': 'highlight', 'sheet_call_status': 'call_status', 'sheet_course': 'course_name'}[name]
        rows = LeadSheetRow.objects.filter(lead=OuterRef('pk'), **{f'{field}__iexact': value.strip()})
        return queryset.filter(Exists(rows))

    def filter_origin(self, queryset, name, value):
        codes, _ = self.filters['origin'].parse(value)
        return queryset.alias(origin_code=origin_case()).filter(origin_code__in=codes)

    def filter_created_date(self, queryset, name, value):
        start, end = business_day.bounds(value)
        return queryset.filter(created_at__gte=start, created_at__lt=end)

    def filter_from_date(self, queryset, name, value):
        return queryset.filter(created_at__gte=business_day.start_of(value))

    def filter_to_date(self, queryset, name, value):
        return queryset.filter(created_at__lt=business_day.end_of(value))

    def filter_responded(self, queryset, name, value):
        if value is None:
            return queryset
        queryset = queryset.filter(
            is_converted=False, dead_at__isnull=True, parked_as='', responded_at__isnull=not value,
        )
        # Not answered and from the old sheet: on Ledger, not New.
        return queryset if value else queryset.filter(ledger_at__isnull=True)

    def filter_parked(self, queryset, name, value):
        return queryset.filter(is_converted=False, dead_at__isnull=True, parked_as=value)

    def filter_action(self, queryset, name, value):
        return queryset.filter(action_id=value, dead_at__isnull=True)

    def filter_dead(self, queryset, name, value):
        if value is None:
            return queryset
        if value:
            return queryset.filter(is_converted=False, dead_at__isnull=False)
        return queryset.filter(dead_at__isnull=True)

    def filter_enrollment_status(self, queryset, name, value):
        statuses, _ = self.filters['enrollment_status'].parse(value)
        return queryset.filter(Exists(Enrollment.objects.filter(lead=OuterRef('pk'), status__in=statuses)))

    class Meta:
        model = Lead
        fields = {
            'source': ['exact', 'in'],
            'campaign': ['exact', 'in'],
            'province': ['exact', 'in'],
            'city': ['exact', 'in'],
            'priority': ['exact'],
            'status': ['exact', 'in', 'isnull'],
            'assigned_counselor': ['exact', 'isnull'],
            'primary_course': ['exact'],
            'is_converted': ['exact'],
            'visited_office': ['exact'],
            'is_archived': ['exact'],
            'tags': ['exact'],
            'sector': ['exact', 'in', 'isnull'],
        }


class LeadCourseInterestFilter(django_filters.FilterSet):
    class Meta:
        model = LeadCourseInterest
        fields = ['course', 'is_primary', 'interest_level', 'stage']


class EnrollmentFilter(django_filters.FilterSet):
    enrollment_date__gte = django_filters.DateFilter(field_name='enrollment_date', lookup_expr='gte')
    enrollment_date__lte = django_filters.DateFilter(field_name='enrollment_date', lookup_expr='lte')

    class Meta:
        model = Enrollment
        fields = {
            'course': ['exact'],
            'status': ['exact', 'in'],
            'batch': ['exact'],
            'current_batch': ['exact'],
            'join_type': ['exact', 'in'],
        }

    # ?is_repeat=true: repeat seats only (Ledger repeats too); false: first enrollments only.
    is_repeat = django_filters.BooleanFilter(method='filter_is_repeat')

    def filter_is_repeat(self, queryset, name, value):
        repeats = Q(repeat_of__isnull=False) | Q(ledger_repeat=True)
        return queryset.filter(repeats) if value else queryset.exclude(repeats)


class PaymentFilter(django_filters.FilterSet):
    payment_date__gte = django_filters.DateTimeFilter(field_name='payment_date', lookup_expr='gte')
    payment_date__lte = django_filters.DateTimeFilter(field_name='payment_date', lookup_expr='lte')

    class Meta:
        model = Payment
        fields = {
            'account': ['exact'],
            'payment_method': ['exact'],
            'status': ['exact', 'in'],
        }


class LeadCallFilter(django_filters.FilterSet):
    caller = django_filters.CharFilter(lookup_expr='icontains')
    notes = django_filters.CharFilter(lookup_expr='icontains')
    call_timestamp__gte = django_filters.DateTimeFilter(field_name='call_timestamp', lookup_expr='gte')
    call_timestamp__lte = django_filters.DateTimeFilter(field_name='call_timestamp', lookup_expr='lte')

    class Meta:
        model = LeadCall
        fields = ['lead', 'direction', 'outcome']


class GlobalCallFilter(django_filters.FilterSet):
    caller = django_filters.CharFilter(lookup_expr='icontains')
    notes = django_filters.CharFilter(lookup_expr='icontains')
    call_timestamp__gte = django_filters.DateTimeFilter(field_name='call_timestamp', lookup_expr='gte')
    call_timestamp__lte = django_filters.DateTimeFilter(field_name='call_timestamp', lookup_expr='lte')
    # Whole days in Nepal time (Asia/Kathmandu), including 23:59:59 of date_to.
    date_from = django_filters.DateFilter(field_name='call_timestamp', method='filter_date_from')
    date_to = django_filters.DateFilter(field_name='call_timestamp', method='filter_date_to')
    created_by = django_filters.NumberFilter(field_name='created_by')
    student = django_filters.NumberFilter(field_name='lead__students')
    # Branch filter is offered to staff users only; branches are switched off for others.
    branch_id = django_filters.NumberFilter(method='filter_branch_id')

    def filter_branch_id(self, queryset, name, value):
        user = getattr(self.request, 'user', None)
        if user and (user.is_staff or user.is_superuser):
            return queryset.filter(branch_id=value)
        return queryset

    def filter_date_from(self, queryset, name, value):
        start = datetime.combine(value, time.min, tzinfo=NEPAL)
        return queryset.filter(call_timestamp__gte=start)

    def filter_date_to(self, queryset, name, value):
        end = datetime.combine(value, time.max, tzinfo=NEPAL)
        return queryset.filter(call_timestamp__lte=end)

    class Meta:
        model = LeadCall
        fields = ['lead', 'direction', 'outcome']


class LeadActivityFilter(django_filters.FilterSet):
    title = django_filters.CharFilter(lookup_expr='icontains')

    class Meta:
        model = LeadActivity
        fields = ['lead', 'activity_type', 'performed_by']


def nepal_today_bounds(now=None):
    """Start of today and start of tomorrow in Nepal time."""
    today = timezone.localtime(now or timezone.now(), NEPAL).date()
    start = datetime.combine(today, time.min, tzinfo=NEPAL)
    return start, start + timedelta(days=1)


def due_bucket(scheduled_at, bounds):
    """'overdue' (before today), 'today' or 'upcoming' (after today), by Nepal days."""
    start, end = bounds
    if scheduled_at < start:
        return 'overdue'
    return 'today' if scheduled_at < end else 'upcoming'


def due_q(bucket, bounds):
    start, end = bounds
    return {
        'overdue': Q(scheduled_at__lt=start),
        'today': Q(scheduled_at__gte=start, scheduled_at__lt=end),
        'tomorrow': Q(scheduled_at__gte=end, scheduled_at__lt=end + timedelta(days=1)),
        'upcoming': Q(scheduled_at__gte=end),
    }[bucket]


DUE_BUCKETS = ('overdue', 'today', 'upcoming')
# Tomorrow is part of upcoming, so it is a filter and a count, not a bucket.
DUE_CHOICES = ('overdue', 'today', 'tomorrow', 'upcoming')
OPEN_FOLLOWUP = Q(status__in=[FollowUp.Status.PENDING, FollowUp.Status.MISSED])


class FollowUpFilter(django_filters.FilterSet):
    scheduled_at__gte = django_filters.DateTimeFilter(field_name='scheduled_at', lookup_expr='gte')
    scheduled_at__lte = django_filters.DateTimeFilter(field_name='scheduled_at', lookup_expr='lte')
    # payment=true: only payment follow-ups (made by the reminder job); false: only the others.
    payment = django_filters.BooleanFilter(method='filter_payment')
    # open=true: still to do (pending or missed); false: completed or cancelled.
    open = django_filters.BooleanFilter(method='filter_open')
    # missed=true: missed at least once and moved on (apps/lead/missed.py).
    missed = django_filters.BooleanFilter(method='filter_missed')
    due = django_filters.ChoiceFilter(
        choices=[(b, b.title()) for b in DUE_CHOICES], method='filter_due',
    )
    # date=YYYY-MM-DD: follow-ups on that Nepal day.
    date = django_filters.DateFilter(method='filter_date')
    # course=<id>: follow-ups of leads asking about that course, and payment
    # follow-ups for it.
    course = django_filters.NumberFilter(method='filter_course')
    # origin=walk_in|counseling|social|website|other: follow-ups of leads from there.
    origin = django_filters.ChoiceFilter(choices=ORIGIN_CHOICES, method='filter_origin')

    def filter_origin(self, queryset, name, value):
        return queryset.alias(lead_origin_code=origin_case('lead__')).filter(lead_origin_code=value)

    def filter_payment(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.filter(enrollment__isnull=not value)

    def filter_open(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.filter(OPEN_FOLLOWUP) if value else queryset.exclude(OPEN_FOLLOWUP)

    def filter_missed(self, queryset, name, value):
        if value is None:
            return queryset
        return queryset.filter(missed_count__gt=0) if value else queryset.filter(missed_count=0)

    def filter_due(self, queryset, name, value):
        return queryset.filter(due_q(value, nepal_today_bounds()))

    def filter_date(self, queryset, name, value):
        start = datetime.combine(value, time.min, tzinfo=NEPAL)
        return queryset.filter(scheduled_at__gte=start, scheduled_at__lt=start + timedelta(days=1))

    def filter_course(self, queryset, name, value):
        asked = LeadCourseInterest.objects.filter(lead=OuterRef('lead'), course_id=value)
        return queryset.filter(
            Q(lead__primary_course_id=value) | Q(enrollment__course_id=value) | Exists(asked)
        )

    class Meta:
        model = FollowUp
        fields = ['lead', 'assigned_to', 'status']


class LeadDocumentFilter(django_filters.FilterSet):
    class Meta:
        model = LeadDocument
        fields = ['lead', 'document_type']


class GlobalEnrollmentFilter(django_filters.FilterSet):
    enrollment_date__gte = django_filters.DateFilter(field_name='enrollment_date', lookup_expr='gte')
    enrollment_date__lte = django_filters.DateFilter(field_name='enrollment_date', lookup_expr='lte')
    # The sale day (Nepal date).
    confirmed_on__gte = django_filters.DateFilter(field_name='confirmed_at', lookup_expr='date__gte')
    confirmed_on__lte = django_filters.DateFilter(field_name='confirmed_at', lookup_expr='date__lte')
    # seated = in a batch now, paused = paused out of one, none = never placed or left.
    seat = django_filters.ChoiceFilter(
        choices=[('seated', 'Seated'), ('paused', 'Paused'), ('none', 'No seat')],
        method='filter_seat',
    )

    def filter_seat(self, queryset, name, value):
        from apps.lead.services import filter_seat

        return filter_seat(queryset, value)

    class Meta:
        model = Enrollment
        fields = {
            'lead': ['exact'],
            'course': ['exact'],
            'status': ['exact', 'in'],
            'batch': ['exact'],
            'current_batch': ['exact'],
            'sold_by': ['exact', 'isnull'],
        }


class GlobalPaymentFilter(django_filters.FilterSet):
    payment_date__gte = django_filters.DateTimeFilter(field_name='payment_date', lookup_expr='gte')
    payment_date__lte = django_filters.DateTimeFilter(field_name='payment_date', lookup_expr='lte')
    lead = django_filters.NumberFilter(field_name='enrollment__lead_id')

    class Meta:
        model = Payment
        fields = {
            'enrollment': ['exact'],
            'account': ['exact'],
            'payment_method': ['exact'],
            'status': ['exact', 'in'],
        }


class NotificationFilter(django_filters.FilterSet):
    class Meta:
        model = Notification
        fields = ['recipient', 'is_read']


class TeamsLicenceFilter(django_filters.FilterSet):
    # open=true: licences in use now; false: freed ones.
    open = django_filters.BooleanFilter(field_name='released_at', lookup_expr='isnull')
    batch = django_filters.NumberFilter(field_name='enrollment__current_batch')
    student = django_filters.NumberFilter(field_name='enrollment__student')

    class Meta:
        model = TeamsLicence
        fields = ['enrollment']
