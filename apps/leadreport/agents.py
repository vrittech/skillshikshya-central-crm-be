"""Agent sales: who holds how many leads, who sold whom, and what came of it.

The agent of a sale is the user the enrollment is credited to
(Enrollment.sold_by). A sale is a confirmed enrollment; its day is
confirmed_at. Payments, refunds and cancellations count for the enrollment's
agent, whoever holds the lead now. Leads count for the counselor they are
assigned to now.

Every figure is for the period (start_date, end_date) except the ones that
are "now": leads held, pending enrollments and money owed.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import (
    Count, DecimalField, ExpressionWrapper, F, OuterRef, Q, Subquery, Sum, Value,
)
from django.db.models.functions import Coalesce, TruncDate, TruncMonth
from django.utils import timezone

from apps.workspace.access import can_open_q
from apps.lead.models import Adjustment, Enrollment, EnrollmentHistory, FollowUp, Lead, Payment
from apps.leadreport.services import _resolve_date_range

User = get_user_model()

MONEY = DecimalField(max_digits=14, decimal_places=2)
ZERO = Decimal('0')
# A sale that was lost: cancelled after confirm, or the student dropped out.
LOST = (Enrollment.Status.CANCELLED, Enrollment.Status.DROPPED_OUT)
NO_AGENT = 'none'
# Longest list of sales or refunds one agent's page shows, newest first.
LIST_LIMIT = 500

# Figures that are money, hidden from users without lead.view_payment.
MONEY_KEYS = (
    'sales_value', 'average_sale', 'lost_value', 'pending_value', 'collected',
    'refunded', 'net_collected', 'owed', 'target', 'target_progress',
)
LIST_MONEY_KEYS = ('agreed', 'paid', 'refunded', 'owed', 'amount')
TREND_MONEY_KEYS = ('sales_value', 'collected', 'refunded')


def _sum_of(model, **filters):
    rows = (
        model.objects.filter(enrollment=OuterRef('pk'), **filters)
        .order_by().values('enrollment').annotate(total=Sum('amount')).values('total')[:1]
    )
    return Coalesce(Subquery(rows, output_field=MONEY), Value(ZERO), output_field=MONEY)


def with_money(qs):
    """Each enrollment with m_paid, m_refunded and m_owed (as remaining_amount)."""
    kind = Adjustment.Kind
    qs = qs.annotate(
        m_paid=_sum_of(Payment, status=Payment.Status.SUCCESSFUL),
        m_extra=_sum_of(Adjustment, kind=kind.EXTRA_CHARGE),
        m_discount=_sum_of(Adjustment, kind=kind.DISCOUNT),
        m_write_off=_sum_of(Adjustment, kind=kind.WRITE_OFF),
        m_refunded=_sum_of(Adjustment, kind=kind.REFUND),
        m_moved_out=_sum_of(Adjustment, kind=kind.MOVED_OUT),
        m_credit=_sum_of(Adjustment, kind=kind.CREDIT),
    )
    return qs.annotate(m_owed=ExpressionWrapper(
        F('agreed_amount') + F('m_extra') - F('m_discount') - F('m_write_off')
        - F('m_moved_out') - F('m_credit') - F('m_paid') + F('m_refunded'),
        output_field=MONEY,
    ))


CENT = Decimal('0.01')


def _money(value):
    return str(Decimal(value if value is not None else ZERO).quantize(CENT))


def _rate(part, whole):
    return round(float(part) / float(whole) * 100, 1) if whole else 0


class Scope:
    """The period of a report, from the request."""

    def __init__(self, request):
        self.start, self.end, self.error = _resolve_date_range(request)

    def in_period(self, qs, field):
        if self.start:
            qs = qs.filter(**{f'{field}__date__gte': self.start})
        if self.end:
            qs = qs.filter(**{f'{field}__date__lte': self.end})
        return qs

    def period_q(self, field):
        q = Q()
        if self.start:
            q &= Q(**{f'{field}__date__gte': self.start})
        if self.end:
            q &= Q(**{f'{field}__date__lte': self.end})
        return q

    def leads(self):
        from apps.lead.ledger import ON_LEDGER

        return Lead.objects.filter(is_deleted=False).exclude(ON_LEDGER)

    def enrollments(self):
        return Enrollment.objects.all()

    def sales(self):
        """Enrollments confirmed in the period, whatever their status now.

        A repeat seat (no fee) and an enrollment made by Change course (the
        sale was the first course's) are not sales.
        """
        qs = self.enrollments().filter(
            confirmed_at__isnull=False, repeat_of__isnull=True, changed_from__isnull=True,
        ).exclude(
            status=Enrollment.Status.PENDING,
        )
        return self.in_period(qs, 'confirmed_at')

    def one_month(self):
        """True when the period is one whole calendar month."""
        return bool(
            self.start and self.end and self.start.day == 1
            and (self.start.year, self.start.month) == (self.end.year, self.end.month)
            and self.end.day == monthrange(self.end.year, self.end.month)[1]
        )

    def json(self):
        return {
            'start_date': self.start.isoformat() if self.start else None,
            'end_date': self.end.isoformat() if self.end else None,
        }


def _by_agent(qs, field, **figures):
    """{agent id or None: {figure: value}} from one grouped query."""
    rows = qs.order_by().values(field).annotate(**figures)
    return {row[field]: row for row in rows}


def _figures(scope, agents=None):
    """Every figure per agent id (None = no agent), from a few grouped queries.

    agents, when given, limits the queries to those ids (None in it = no agent).
    """
    def only(qs, field):
        if agents is None:
            return qs
        ids = [a for a in agents if a is not None]
        q = Q(**{f'{field}__in': ids})
        if None in agents:
            q |= Q(**{f'{field}__isnull': True})
        return qs.filter(q)

    open_q = Q(is_converted=False, is_archived=False) & ~Q(status__is_final=True)
    leads = _by_agent(
        only(scope.leads(), 'assigned_counselor'), 'assigned_counselor',
        leads=Count('id'),
        open_leads=Count('id', filter=open_q),
        converted_leads=Count('id', filter=Q(is_converted=True)),
        new_leads=Count('id', filter=scope.period_q('created_at')),
    )
    followups = FollowUp.objects.filter(
        status=FollowUp.Status.PENDING, scheduled_at__lt=timezone.now(), lead__is_deleted=False,
    )
    followups = _by_agent(
        only(followups, 'assigned_to'), 'assigned_to', overdue_followups=Count('id'),
    )
    sales = _by_agent(
        only(scope.sales(), 'sold_by'), 'sold_by',
        sales=Count('id'),
        sales_value=Coalesce(Sum('agreed_amount'), Value(ZERO), output_field=MONEY),
        students=Count('lead', distinct=True),
        lost=Count('id', filter=Q(status__in=LOST)),
        lost_value=Coalesce(
            Sum('agreed_amount', filter=Q(status__in=LOST)), Value(ZERO), output_field=MONEY,
        ),
    )
    pending = _by_agent(
        only(scope.enrollments().filter(status=Enrollment.Status.PENDING), 'sold_by'), 'sold_by',
        pending=Count('id'),
        pending_value=Coalesce(Sum('agreed_amount'), Value(ZERO), output_field=MONEY),
    )
    payments = Payment.objects.filter(status=Payment.Status.SUCCESSFUL)
    collected = _by_agent(
        only(scope.in_period(payments, 'payment_date'), 'enrollment__sold_by'),
        'enrollment__sold_by',
        payments=Count('id'),
        collected=Coalesce(Sum('amount'), Value(ZERO), output_field=MONEY),
    )
    refunds = Adjustment.objects.filter(kind=Adjustment.Kind.REFUND)
    refunds = _by_agent(
        only(scope.in_period(refunds, 'created_at'), 'enrollment__sold_by'),
        'enrollment__sold_by',
        refunds=Count('id'),
        refunded=Coalesce(Sum('amount'), Value(ZERO), output_field=MONEY),
        refunded_students=Count('enrollment__lead', distinct=True),
    )
    owed = {}
    owing = with_money(
        only(scope.enrollments().filter(status__in=Enrollment.SEAT_STATUSES), 'sold_by'),
    ).filter(m_owed__gt=0)
    for agent, amount in owing.values_list('sold_by', 'm_owed'):
        row = owed.setdefault(agent, {'owed': ZERO, 'owing_students': 0})
        row['owed'] += amount
        row['owing_students'] += 1

    merged = {}
    for source in (leads, followups, sales, pending, collected, refunds, owed):
        for agent, values in source.items():
            merged.setdefault(agent, {}).update(values)
    return merged


EMPTY = {
    'leads': 0, 'open_leads': 0, 'converted_leads': 0, 'new_leads': 0, 'overdue_followups': 0,
    'sales': 0, 'sales_value': ZERO, 'students': 0, 'lost': 0, 'lost_value': ZERO,
    'pending': 0, 'pending_value': ZERO, 'payments': 0, 'collected': ZERO,
    'refunds': 0, 'refunded': ZERO, 'refunded_students': 0, 'owed': ZERO, 'owing_students': 0,
}


def _row(values, target=None):
    """One agent's figures, money as strings, with the rates worked out."""
    v = {**EMPTY, **{k: values[k] for k in EMPTY if k in values}}
    net = v['collected'] - v['refunded']
    row = {
        **v,
        'conversion_rate': _rate(v['converted_leads'], v['leads']),
        'average_sale': (v['sales_value'] / v['sales']).quantize(CENT) if v['sales'] else ZERO,
        'net_collected': net,
        'target': target,
        'target_progress': _rate(v['sales_value'], target) if target else None,
    }
    return {
        k: (_money(val) if isinstance(val, Decimal) else val)
        for k, val in row.items()
    }


def _agent_json(user):
    if user is None:
        return None
    return {
        'id': user.id, 'name': user.name, 'email': user.email,
        'designation': user.designation, 'phone': user.phone,
        'is_active': user.is_active, 'is_staff': user.is_staff or user.is_superuser,
    }


def _target(user, scope):
    """The agent's monthly sales target, when the period is one whole month."""
    if user is None or not scope.one_month() or not user.monthly_enrollment_target:
        return None
    return Decimal(user.monthly_enrollment_target)


def _trend(scope, agents=None):
    """Sales, money in and refunds per day (periods up to 31 days) or per month."""
    sales = scope.sales()
    payments = scope.in_period(
        Payment.objects.filter(status=Payment.Status.SUCCESSFUL), 'payment_date',
    )
    refunds = scope.in_period(Adjustment.objects.filter(kind=Adjustment.Kind.REFUND), 'created_at')
    if agents is not None:
        ids = [a for a in agents if a is not None]
        def only(qs, field):
            q = Q(**{f'{field}__in': ids})
            if None in agents:
                q |= Q(**{f'{field}__isnull': True})
            return qs.filter(q)
        sales = only(sales, 'sold_by')
        payments = only(payments, 'enrollment__sold_by')
        refunds = only(refunds, 'enrollment__sold_by')

    today = timezone.localdate()
    end = scope.end or today
    start = scope.start
    if start is None:
        firsts = [
            d for d in (
                sales.order_by('confirmed_at').values_list('confirmed_at', flat=True).first(),
                payments.order_by('payment_date').values_list('payment_date', flat=True).first(),
                refunds.order_by('created_at').values_list('created_at', flat=True).first(),
            ) if d is not None
        ]
        start = timezone.localdate(min(firsts)) if firsts else end
    by_day = (end - start).days < 31
    trunc = TruncDate if by_day else TruncMonth

    def bucket(day):
        return day if by_day else date(day.year, day.month, 1)

    buckets = {}
    day = bucket(start)
    while day <= end and len(buckets) < 400:
        buckets[day] = {
            'period': day.isoformat() if by_day else day.strftime('%Y-%m'),
            'sales': 0, 'sales_value': ZERO, 'collected': ZERO, 'refunds': 0, 'refunded': ZERO,
        }
        if by_day:
            day += timedelta(days=1)
        else:
            day = date(day.year + day.month // 12, day.month % 12 + 1, 1)

    def add(qs, field, **figures):
        rows = qs.annotate(p=trunc(field)).order_by().values('p').annotate(**figures)
        for row in rows:
            p = row.pop('p')
            p = p.date() if hasattr(p, 'date') and callable(p.date) else p
            target = buckets.get(bucket(p))
            if target is not None:
                target.update({k: target[k] + val for k, val in row.items()})

    add(sales, 'confirmed_at', sales=Count('id'), sales_value=Coalesce(
        Sum('agreed_amount'), Value(ZERO), output_field=MONEY,
    ))
    add(payments, 'payment_date', collected=Coalesce(Sum('amount'), Value(ZERO), output_field=MONEY))
    add(refunds, 'created_at', refunds=Count('id'), refunded=Coalesce(
        Sum('amount'), Value(ZERO), output_field=MONEY,
    ))
    return {
        'by': 'day' if by_day else 'month',
        'results': [
            {k: (_money(v) if isinstance(v, Decimal) else v) for k, v in b.items()}
            for b in buckets.values()
        ],
    }


def agent_sales_report(request):
    """Every agent with their leads, sales, money in, refunds and what is owed.

    Agents with nothing to show are left out, except active users who can
    open the workspace, so an agent who sold nothing still shows. Sales and leads with no
    agent make one row with agent None.
    """
    scope = Scope(request)
    if scope.error:
        return {'error': scope.error}
    figures = _figures(scope)
    users = User.objects.filter(
        Q(pk__in=[a for a in figures if a is not None])
        | (Q(is_active=True, is_staff=False, is_superuser=False) & can_open_q()),
    ).distinct()
    results = []
    totals = {}
    for user in users:
        values = figures.get(user.pk, {})
        results.append({'agent': _agent_json(user), **_row(values, _target(user, scope))})
    if None in figures:
        results.append({'agent': None, **_row(figures[None])})
    for values in figures.values():
        for key in EMPTY:
            if key in values:
                totals[key] = totals.get(key, 0) + values[key]
    # One student can be on sales or refunds of two agents: count them once.
    totals['students'] = scope.sales().values('lead').distinct().count()
    refunded = Adjustment.objects.filter(kind=Adjustment.Kind.REFUND)
    totals['refunded_students'] = scope.in_period(refunded, 'created_at').values(
        'enrollment__lead',
    ).distinct().count()
    results.sort(key=lambda r: (-r['sales'], -Decimal(r['sales_value']), -r['leads'],
                                (r['agent'] or {}).get('name') or '~'))
    total_target = sum(
        (Decimal(r['target']) for r in results if r['target'] is not None), ZERO,
    )
    return {
        'date_range': scope.json(),
        'totals': _row(totals, total_target or None),
        'results': results,
        'trend': _trend(scope),
    }


def _sale_json(enrollment):
    lead = enrollment.lead
    student = enrollment.student
    holder = lead.assigned_counselor
    return {
        'enrollment': enrollment.id,
        'lead': lead.id,
        'name': student.full_name if student else lead.display_name,
        'student_id': student.student_id if student else None,
        'phone': (student.phone if student else None) or lead.phone,
        'course_name': enrollment.course.name,
        'batch_name': enrollment.batch.name if enrollment.batch_id else None,
        'status': enrollment.status,
        'status_label': enrollment.get_status_display(),
        'enrollment_date': enrollment.enrollment_date.isoformat() if enrollment.enrollment_date else None,
        'confirmed_at': enrollment.confirmed_at.isoformat() if enrollment.confirmed_at else None,
        'agreed': _money(enrollment.agreed_amount),
        'paid': _money(enrollment.m_paid),
        'refunded': _money(enrollment.m_refunded),
        'owed': _money(max(enrollment.m_owed, ZERO)),
        # Who holds the lead now, when it is someone else than the agent.
        'counselor_name': holder.name if holder and holder.pk != enrollment.sold_by_id else None,
    }


def _person(enrollment):
    student = enrollment.student
    return student.full_name if student else enrollment.lead.display_name


def agent_detail_report(request, agent):
    """One agent (an id, or 'none' for sales with no agent): figures and lists."""
    scope = Scope(request)
    if scope.error:
        return {'error': scope.error}
    if agent == NO_AGENT:
        user, ids = None, [None]
    else:
        user = User.objects.filter(pk=agent).first()
        if user is None:
            return {'error': 'No such counselor.', 'status': 404}
        ids = [user.pk]
    who = Q(sold_by__isnull=True) if user is None else Q(sold_by=user)

    figures = _figures(scope, agents=ids).get(ids[0], {})
    related = ('lead', 'lead__assigned_counselor', 'student', 'course', 'batch')
    sales = with_money(scope.sales().filter(who)).select_related(*related).order_by(
        '-confirmed_at', '-id',
    )[:LIST_LIMIT]
    pending = with_money(
        scope.enrollments().filter(who, status=Enrollment.Status.PENDING),
    ).select_related(*related).order_by('-enrollment_date', '-id')[:LIST_LIMIT]

    refunds = Adjustment.objects.filter(kind=Adjustment.Kind.REFUND).filter(
        Q(enrollment__sold_by__isnull=True) if user is None else Q(enrollment__sold_by=user),
    )
    refunds = scope.in_period(refunds, 'created_at').select_related(
        'enrollment__lead', 'enrollment__student', 'enrollment__course', 'created_by',
    ).order_by('-created_at', '-id')[:LIST_LIMIT]

    leads = scope.leads().filter(
        Q(assigned_counselor__isnull=True) if user is None else Q(assigned_counselor=user),
    )
    by_status = leads.order_by().values('status', 'status__name', 'status__color').annotate(
        count=Count('id'),
    ).order_by('-count', 'status__name')

    changes = []
    if user is not None:
        history = EnrollmentHistory.objects.filter(
            Q(before__agent_id=user.pk) | Q(after__agent_id=user.pk),
            action=EnrollmentHistory.Action.CHANGE_AGENT,
        )
        history = scope.in_period(history, 'created_at').select_related(
            'enrollment__lead', 'enrollment__student', 'enrollment__course', 'performed_by',
        ).order_by('-created_at', '-id')[:LIST_LIMIT]
        changes = [{
            'id': h.id,
            'created_at': h.created_at.isoformat(),
            'enrollment': h.enrollment_id,
            'lead': h.enrollment.lead_id,
            'name': _person(h.enrollment),
            'course_name': h.enrollment.course.name,
            'from_name': h.before.get('agent'),
            'to_name': h.after.get('agent'),
            'gained': h.after.get('agent_id') == user.pk,
            'reason': h.reason,
            'by_name': h.performed_by.name,
        } for h in history]

    return {
        'date_range': scope.json(),
        'agent': _agent_json(user),
        'monthly_target': (
            _money(user.monthly_enrollment_target)
            if user is not None and user.monthly_enrollment_target else None
        ),
        'figures': _row(figures, _target(user, scope)),
        'sales': [_sale_json(e) for e in sales],
        'pending': [_sale_json(e) for e in pending],
        'refunds': [{
            'id': r.id,
            'created_at': r.created_at.isoformat(),
            'amount': _money(r.amount),
            'reason': r.reason,
            'recorded_by_name': r.created_by.name if r.created_by_id else None,
            'enrollment': r.enrollment_id,
            'lead': r.enrollment.lead_id,
            'name': _person(r.enrollment),
            'course_name': r.enrollment.course.name,
        } for r in refunds],
        'leads_by_status': [{
            'status': row['status'],
            'name': row['status__name'] or 'No status',
            'color': row['status__color'],
            'count': row['count'],
        } for row in by_status],
        'agent_changes': changes,
        'trend': _trend(scope, agents=ids),
    }


def hide_money(data):
    """Blank every money figure, for users without lead.view_payment."""
    for row in [data.get('totals'), data.get('figures'), *data.get('results', [])]:
        if isinstance(row, dict):
            for key in MONEY_KEYS:
                if key in row:
                    row[key] = None
    for part in ('sales', 'pending', 'refunds'):
        for row in data.get(part, []):
            for key in LIST_MONEY_KEYS:
                if key in row:
                    row[key] = None
    for row in (data.get('trend') or {}).get('results', []):
        for key in TREND_MONEY_KEYS:
            row[key] = None
    if 'monthly_target' in data:
        data['monthly_target'] = None
    return data
