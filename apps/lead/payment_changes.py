"""Correcting a payment that was typed in wrong.

A payment is never edited directly. Someone with lead.change_payment asks for
a correction, with a reason, and someone else with
lead.approve_paymentchangerequest approves or rejects it:

- It always takes two people. Unlike a sign-in email change, asking never
  applies at once, and nobody decides their own request: not someone who holds
  both rights, and not the super admin. The person who asked can withdraw it.
- A payment has at most one request waiting, and only a pending or successful
  payment can be corrected.
- Approving changes the payment, its receipt and the enrollment's history in
  one transaction. The amount is checked again then, since other payments may
  have come in.
- When the payment itself changed since the request (moved to another account,
  confirmed, voided, deleted), the request is Outdated and is never applied.

Locks are taken payment, enrollment, request, in the order void_payment takes
them, so two actions on one payment wait for each other. Cancelling an
enrollment with its payments locks the enrollment first: at the very same
moment the database may stop one of the two, which then changes nothing.
"""
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.global_config.permissions import can
from apps.lead import services
from apps.lead.models import EnrollmentHistory, Payment, PaymentAccount, PaymentChangeRequest
from apps.lead.services import ActionRefused

Status = PaymentChangeRequest.Status
APPROVE = 'lead.approve_paymentchangerequest'
CORRECTABLE = (Payment.Status.PENDING, Payment.Status.SUCCESSFUL)
CENT = Decimal('0.01')

# The fields that can be corrected: {model field: its name in the history and on screen}.
FIELDS = {
    'amount': 'amount',
    'payment_date': 'date',
    'account': 'account',
    'transaction_reference': 'reference',
    'notes': 'notes',
}
# Changing one of these makes a new receipt. Account and reference are printed on it
# too, but are read from the payment each time, so the same receipt shows them corrected.
ON_RECEIPT = ('amount', 'payment_date')


# ---------------------------------------------------------------- values as JSON


def _json(field, value):
    """One value the way it is kept in `changes` and `snapshot`, so equal values compare equal."""
    if field == 'amount':
        return str(Decimal(value).quantize(CENT))
    if field == 'payment_date':
        return value.astimezone(dt_timezone.utc).isoformat()
    if field == 'account':
        return value.pk if value is not None else None
    return (value or '').strip()


def snapshot_of(payment):
    """The payment's fields now. account_name is only for showing."""
    return {
        **{field: _json(field, getattr(payment, field)) for field in FIELDS},
        'status': payment.status,
        'account_name': payment.account_name,
    }


def _changed_since(change, payment):
    now = snapshot_of(payment)
    return any(change.snapshot.get(key) != now[key] for key in (*FIELDS, 'status'))


def rows_of(change):
    """[{field, before, after}] of each changed field; accounts by name."""
    def shown(values, field):
        return values.get('account_name') if field == 'account' else values.get(field)

    return [
        {'field': FIELDS[field], 'before': shown(change.snapshot, field) or '', 'after': shown(change.changes, field) or ''}
        for field in FIELDS if field in change.changes
    ]


# ---------------------------------------------------------------- checks


def _refusals(payment, enrollment, changes):
    """{field: why} for the new values that can't be saved on the payment now.

    Used when asking and again when approving. Fields that aren't changing are
    not checked, so a wrong reference can be fixed on any payment.
    """
    refusals = {}
    if 'amount' in changes:
        amount = Decimal(changes['amount'])
        why = services.payment_refusal(enrollment, amount, leave_out=payment)
        if why is None and payment.status == Payment.Status.SUCCESSFUL:
            # The same rule as voiding: refunds can't be more than what was paid.
            paid_after = enrollment.total_paid - payment.amount + amount
            if paid_after < enrollment.refunds_total:
                why = (
                    f'The refunds ({services._npr(enrollment.refunds_total)}) would be more than what was paid. '
                    'Check the amount.'
                )
        if why:
            refusals['amount'] = why
    if 'payment_date' in changes:
        why = services.payment_date_refusal(parse_datetime(changes['payment_date']))
        if why:
            refusals['payment_date'] = why
    if 'account' in changes and not PaymentAccount.objects.filter(pk=changes['account'], is_active=True).exists():
        refusals['account'] = 'This account is switched off or removed. Pick another.'
    return refusals


def _check_can_decide(actor, change):
    if not can(actor, APPROVE):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('You asked for this correction, so someone else has to decide it.')


# ---------------------------------------------------------------- ask


@transaction.atomic
def ask(payment, *, values, reason, actor):
    """Ask to correct the payment. `values`: {field: new value}; the ones equal to now are dropped."""
    payment = services._lock(payment)
    if payment.status not in CORRECTABLE:
        raise ActionRefused(f'A {payment.get_status_display().lower()} payment can’t be corrected.')
    if payment.change_requests.filter(status=Status.PENDING).exists():
        raise ActionRefused('A correction of this payment is already waiting.')
    snapshot = snapshot_of(payment)
    changes = {}
    for field in FIELDS:
        if field in values:
            new = _json(field, values[field])
            if new != snapshot[field]:
                changes[field] = new
    if not changes:
        raise ActionRefused('Nothing was changed. Change at least one field.')
    refusals = _refusals(payment, services._lock(payment.enrollment), changes)
    if refusals:
        raise ValidationError({field: [why] for field, why in refusals.items()})
    if 'account' in changes:
        changes['account_name'] = values['account'].name
    return PaymentChangeRequest.objects.create(
        enrollment_id=payment.enrollment_id, payment=payment, changes=changes, snapshot=snapshot,
        reason=reason.strip(), requested_by=actor,
    )


# ---------------------------------------------------------------- decide


def _lock_waiting(change):
    change = PaymentChangeRequest.objects.select_for_update(of=('self',)).get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ActionRefused(f'This correction was already {change.get_status_display().lower()}.')
    return change


def _close(change, status, *, actor=None, reject_reason=''):
    change.status = status
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reject_reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])


def approve(change, *, actor):
    """Apply the correction, or refuse and change nothing on the payment.

    An outdated request is saved as Outdated and then refused. The error is
    raised after the transaction, or it would undo the new status too.
    """
    with transaction.atomic():
        change = _approve(change, actor)
    if change.status == Status.OUTDATED:
        raise ActionRefused(
            'The payment was changed after this correction was asked for, so it was not applied. '
            'It is marked Outdated: ask again if it is still needed.'
        )
    return change


def _approve(change, actor):
    payment = Payment.objects.select_for_update().filter(pk=change.payment_id).first()
    enrollment = services._lock(payment.enrollment) if payment else None
    change = _lock_waiting(change)
    _check_can_decide(actor, change)
    if payment is None or _changed_since(change, payment):
        _close(change, Status.OUTDATED)
        return change
    refusals = _refusals(payment, enrollment, change.changes)
    if refusals:
        raise ActionRefused(' '.join(refusals.values()))
    _close(change, Status.APPROVED, actor=actor)
    _apply(change, payment, actor)
    return change


def _apply(change, payment, actor):
    from apps.invoices.services import cancel_invoice

    changes = change.changes
    for field in FIELDS:
        if field not in changes:
            continue
        if field == 'account':
            payment.account_id = changes['account']
        elif field == 'amount':
            payment.amount = Decimal(changes['amount'])
        elif field == 'payment_date':
            payment.payment_date = parse_datetime(changes['payment_date'])
        else:
            setattr(payment, field, changes[field])
    payment.save(update_fields=[field for field in FIELDS if field in changes])

    rows = rows_of(change)
    asked_by = change.requested_by.name if change.requested_by else 'a removed user'
    about = {'payment': payment.pk, 'amount': change.snapshot['amount']}
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=f'{change.reason} (Asked by {asked_by}, approved by {actor.name}.)',
        performed_by=actor,
        before={**about, **{row['field']: row['before'] for row in rows}},
        after={**about, **{row['field']: row['after'] for row in rows}},
    )
    if any(field in changes for field in ON_RECEIPT):
        receipts = list(payment.invoices.filter(status='active'))
        for receipt in receipts:
            cancel_invoice(receipt, reason=f'Payment corrected: {change.reason}', user=actor)
        # None active: a pending payment has no receipt yet, and one cancelled by hand stays cancelled.
        if receipts:
            services.reissue_receipt(payment, user=actor)


@transaction.atomic
def reject(change, *, reason, actor):
    change = _lock_waiting(change)
    _check_can_decide(actor, change)
    _close(change, Status.REJECTED, actor=actor, reject_reason=reason.strip())
    return change


@transaction.atomic
def withdraw(change, *, actor):
    """Take back your own request while it waits."""
    change = _lock_waiting(change)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw a correction.')
    _close(change, Status.WITHDRAWN, actor=actor)
    return change


def outdate(payment):
    """The payment is being voided or deleted: a request waiting on it can't apply any more.

    Call inside the transaction that locked the payment.
    """
    PaymentChangeRequest._base_manager.filter(payment_id=payment.pk, status=Status.PENDING).update(
        status=Status.OUTDATED, decided_at=timezone.now(),
    )
