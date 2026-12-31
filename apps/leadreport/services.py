from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Count, F, Prefetch, Q, Sum
from django.db.models.functions import Coalesce, TruncDate, TruncMonth, TruncWeek
from django.utils import timezone

from apps.lead.models import (
    Adjustment, Enrollment, FollowUp, Lead, LeadActivity, LeadCall,
    LeadCourseInterest, Payment, PaymentPlan,
)
from apps.lead.services import (
    SEAT_STATES, annotated_seat_state, due_rows, filter_seat, with_seat,
)
from apps.callminutes.models import CallMinutesTransaction
from apps.lead import business_day
from apps.course.models import CourseBatch
from apps.course.money import MONEY_FIELDS, batch_figures, empty_figures, figures_json
from apps.student.models import Student

User = get_user_model()

DATE_PARSE_ERROR = 'Invalid date. Use YYYY-MM-DD format.'

LEAD_FILTER_PARAMS = [
    'status', 'source', 'campaign', 'priority',
    'assigned_counselor', 'primary_course', 'is_converted', 'is_archived',
]


def _to_bool(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() in ('true', '1', 'yes')


def _query_params(request):
    if hasattr(request, 'query_params'):
        return request.query_params
    return request.GET


def _query_param(request, name, default=None):
    params = _query_params(request)
    return params.get(name, default)


def _resolve_date_range(request):
    start = _query_param(request, 'start_date')
    end = _query_param(request, 'end_date')
    start_date = None
    end_date = None
    try:
        if start:
            start_date = timezone.datetime.strptime(start, '%Y-%m-%d').date()
        if end:
            end_date = timezone.datetime.strptime(end, '%Y-%m-%d').date()
    except ValueError:
        return None, None, DATE_PARSE_ERROR
    if start_date and end_date and start_date > end_date:
        return None, None, 'start_date cannot be after end_date.'
    return start_date, end_date, None


def _leads():
    # Leads still on Ledger (the old sheet) count once someone answers them.
    from apps.lead.ledger import ON_LEDGER

    return Lead.objects.filter(is_deleted=False).exclude(ON_LEDGER)


def _apply_lead_filters(request, qs, date_field='created_at'):
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return qs, start_date, end_date, error
    # Leads count by working day: one that came after 6 PM is the next day's.
    qs = _in_working_days(qs, date_field, start_date, end_date)
    for field in LEAD_FILTER_PARAMS:
        value = _query_param(request, field)
        if value in (None, ''):
            continue
        if field == 'is_converted':
            converted = _to_bool(value)
            if converted is not None:
                qs = qs.filter(is_converted=converted)
        elif field == 'is_archived':
            archived = _to_bool(value)
            if archived is not None:
                qs = qs.filter(is_archived=archived)
        else:
            qs = qs.filter(**{field: value})
    return qs, start_date, end_date, None


def _in_working_days(qs, field, start_date, end_date):
    if start_date:
        qs = qs.filter(**{f'{field}__gte': business_day.start_of(start_date)})
    if end_date:
        qs = qs.filter(**{f'{field}__lt': business_day.end_of(end_date)})
    return qs


def _refunds():
    return Adjustment.objects.filter(kind=Adjustment.Kind.REFUND)


def _collected(payments, refunds):
    """Successful payments less refunds, the same as batch profit's collected."""
    paid = payments.aggregate(total=Coalesce(Sum('amount'), Decimal('0')))['total']
    return paid - refunds.aggregate(total=Coalesce(Sum('amount'), Decimal('0')))['total']


def _lead_dimension_breakdown(request, qs, dimension, dimension_label):
    start_date, end_date, error = None, None, None
    qs, start_date, end_date, error = _apply_lead_filters(request, qs)
    if error:
        return {'error': error}
    if dimension in ('status',):
        rows = (
            qs.values(dimension_label, 'status__name', 'status__color')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    elif dimension == 'source':
        rows = (
            qs.values(dimension_label, 'source__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    elif dimension == 'campaign':
        rows = (
            qs.values(dimension_label, 'campaign__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    elif dimension == 'priority':
        rows = (
            qs.values(dimension_label, 'priority__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    elif dimension == 'assigned_counselor':
        rows = (
            qs.values(dimension_label, 'assigned_counselor__name')
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    else:
        rows = (
            qs.values(dimension_label)
            .annotate(count=Count('id'))
            .order_by('-count')
        )
    return {
        'dimension': dimension,
        'total': qs.count(),
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'results': list(rows),
    }


def lead_overview_report(request):
    qs, start_date, end_date, error = _apply_lead_filters(request, _leads())
    if error:
        return {'error': error}

    total = qs.count()
    converted = qs.filter(is_converted=True).count()
    conversion_rate = round((converted / total * 100), 1) if total else 0

    archived = qs.filter(is_archived=True).count()

    scope_qs = _in_working_days(qs, 'created_at', start_date, end_date)
    new_count = scope_qs.count()
    new_converted = scope_qs.filter(is_converted=True).count()

    followup_qs = FollowUp.objects.filter(lead__is_deleted=False)
    if start_date:
        followup_qs = followup_qs.filter(scheduled_at__date__gte=start_date)
    if end_date:
        followup_qs = followup_qs.filter(scheduled_at__date__lte=end_date)

    clead_ids = qs.values_list('id', flat=True)
    range_ids = scope_qs.values_list('id', flat=True)

    enrollments = Enrollment.objects.filter(lead_id__in=range_ids)
    payments = Payment.objects.filter(status='successful', enrollment__lead_id__in=range_ids)
    refunds = _refunds().filter(enrollment__lead_id__in=range_ids)
    revenue_collected = _collected(payments, refunds)

    expected_revenue = (
        qs.aggregate(total=Coalesce(Sum('expected_revenue'), Decimal('0')))['total']
    )

    loses = qs.filter(status__is_final=True).count()

    return {
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'leads': {
            'total': total,
            'new_in_range': new_count,
            'converted_total': converted,
            'converted_in_range': new_converted,
            'conversion_rate': conversion_rate,
            'archived': archived,
            'lost': loses,
        },
        'pipeline': {
            'active_leads': qs.filter(is_archived=False).count(),
            'expected_revenue': str(expected_revenue),
        },
        'enrollments': {
            'total': enrollments.count(),
            'revenue_collected': str(revenue_collected),
        },
        'students': Student.objects.count(),
        'communication': {
            'calls': LeadCall.objects.filter(lead_id__in=clead_ids).count(),
            'activities': LeadActivity.objects.filter(lead_id__in=clead_ids).count(),
            'followups': {
                'pending': followup_qs.filter(status='pending').count(),
                'overdue': followup_qs.filter(
                    status='pending', scheduled_at__lt=timezone.now()
                ).count(),
                'completed': followup_qs.filter(status='completed').count(),
                'missed': followup_qs.filter(status='missed').count(),
            },
        },
    }


def leads_by_status_report(request):
    qs = _leads()
    return _lead_dimension_breakdown(request, qs, 'status', 'status')


def leads_by_source_report(request):
    qs = _leads()
    return _lead_dimension_breakdown(request, qs, 'source', 'source')


def leads_by_campaign_report(request):
    qs = _leads()
    return _lead_dimension_breakdown(request, qs, 'campaign', 'campaign')


def leads_by_counselor_report(request):
    qs = _leads()
    return _lead_dimension_breakdown(request, qs, 'assigned_counselor', 'assigned_counselor')


def lead_trend_report(request):
    qs = _leads()
    qs, start_date, end_date, error = _apply_lead_filters(request, qs)
    if error:
        return {'error': error}

    group_by = _query_param(request, 'group_by', 'month')
    if group_by not in ('day', 'week', 'month'):
        group_by = 'month'

    trunc = {'day': TruncDate, 'week': TruncWeek, 'month': TruncMonth}[group_by]

    # A lead that came after 6 PM counts for the next day.
    shifted = F('created_at') + business_day.SHIFT
    rows = (
        qs.annotate(period=trunc(shifted, tzinfo=business_day.NEPAL))
        .values('period')
        .annotate(
            leads=Count('id'),
            converted=Count('id', filter=Q(is_converted=True)),
        )
        .order_by('period')
    )

    lead_ids = qs.values_list('id', flat=True)
    payment_rows = (
        Payment.objects
        .filter(status='successful', enrollment__lead_id__in=lead_ids)
        .annotate(period=trunc('payment_date'))
        .values('period')
        .annotate(revenue=Coalesce(Sum('amount'), Decimal('0')))
        .order_by('period')
    )
    revenue_by_period = {r['period']: r['revenue'] for r in payment_rows}

    results = [
        {
            'period': r['period'].isoformat() if r['period'] else None,
            'leads': r['leads'],
            'converted': r['converted'],
            'revenue': str(revenue_by_period.get(r['period'], 0)),
        }
        for r in rows
    ]

    return {
        'group_by': group_by,
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'results': results,
    }


def revenue_report(request):
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return {'error': error}

    payments = Payment.objects.filter(status='successful')
    if start_date:
        payments = payments.filter(payment_date__date__gte=start_date)
    if end_date:
        payments = payments.filter(payment_date__date__lte=end_date)

    refunds = _refunds()
    if start_date:
        refunds = refunds.filter(created_at__date__gte=start_date)
    if end_date:
        refunds = refunds.filter(created_at__date__lte=end_date)
    total_revenue = _collected(payments, refunds)

    # By account; a payment from before accounts counts under its method's name.
    method_names = dict(Payment.Method.choices)
    by_name = {}
    for row in (
        payments.values('account__name', 'payment_method')
        .annotate(amount=Coalesce(Sum('amount'), Decimal('0')), count=Count('id'))
        .order_by()
    ):
        name = row['account__name'] or method_names.get(row['payment_method'], row['payment_method'] or '')
        total = by_name.setdefault(name, {'account_name': name, 'amount': Decimal('0'), 'count': 0})
        total['amount'] += row['amount']
        total['count'] += row['count']
    by_method = sorted(by_name.values(), key=lambda r: -r['amount'])

    # What Who owes counts: the same enrollments and the same amounts. A
    # credit (we owe them) is not money to collect.
    owing = _confirmed_enrollments()
    if start_date:
        owing = owing.filter(enrollment_date__gte=start_date)
    if end_date:
        owing = owing.filter(enrollment_date__lte=end_date)
    today = timezone.localdate()
    outstanding = sum(
        (row['left'] for e in _ready_for_due_rows(owing) for row in _open_rows(e, today)),
        Decimal('0'),
    )
    from apps.otj import services as otj
    from apps.otj.models import OtjMember

    otj_collected = otj.collected(start_date, end_date)
    otj_totals = otj.totals_json(otj.totals(OtjMember.objects.all()))

    return {
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'summary': {
            # Student payments less refunds: without OTJ.
            'total_collected': str(total_revenue),
            # Partner payments for OTJ students (apps.otj), voided ones left out.
            'otj_collected': str(otj_collected),
            'total_collected_with_otj': str(total_revenue + otj_collected),
            'outstanding_to_collect': str(outstanding),
            # What partners still owe for their OTJ students (now, not by period).
            'otj_outstanding': otj_totals['due'],
            'successful_payments': payments.count(),
        },
        'by_payment_method': by_method,
        # Month by month, with and without OTJ: [{month, collected, otj_collected, total_with_otj}].
        'by_month': _revenue_by_month(payments, refunds, start_date, end_date),
    }


def _revenue_by_month(payments, refunds, start_date, end_date):
    """Collected per month: student payments less refunds, and OTJ partner payments."""
    from apps.otj.models import OtjPayment

    months = {}

    def add(month, key, amount):
        if month is None:
            return
        key_month = month.strftime('%Y-%m')
        row = months.setdefault(key_month, {'month': key_month, 'collected': Decimal('0'), 'otj_collected': Decimal('0')})
        row[key] += amount or 0

    for row in payments.annotate(m=TruncMonth('payment_date')).values('m').annotate(t=Sum('amount')).order_by():
        add(row['m'], 'collected', row['t'])
    for row in refunds.annotate(m=TruncMonth('created_at')).values('m').annotate(t=Sum('amount')).order_by():
        add(row['m'], 'collected', -(row['t'] or 0))
    otj_payments = OtjPayment.objects.filter(voided_at__isnull=True)
    if start_date:
        otj_payments = otj_payments.filter(payment_date__gte=start_date)
    if end_date:
        otj_payments = otj_payments.filter(payment_date__lte=end_date)
    for row in otj_payments.annotate(m=TruncMonth('payment_date')).values('m').annotate(t=Sum('amount')).order_by():
        add(row['m'], 'otj_collected', row['t'])
    return [
        {'month': r['month'], 'collected': str(r['collected']), 'otj_collected': str(r['otj_collected']),
         'total_with_otj': str(r['collected'] + r['otj_collected'])}
        for r in sorted(months.values(), key=lambda r: r['month'])
    ]


def enrollment_report(request):
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return {'error': error}

    enrollments = Enrollment.objects.all()
    if start_date:
        enrollments = enrollments.filter(enrollment_date__gte=start_date)
    if end_date:
        enrollments = enrollments.filter(enrollment_date__lte=end_date)

    course_param = _query_param(request, 'course')
    status_param = _query_param(request, 'enrollment_status')
    if course_param:
        enrollments = enrollments.filter(course=course_param)
    if status_param:
        enrollments = enrollments.filter(status=status_param)

    by_course = list(
        enrollments.values('course__name')
        .annotate(
            count=Count('id'),
            agreed_total=Coalesce(Sum('agreed_amount'), Decimal('0')),
        )
        .order_by('-count')
    )

    by_status = list(
        enrollments.values('status')
        .annotate(count=Count('id'))
        .order_by('-count')
    )

    collected = _collected(
        Payment.objects.filter(status='successful', enrollment__in=enrollments),
        _refunds().filter(enrollment__in=enrollments),
    )

    totals = enrollments.aggregate(
        count=Count('id'),
        listed_total=Coalesce(Sum('listed_fee'), Decimal('0')),
        agreed_total=Coalesce(Sum('agreed_amount'), Decimal('0')),
    )

    return {
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'summary': {
            'total_enrollments': totals['count'],
            'total_listed_fee': str(totals['listed_total']),
            'total_agreed_amount': str(totals['agreed_total']),
            'collected': str(collected),
        },
        'by_course': by_course,
        'by_status': by_status,
    }


def lead_conversion_report(request):
    qs = _leads()
    qs, start_date, end_date, error = _apply_lead_filters(request, qs)
    if error:
        return {'error': error}

    lead_ids = qs.values_list('id', flat=True)
    total = qs.count()

    stages = {
        'total_leads': total,
        'contacted': LeadCall.objects.filter(lead_id__in=lead_ids).values('lead').distinct().count()
        if lead_ids else 0,
        'with_activity': LeadActivity.objects.filter(lead_id__in=lead_ids).values('lead').distinct().count()
        if lead_ids else 0,
        'interested': LeadCourseInterest.objects.filter(lead_id__in=lead_ids).values('lead').distinct().count()
        if lead_ids else 0,
        'enrolled': Enrollment.objects.filter(lead_id__in=lead_ids).count(),
        'converted': qs.filter(is_converted=True).count(),
        'lost': qs.filter(status__is_final=True).count(),
    }
    rates = {}
    for name, value in stages.items():
        if name == 'total_leads':
            continue
        rates[f'{name}_rate'] = round((value / total * 100), 1) if total else 0
    rates['conversion_rate'] = rates.get('converted_rate', 0)

    return {
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'funnel': stages,
        'rates': rates,
    }


def counselor_performance_report(request):
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return {'error': error}

    # Through Lead.objects, so only counselors with leads in this workspace.
    counselors = User.objects.filter(
        pk__in=Lead.objects.filter(assigned_counselor__isnull=False).values('assigned_counselor'),
    )

    results = []
    for counselor in counselors:
        leads = _in_working_days(
            Lead.objects.filter(assigned_counselor=counselor, is_deleted=False), 'created_at', start_date, end_date,
        )

        lead_ids = leads.values_list('id', flat=True)
        converted = leads.filter(is_converted=True).count()
        total = leads.count()

        collected = (
            Payment.objects.filter(
                status='successful', enrollment__lead__assigned_counselor=counselor
            )
        )
        if start_date:
            collected = collected.filter(payment_date__date__gte=start_date)
        if end_date:
            collected = collected.filter(payment_date__date__lte=end_date)
        collected_total = collected.aggregate(total=Coalesce(Sum('amount'), Decimal('0')))['total']

        minutes_used = CallMinutesTransaction.objects.filter(user=counselor, type='deduction')
        if start_date:
            minutes_used = minutes_used.filter(created_at__date__gte=start_date)
        if end_date:
            minutes_used = minutes_used.filter(created_at__date__lte=end_date)
        seconds_used_total = -(
            minutes_used.aggregate(total=Coalesce(Sum('amount'), 0))['total'] or 0
        )

        results.append({
            'counselor': {
                'id': counselor.id,
                'name': counselor.name,
                'email': counselor.email,
            },
            'leads_assigned': total,
            'converted': converted,
            'conversion_rate': round((converted / total * 100), 1) if total else 0,
            'calls': LeadCall.objects.filter(lead_id__in=lead_ids).count() if lead_ids else 0,
            'activities': LeadActivity.objects.filter(lead_id__in=lead_ids).count() if lead_ids else 0,
            'followups_assigned': FollowUp.objects.filter(
                assigned_to=counselor, lead_id__in=lead_ids
            ).count() if lead_ids else 0,
            'followups_completed': FollowUp.objects.filter(
                assigned_to=counselor, lead_id__in=lead_ids, status='completed'
            ).count() if lead_ids else 0,
            'followups_pending': FollowUp.objects.filter(
                assigned_to=counselor, lead_id__in=lead_ids, status='pending'
            ).count() if lead_ids else 0,
            'enrollments': Enrollment.objects.filter(lead__assigned_counselor=counselor).count(),
            'revenue_collected': str(collected_total),
            'call_seconds_used': seconds_used_total,
            'seconds_remaining': counselor.call_seconds_balance,
            'call_minutes_used': round(seconds_used_total / 60, 1),
            'minutes_remaining': round(counselor.call_seconds_balance / 60, 1),
        })

    sort_key = _query_param(request, 'sort_by', 'leads_assigned')
    allowed = {
        'leads_assigned', 'converted', 'conversion_rate', 'calls',
        'activities', 'enrollments', 'revenue_collected',
        'call_minutes_used', 'minutes_remaining',
    }
    if sort_key not in allowed:
        sort_key = 'leads_assigned'
    results.sort(key=lambda r: r.get(sort_key), reverse=True)

    return {
        'date_range': {
            'start_date': start_date.isoformat() if start_date else None,
            'end_date': end_date.isoformat() if end_date else None,
        },
        'results': results,
    }

# ---------------------------------------------------------------- money owed

# How late a late part is, for the Who owes totals: (key, first day, last day).
LATE_BUCKETS = [
    ('days_1_30', 1, 30),
    ('days_31_60', 31, 60),
    ('days_61_90', 61, 90),
    ('over_90', 91, None),
]


def _confirmed_enrollments():
    """Confirmed, active and completed enrollments: the ones money is owed on."""
    return Enrollment.objects.filter(status__in=Enrollment.SEAT_STATUSES)


def _ready_for_due_rows(qs):
    """Enrollments with what each paid, and their money entries and due dates loaded."""
    return qs.annotate(
        paid_total=Coalesce(
            Sum('payments__amount', filter=Q(payments__status='successful')),
            Decimal('0'),
        ),
    ).prefetch_related(
        'adjustments',
        Prefetch('payment_plans', queryset=PaymentPlan.objects.prefetch_related('installments')),
    )


def _open_rows(enrollment, today):
    """The due rows of an enrollment from _ready_for_due_rows() that still have money left to pay."""
    rows = due_rows(enrollment, today=today, paid=enrollment.paid_total)
    return [r for r in rows if r['left'] > 0]


def _owing_enrollments(request):
    """Confirmed, active and completed enrollments, ready for due_rows()."""
    qs = _confirmed_enrollments()
    for name in ('course', 'batch'):
        value = _query_param(request, name)
        if value and str(value).isdigit():
            qs = qs.filter(**{f'{name}_id': int(value)})
    # The counselor who chases the money: the lead's counselor, the same person
    # the payment reminders hand the call to. 'none' = students with nobody.
    counselor = _query_param(request, 'counselor')
    if counselor == 'none':
        qs = qs.filter(lead__assigned_counselor__isnull=True)
    elif counselor and str(counselor).isdigit():
        qs = qs.filter(lead__assigned_counselor_id=int(counselor))
    # Who chases the batch's dues (CourseBatch.dues_owner, requirement 9). 'none' = no one set.
    owner = _query_param(request, 'dues_owner')
    if owner == 'none':
        qs = qs.filter(batch__dues_owner__isnull=True)
    elif owner and str(owner).isdigit():
        qs = qs.filter(batch__dues_owner_id=int(owner))
    qs = with_seat(qs)
    seat = _query_param(request, 'seat')
    if seat in SEAT_STATES:
        qs = filter_seat(qs, seat)
    return _ready_for_due_rows(qs.select_related(
        'lead', 'lead__assigned_counselor', 'student', 'course', 'batch', 'batch__dues_owner', 'current_batch',
    ))


def _who(enrollment):
    student = enrollment.student
    counselor = enrollment.lead.assigned_counselor
    return {
        'enrollment': enrollment.id,
        'lead': enrollment.lead_id,
        'name': student.full_name if student else enrollment.lead.full_name,
        'phone': (student.phone if student else None) or enrollment.lead.phone,
        'student_id': student.student_id if student else None,
        'course_name': enrollment.course.name,
        'batch': enrollment.batch_id,
        'batch_name': enrollment.batch.name if enrollment.batch else None,
        # Where the student sits now, when it isn't the batch the money is on (moved batch).
        'current_batch': enrollment.current_batch_id,
        'current_batch_name': enrollment.current_batch.name if enrollment.current_batch_id else None,
        'dues_owner': enrollment.batch.dues_owner_id if enrollment.batch else None,
        'dues_owner_name': (
            enrollment.batch.dues_owner.name if enrollment.batch and enrollment.batch.dues_owner_id else None
        ),
        'email': (student.email if student else None) or enrollment.lead.email,
        'counselor': counselor.id if counselor else None,
        'counselor_name': counselor.name if counselor else None,
        'seat_state': annotated_seat_state(enrollment),
        'paused_on': (
            enrollment.seat_on.isoformat()
            if annotated_seat_state(enrollment) == 'paused' and enrollment.seat_on else None
        ),
    }


def _owed_groups(results, key, name):
    """Who owes, added up per counselor or per batch: students, owed, late, longest late.

    Rows with no counselor (or no batch) make one group with id None.
    Biggest amount owed first.
    """
    groups = {}
    for r in results:
        g = groups.setdefault(r[key], {
            key: r[key], name: r[name], 'students': 0,
            'owed': Decimal('0'), 'late': Decimal('0'), 'days_late': 0,
        })
        g['students'] += 1
        g['owed'] += r['owed']
        g['late'] += r['late']
        g['days_late'] = max(g['days_late'], r['days_late'])
    rows = sorted(groups.values(), key=lambda g: (-g['owed'], g[name] or ''))
    return [{**g, 'owed': str(g['owed']), 'late': str(g['late'])} for g in rows]


def _with_owner(groups, results):
    """By-batch rows with the batch's dues owner (requirement 9)."""
    owners = {r['batch']: (r['dues_owner'], r['dues_owner_name']) for r in results}
    for g in groups:
        g['dues_owner'], g['dues_owner_name'] = owners.get(g['batch'], (None, None))
    return groups


def who_owes_report(request):
    """Every student who owes money: how much, how much is late, and how late.

    Optional filters: course, batch (the money batch), counselor (an id, or
    'none'), dues_owner (an id, or 'none'), seat (seated, paused or none),
    late_only. by_counselor and by_batch add the rows up.
    """
    today = timezone.localdate()
    late_only = _to_bool(_query_param(request, 'late_only'))
    results = []
    totals = {'owed': Decimal('0'), 'late': Decimal('0')}
    buckets = {key: Decimal('0') for key, _, _ in LATE_BUCKETS}

    for enrollment in _owing_enrollments(request):
        open_rows = _open_rows(enrollment, today)
        late_rows = [r for r in open_rows if r['status'] == 'late']
        owed = sum((r['left'] for r in open_rows), Decimal('0'))
        if owed <= 0 or (late_only and not late_rows):
            continue
        late = sum((r['left'] for r in late_rows), Decimal('0'))
        upcoming = next((r for r in open_rows if r['status'] != 'late'), None)
        results.append({
            **_who(enrollment),
            'owed': owed,
            'late': late,
            'days_late': max((r['days_late'] for r in late_rows), default=0),
            'next_due_on': upcoming['due_on'] if upcoming else None,
            'next_due_amount': upcoming['left'] if upcoming else None,
        })
        totals['owed'] += owed
        totals['late'] += late
        for row in late_rows:
            for key, first, last in LATE_BUCKETS:
                if row['days_late'] >= first and (last is None or row['days_late'] <= last):
                    buckets[key] += row['left']

    results.sort(key=lambda r: (-r['days_late'], -r['owed'], r['name']))
    return {
        'as_of': today.isoformat(),
        'summary': {
            'students': len(results),
            'total_owed': str(totals['owed']),
            'total_late': str(totals['late']),
            'not_late': str(totals['owed'] - totals['late']),
            **{key: str(amount) for key, amount in buckets.items()},
        },
        'by_counselor': _owed_groups(results, 'counselor', 'counselor_name'),
        'by_batch': _with_owner(_owed_groups(results, 'batch', 'batch_name'), results),
        'results': [
            {
                **r,
                'owed': str(r['owed']),
                'late': str(r['late']),
                'next_due_on': r['next_due_on'].isoformat() if r['next_due_on'] else None,
                'next_due_amount': (
                    str(r['next_due_amount']) if r['next_due_amount'] is not None else None
                ),
            }
            for r in results
        ],
    }


def _month_range(value, today):
    """First and last day of 'YYYY-MM', or of next month when value is empty."""
    if value:
        try:
            year, month = (int(part) for part in str(value).split('-'))
            first = date(year, month, 1)
        except (TypeError, ValueError):
            return None, None, 'Invalid month. Use YYYY-MM format.'
    else:
        first = date(today.year + today.month // 12, today.month % 12 + 1, 1)
    following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return first, following - timedelta(days=1), None


def due_in_month_report(request):
    """Every unpaid part due in a month (next month by default), less what is paid on it.

    Optional filters: month (YYYY-MM), course, batch (the money batch), seat.
    """
    today = timezone.localdate()
    first, last, error = _month_range(_query_param(request, 'month'), today)
    if error:
        return {'error': error}

    results = []
    for enrollment in _owing_enrollments(request):
        rows = due_rows(enrollment, today=today, paid=enrollment.paid_total)
        for row in rows:
            if row['left'] > 0 and row['due_on'] and first <= row['due_on'] <= last:
                results.append({
                    **_who(enrollment),
                    'kind': row['kind'],
                    'due_on': row['due_on'],
                    'amount': row['amount'],
                    'paid': row['paid'],
                    'left': row['left'],
                })

    results.sort(key=lambda r: (r['due_on'], r['name']))
    total = sum((r['left'] for r in results), Decimal('0'))
    return {
        'month': first.strftime('%Y-%m'),
        'start_date': first.isoformat(),
        'end_date': last.isoformat(),
        'summary': {
            'total_due': str(total),
            'parts': len(results),
            'students': len({r['enrollment'] for r in results}),
        },
        'results': [
            {
                **r,
                'due_on': r['due_on'].isoformat(),
                'amount': str(r['amount']),
                'paid': str(r['paid']),
                'left': str(r['left']),
            }
            for r in results
        ],
    }


# ---------------------------------------------------------------- batch profit


def _batch_row(batch, figures, closing, mentor_costs):
    from apps.course.services import close_figures

    return {
        'batch': batch.pk,
        'coursebatch_id': batch.coursebatch_id,
        'batch_number': batch.batch_number,
        'name': batch.name,
        'course': batch.course_id,
        'course_name': batch.course.name,
        'status': batch.status,
        'status_display': batch.get_status_display(),
        'start_date': batch.start_date.isoformat() if batch.start_date else None,
        'end_date': batch.end_date.isoformat() if batch.end_date else None,
        **figures_json(figures),
        # The part of `costs` that is mentor payments (apps.lead.mentor_payments).
        'mentor_costs': str(mentor_costs),
        'margin': _margin(figures),
        'closed_at': closing.created_at.isoformat() if closing else None,
        'at_close': figures_json(close_figures(closing)) if closing else None,
    }


def batch_profit_report(request):
    """Each batch's fees, collected, owed, costs and profit, newest batch first.

    Money counts on the batch the student first joined. A closed batch also
    has its figures at close. Optional filters: course, status, and
    start_date / end_date for batches that start in that range.
    """
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return {'error': error}
    batches = CourseBatch.objects.select_related('course')
    if start_date:
        batches = batches.filter(start_date__gte=start_date)
    if end_date:
        batches = batches.filter(start_date__lte=end_date)
    course = _query_param(request, 'course')
    if course and str(course).isdigit():
        batches = batches.filter(course_id=int(course))
    status = _query_param(request, 'status')
    if status:
        if status not in CourseBatch.Status.values:
            return {'error': f'Unknown status: {status}.'}
        batches = batches.filter(status=status)
    batches = list(batches.order_by(F('start_date').desc(nulls_last=True), '-id'))

    figures = batch_figures([b.pk for b in batches])
    total = empty_figures()
    for f in figures.values():
        total['students'] += f['students']
        for name in MONEY_FIELDS:
            total[name] += f[name]
    closings = _last_closings(batches)
    from apps.lead.mentor_payments import batch_totals

    mentors = batch_totals([b.pk for b in batches])
    mentor_costs = sum((m['total'] for m in mentors.values()), Decimal('0'))
    return {
        'summary': {'batches': len(batches), **figures_json(total), 'mentor_costs': str(mentor_costs)},
        'courses': _by_course(batches, figures),
        'results': [_batch_row(b, figures[b.pk], closings.get(b.pk), mentors[b.pk]['total']) for b in batches],
    }


def _margin(figures):
    """Profit as a share of the money collected, in percent (one decimal), or None."""
    if not figures['collected']:
        return None
    return str(round(figures['profit'] * 100 / figures['collected'], 1))


def _by_course(batches, figures):
    """The batches' figures added up per course, for the course cards of the Batch profit
    page (requirement 10: the same look as the Batches page). Courses in name order."""
    courses = {}
    for batch in batches:
        row = courses.setdefault(batch.course_id, {
            'course': batch.course_id, 'course_name': batch.course.name, 'batches': 0,
            'by_status': {value: 0 for value in CourseBatch.Status.values}, 'figures': empty_figures(),
        })
        row['batches'] += 1
        row['by_status'][batch.status] += 1
        f = figures[batch.pk]
        row['figures']['students'] += f['students']
        for name in MONEY_FIELDS:
            row['figures'][name] += f[name]
    return [
        {
            'course': row['course'], 'course_name': row['course_name'], 'batches': row['batches'],
            'by_status': row['by_status'], **figures_json(row['figures']), 'margin': _margin(row['figures']),
        }
        for row in sorted(courses.values(), key=lambda r: r['course_name'].lower())
    ]


def _last_closings(batches):
    """{batch id: its last close row}, for closed batches whose last row is a close."""
    from apps.course.models import BatchClosing

    closed = [b.pk for b in batches if b.status == CourseBatch.Status.CLOSED]
    last = {}
    for row in BatchClosing.objects.filter(course_batch_id__in=closed).order_by('created_at', 'id'):
        last[row.course_batch_id] = row
    return {pk: row for pk, row in last.items() if row.kind == BatchClosing.Kind.CLOSE}


# An open enquiry with no stage change for this many days is stale.
STALE_DAYS = 14


def _rate(part, whole):
    return round(part * 100 / whole, 1) if whole else 0.0


def _enquiry_depth(row):
    """How far down the funnel the enquiry got: 0 New … 3 Won. Lost counts where it died."""
    funnel = list(LeadCourseInterest.FUNNEL)
    stage = row['lost_at_stage'] if row['stage'] == LeadCourseInterest.Stage.LOST else row['stage']
    return funnel.index(stage) if stage in funnel else 0


def _enquiry_breakdown(rows, key, name, empty_name):
    groups = {}
    for row in rows:
        group = groups.setdefault(row[key], {
            'id': row[key], 'name': name(row) or empty_name,
            'enquiries': 0, 'won': 0, 'lost': 0, 'open': 0,
        })
        group['enquiries'] += 1
        if row['stage'] == LeadCourseInterest.Stage.WON:
            group['won'] += 1
        elif row['stage'] == LeadCourseInterest.Stage.LOST:
            group['lost'] += 1
        else:
            group['open'] += 1
    result = sorted(groups.values(), key=lambda g: (-g['enquiries'], g['name']))
    for group in result:
        group['win_rate'] = _rate(group['won'], group['enquiries'])
    return result


def enquiry_funnel_report(request):
    """Where enquiries die: how many reach each stage, where the lost ones stopped and why.

    Counts enquiries taken in the date range (start_date, end_date on the
    day the enquiry was made). Optional
    filters: course, source, counselor.
    """
    start_date, end_date, error = _resolve_date_range(request)
    if error:
        return {'error': error}
    enquiries = LeadCourseInterest.objects.filter(lead__is_deleted=False)
    if start_date:
        enquiries = enquiries.filter(created_at__date__gte=start_date)
    if end_date:
        enquiries = enquiries.filter(created_at__date__lte=end_date)
    for param, field in (('course', 'course_id'), ('source', 'source_id'), ('counselor', 'counselor_id')):
        value = _query_param(request, param)
        if value and str(value).isdigit():
            enquiries = enquiries.filter(**{field: int(value)})

    rows = list(enquiries.values(
        'stage', 'lost_at_stage', 'lost_reason', 'stage_changed_at',
        'course_id', 'course__name', 'course_name', 'source_id', 'source__name',
        'counselor_id', 'counselor__name',
    ))
    Stage = LeadCourseInterest.Stage
    stale_before = timezone.now() - timedelta(days=STALE_DAYS)
    total = len(rows)
    won = sum(1 for r in rows if r['stage'] == Stage.WON)
    lost = sum(1 for r in rows if r['stage'] == Stage.LOST)
    open_rows = [r for r in rows if r['stage'] in LeadCourseInterest.OPEN_STAGES]
    depths = [_enquiry_depth(r) for r in rows]

    funnel = []
    for index, stage in enumerate(LeadCourseInterest.FUNNEL):
        reached = sum(1 for d in depths if d >= index)
        lost_here = sum(1 for r in rows if r['stage'] == Stage.LOST and r['lost_at_stage'] == stage)
        funnel.append({
            'stage': stage,
            'label': Stage(stage).label,
            'reached': reached,
            'reached_rate': _rate(reached, total),
            'open': sum(1 for r in open_rows if r['stage'] == stage),
            'lost': lost_here,
            'lost_rate': _rate(lost_here, reached),
        })

    reasons = {}
    for r in rows:
        if r['stage'] == Stage.LOST:
            reasons[r['lost_reason']] = reasons.get(r['lost_reason'], 0) + 1
    lost_by_reason = sorted(
        (
            {'reason': reason, 'label': LeadCourseInterest.LostReason(reason).label,
             'count': count, 'rate': _rate(count, lost)}
            for reason, count in reasons.items()
        ),
        key=lambda x: (-x['count'], x['label']),
    )

    return {
        'summary': {
            'enquiries': total,
            'won': won,
            'lost': lost,
            'open': len(open_rows),
            'stale': sum(1 for r in open_rows if r['stage_changed_at'] < stale_before),
            'stale_days': STALE_DAYS,
            'win_rate': _rate(won, total),
        },
        'funnel': funnel,
        'lost_by_reason': lost_by_reason,
        'by_course': _enquiry_breakdown(
            rows, 'course_id', lambda r: r['course__name'] or r['course_name'], 'No course',
        ),
        'by_source': _enquiry_breakdown(rows, 'source_id', lambda r: r['source__name'], 'No source'),
        'by_counselor': _enquiry_breakdown(
            rows, 'counselor_id', lambda r: r['counselor__name'], 'Not assigned',
        ),
    }

