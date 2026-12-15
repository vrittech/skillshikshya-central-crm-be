"""A batch laid out like the team's batch sheet.

One row per student sitting in the batch: phone, email, the fee, the one-time
(standard) and additional discounts, what is paid and what is left, a paid
status, address, how they study (office, online or hybrid), and the newest
note from a call to them with its day.

Students whose fees are on another batch (they moved or came back from an
earlier batch) are listed apart, like the sheet's "Batch Repeat" rows; the
totals count this batch's own students only. Money shows only to people who
can see payments.
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum

PAID_STATUSES = [
    ('full', 'Full Paid'),
    ('above_half', 'Above Half'),
    ('half', 'Half Paid'),
    ('below_half', 'Below Half'),
    ('unpaid', 'Not Paid'),
]
LABELS = dict(PAID_STATUSES)


def paid_status(paid, left):
    """Full Paid with nothing left; else how much of the fee to pay is in."""
    if left <= 0:
        return 'full'
    if paid <= 0:
        return 'unpaid'
    share = paid / (paid + left)
    if share > Decimal('0.5'):
        return 'above_half'
    if share == Decimal('0.5'):
        return 'half'
    return 'below_half'


def study_mode(lead):
    """Office, Online or Hybrid, from the lead's preferred learning mode, however it was written."""
    raw = str((lead.custom_data or {}).get('preferred_learning_mode') or '').lower()
    if 'hybrid' in raw:
        return 'Hybrid'
    if 'online' in raw:
        return 'Online'
    if 'office' in raw or 'physical' in raw:
        return 'Office'
    return ''


def _money(enrollments):
    """{enrollment id: (paid, left)}: paid net of refunds, left never below 0."""
    from apps.lead.models import Payment

    paid = dict(
        Payment.objects.filter(enrollment__in=enrollments, status='successful')
        .values('enrollment').annotate(total=Sum('amount')).values_list('enrollment', 'total')
    )
    out = {}
    for e in enrollments:
        got = Decimal(paid.get(e.id) or 0) - e.refunds_total
        out[e.id] = (got, max(e.remaining_amount, Decimal('0')))
    return out


def _last_notes(lead_ids):
    """{lead id: the newest call with a note}."""
    from apps.lead.models import LeadCall

    newest = {}
    calls = (
        LeadCall._base_manager.filter(lead_id__in=lead_ids).exclude(notes__isnull=True).exclude(notes='')
        .select_related('created_by').order_by('lead_id', '-call_timestamp', '-id')
    )
    for call in calls:
        newest.setdefault(call.lead_id, call)
    return newest


def batch_sheet(batch, *, sees_money):
    from apps.lead.models import Enrollment
    from apps.lead.services import batch_students

    who = batch_students(batch)
    rows_in = who['seated'] + who['paused']
    enrollments = {
        e.id: e for e in Enrollment.objects.filter(pk__in=[r['enrollment'] for r in rows_in])
        .select_related('lead', 'student').prefetch_related('adjustments')
    }
    money = _money(list(enrollments.values())) if sees_money else {}
    notes = _last_notes({e.lead_id for e in enrollments.values()})

    def row(r, *, paused):
        e = enrollments[r['enrollment']]
        student, lead = e.student, e.lead
        call = notes.get(e.lead_id)
        out = {
            'enrollment': e.id,
            'lead': e.lead_id,
            'student': e.student_id,
            'student_id': student.student_id if student else None,
            'name': r['name'],
            'phone': (student.phone if student else None) or lead.phone,
            'email': (student.email if student else None) or lead.email,
            'address': (student.address if student else None) or lead.address,
            'mode': study_mode(lead),
            'status': e.status,
            'paused': paused,
            'shift_name': r.get('shift_name'),
            'how': r['how'],
            'from_batch_name': r.get('from_batch_name'),
            'money_batch_name': r.get('money_batch_name'),
            'note': call.notes if call else '',
            'note_at': call.call_timestamp.isoformat() if call else None,
            'note_by': (call.created_by.name if call.created_by_id else call.caller) if call else '',
        }
        if sees_money:
            paid, left = money[e.id]
            state = paid_status(paid, left)
            out.update({
                'listed_fee': str(e.listed_fee),
                'standard_discount': str(e.standard_discount),
                'additional_discount': str(e.additional_discount),
                'to_pay': str(e.agreed_amount),
                'paid': str(paid),
                'left': str(left),
                'paid_status': state,
                'paid_status_display': LABELS[state],
            })
        return out

    own, repeat = [], []
    for r in who['seated']:
        (repeat if r['moved_in'] else own).append(row(r, paused=False))
    paused = [row(r, paused=True) for r in who['paused']]

    totals = {'count': len(own)}
    if sees_money:
        totals.update({
            'paid': str(sum((Decimal(r['paid']) for r in own), Decimal('0'))),
            'left': str(sum((Decimal(r['left']) for r in own), Decimal('0'))),
            'by_status': {key: sum(1 for r in own if r['paid_status'] == key) for key, _ in PAID_STATUSES},
        })
    return {
        'batch': batch.pk,
        'sees_money': sees_money,
        'paid_statuses': [{'value': k, 'label': v} for k, v in PAID_STATUSES],
        'totals': totals,
        'students': own,
        'repeat': repeat,
        'paused': paused,
    }
