"""Asking for a payment to be corrected (apps.lead.payment_changes).

A payment is never edited directly. Someone with lead.change_payment asks for
a correction, with a reason; someone else with lead.approve_paymentchangerequest
approves or rejects it. The request keeps only the fields that really change
(`changes`) and the payment's values when it was asked (`snapshot`), so an
approval can tell whether the payment moved on since (Outdated).

Approving applies the change in one transaction, rechecks the amount, and
cancels and reissues the receipt when the amount or date changes. Nobody can
approve or reject their own request. Voiding or deleting a payment makes its
waiting request Outdated.
"""
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.db.models import OuterRef, Prefetch, Subquery
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.global_config.permissions import can
from apps.lead.models import Payment, PaymentAccount, PaymentChangeRequest, EnrollmentHistory
from apps.lead.services import (
    ActionRefused, _lock, payment_date_refusal, payment_refusal,
)

Status = PaymentChangeRequest.Status
APPROVE = 'lead.approve_paymentchangerequest'
WITHDRAWN_REASON = 'Withdrawn by the requester.'


def _reference(payment):
    return (payment.transaction_reference or '').strip()


def _notes(payment):
    return (payment.notes or '').strip()


def _amount(value):
    return str(Decimal(value).quantize(Decimal('0.01')))


def _iso(value):
    return value.astimezone(dt_timezone.utc).isoformat()


def snapshot_of(payment):
    """The payment's five correctable fields and status, in a stable JSON form."""
    return {
        'amount': str(payment.amount),
        'payment_date': _iso(payment.payment_date),
        'account': payment.account_id,
        'transaction_reference': _reference(payment),
        'notes': _notes(payment),
        'status': payment.status,
    }


def pending_change_id(payment):
    """Id of the payment's waiting correction request, or None."""
    return PaymentChangeRequest.objects.filter(
        payment=payment, status=PaymentChangeRequest.Status.PENDING,
    ).order_by('id').values_list('id', flat=True).first()


def pending_change_of(payment):
    """Id of the waiting request, using the queryset annotation when present."""
    if hasattr(payment, 'pending_change_id'):
        return payment.pending_change_id
    return pending_change_id(payment)


def with_pending_change(queryset):
    """Annotate each payment with its waiting request id and who asked (no query per row)."""
    waiting = PaymentChangeRequest.objects.filter(
        payment=OuterRef('pk'), status=PaymentChangeRequest.Status.PENDING,
    ).order_by('id')
    return queryset.annotate(
        pending_change_id=Subquery(waiting.values('id')[:1]),
        pending_change_by_id=Subquery(waiting.values('requested_by_id')[:1]),
    )


def pending_change_by_of(payment):
    """Id of the user who asked for the waiting correction, or None."""
    if hasattr(payment, 'pending_change_by_id'):
        return payment.pending_change_by_id
    waiting = PaymentChangeRequest.objects.filter(
        payment=payment, status=PaymentChangeRequest.Status.PENDING,
    ).order_by('id').values_list('requested_by_id', flat=True).first()
    return waiting


def prefetch_changes(queryset):
    """Load every payment's change requests once, for the per-row correction fields."""
    return queryset.prefetch_related(Prefetch(
        'change_requests',
        queryset=PaymentChangeRequest.objects.select_related(
            'requested_by', 'decided_by',
        ).order_by('-created_at', '-id'),
        to_attr='all_changes',
    ))


def _changes_of(payment):
    changes = getattr(payment, 'all_changes', None)
    if changes is None:
        changes = list(payment.change_requests.select_related(
            'requested_by', 'decided_by',
        ).order_by('-created_at', '-id'))
    return changes


def _change_summary(change):
    return {
        'id': change.id,
        'changes': change.changes,
        'snapshot': change.snapshot,
        'reason': change.reason,
        'status': change.status,
        'requested_by': change.requested_by_id,
        'requested_by_name': change.requested_by.name if change.requested_by_id else None,
        'decided_by': change.decided_by_id,
        'decided_by_name': change.decided_by.name if change.decided_by_id else None,
        'decided_at': change.decided_at.isoformat() if change.decided_at else None,
        'reject_reason': change.reject_reason,
        'created_at': change.created_at.isoformat() if change.created_at else None,
    }


def latest_correction_of(payment):
    """The newest approved correction on this payment, or None (no query when prefetched)."""
    approved = [c for c in _changes_of(payment) if c.status == Status.APPROVED]
    if not approved:
        return None
    return _change_summary(max(
        approved, key=lambda c: (c.decided_at or c.created_at, c.id),
    ))


def my_rejected_change_of(payment, user):
    """The requester's newest rejected request on this payment, for its reason."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    rejected = [
        c for c in _changes_of(payment)
        if c.status == Status.REJECTED and c.requested_by_id == user.pk
        and c.reject_reason != WITHDRAWN_REASON
    ]
    if not rejected:
        return None
    return _change_summary(max(rejected, key=lambda c: (c.decided_at or c.created_at, c.id)))


_UNCHANGED = object()
def _check_amount(payment, current, value):
    """The new amount, or why it can't be taken, or _UNCHANGED."""
    if value is None:
        return _UNCHANGED, 'Give the amount.'
    if Decimal(value) == Decimal(current):
        return _UNCHANGED, None
    if value <= 0:
        return _UNCHANGED, 'Amount must be more than 0.'
    enrollment = _lock(payment.enrollment)
    refusal = payment_refusal(enrollment, value, leave_out=payment)
    if refusal:
        return _UNCHANGED, refusal
    return _amount(value), None


def _check_payment_date(payment, current, value):
    """The new date, or why it can't be used, or _UNCHANGED."""
    if value is None:
        return _UNCHANGED, 'Give the payment date.'
    if value == current:
        return _UNCHANGED, None
    refusal = payment_date_refusal(value)
    if refusal:
        return _UNCHANGED, refusal
    return _iso(value), None


def _check_account(payment, current, account):
    """The new account id, or why it can't be used, or _UNCHANGED."""
    account_id = account.pk if account is not None else None
    if account_id == current:
        return _UNCHANGED, None
    if account is None or not account.is_active:
        return _UNCHANGED, 'Pick an active payment account.'
    return account_id, None


def _check_text(payment, current, value):
    """The trimmed new text, or _UNCHANGED."""
    value = (value or '').strip()
    if value == current:
        return _UNCHANGED, None
    return value, None


CHECKS = {
    'amount': _check_amount,
    'payment_date': _check_payment_date,
    'account': _check_account,
    'transaction_reference': _check_text,
    'notes': _check_text,
}
def _changes(payment, proposed):
    """Only the fields whose value really changes, checked like a new payment."""
    current = {
        'amount': payment.amount,
        'payment_date': payment.payment_date,
        'account': payment.account_id,
        'transaction_reference': _reference(payment),
        'notes': _notes(payment),
    }
    changes = {}
    errors = {}
    for field, value in proposed.items():
        changed, error = CHECKS[field](payment, current[field], value)
        if error:
            errors[field] = [error]
        elif changed is not _UNCHANGED:
            changes[field] = changed
    if errors:
        raise ValidationError(errors)
    return changes


_UNSET = object()

@transaction.atomic
def ask(
    payment, *, actor, reason, amount=_UNSET, payment_date=_UNSET, account=_UNSET,
    transaction_reference=_UNSET, notes=_UNSET,
):
    """Ask for `payment` to be corrected. Never applies the change itself.

    Any field left out stays as it is on the payment.
    """
    payment = _lock(payment)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ActionRefused(
            f'A {payment.get_status_display().lower()} payment can’t be corrected.'
        )
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason for the correction.')
    if PaymentChangeRequest.objects.filter(
        payment=payment, status=PaymentChangeRequest.Status.PENDING,
    ).exists():
        raise ActionRefused(
            'A correction for this payment is already waiting. Approve or reject it first.'
        )
    given = {
        'amount': amount,
        'payment_date': payment_date,
        'account': account,
        'transaction_reference': transaction_reference,
        'notes': notes,
    }
    proposed = {
        field: value for field, value in given.items() if value is not _UNSET
    }
    changes = _changes(payment, proposed)
    if not changes:
        raise ActionRefused('Nothing changed. Change at least one field to ask for a correction.')
    return PaymentChangeRequest.objects.create(
        enrollment=payment.enrollment,
        payment=payment,
        changes=changes,
        snapshot=snapshot_of(payment),
        reason=reason,
        requested_by=actor,
    )


# ---------------------------------------------------------------- deciding


def _lock_change(change):
    """Re-read the request with a lock, so two decisions can't both run."""
    return PaymentChangeRequest.objects.select_for_update(of=('self',)).select_related(
        'enrollment', 'requested_by', 'decided_by',
    ).get(pk=change.pk)


def _ensure_pending(change):
    if change.status != Status.PENDING:
        raise ActionRefused(
            f'This correction was already {change.get_status_display().lower()}.'
        )


def can_decide(change, actor):
    """Only someone else with the approve right can decide this request."""
    if not can(actor, APPROVE):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    if change.requested_by_id is not None and actor.pk == change.requested_by_id:
        raise PermissionDenied('You can’t approve or reject your own payment correction.')


def _mark_outdated(change):
    change.status = Status.OUTDATED
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_at'])


def outdate_waiting_for_payment(payment_id):
    """A payment changed, was voided or was deleted: its waiting request is Outdated."""
    PaymentChangeRequest.objects.filter(
        payment_id=payment_id, status=Status.PENDING,
    ).update(status=Status.OUTDATED, decided_at=timezone.now())


def _payment_value(payment, field, account_name=None):
    if field == 'amount':
        return _amount(payment.amount)
    if field == 'payment_date':
        return _iso(payment.payment_date)
    if field == 'account':
        return account_name if account_name is not None else (payment.account_name or '')
    if field == 'transaction_reference':
        return _reference(payment)
    if field == 'notes':
        return _notes(payment)
    return None


def _apply(change, payment, actor):
    """Apply the changes to a locked payment and record the history row."""
    enrollment = _lock(payment.enrollment)
    changes = dict(change.changes or {})
    old_values = {
        field: _payment_value(payment, field)
        for field in changes
    }

    update_fields = []
    new_account_name = None
    if 'amount' in changes:
        amount = Decimal(str(changes['amount']))
        refusal = payment_refusal(enrollment, amount, leave_out=payment)
        if refusal:
            raise ActionRefused(refusal)
        payment.amount = amount
        update_fields.append('amount')
    if 'payment_date' in changes:
        when = parse_datetime(changes['payment_date'])
        if when is None:
            raise ActionRefused('The new payment date is not valid.')
        payment.payment_date = when
        update_fields.append('payment_date')
    if 'account' in changes:
        account_id = changes['account']
        if account_id is None:
            account = None
        else:
            account = PaymentAccount.objects.filter(
                pk=account_id, is_active=True,
            ).first()
            if account is None:
                raise ActionRefused('Pick an active payment account.')
            new_account_name = account.name
        payment.account = account
        update_fields.append('account')
    if 'transaction_reference' in changes:
        payment.transaction_reference = changes['transaction_reference']
        update_fields.append('transaction_reference')
    if 'notes' in changes:
        payment.notes = changes['notes']
        update_fields.append('notes')

    if update_fields:
        payment.save(update_fields=update_fields)

    new_values = {
        field: _payment_value(payment, field, new_account_name if field == 'account' else None)
        for field in changes
    }
    if 'account' in changes and changes['account'] is None:
        new_values['account'] = ''

    requester_name = change.requested_by.name if change.requested_by_id else None
    before = {'payment': payment.id, 'requested_by': requester_name, **old_values}
    after = {'payment': payment.id, 'approved_by': actor.name if actor else None, **new_values}

    # The receipt is a snapshot: if what it shows changed (amount or date),
    # cancel it and issue a new one. Reference or notes alone keep it.
    if payment.status == Payment.Status.SUCCESSFUL and (
        'amount' in changes or 'payment_date' in changes
    ):
        from apps.invoices.services import cancel_invoice
        from apps.lead.services import issue_receipt

        reason = f'Payment corrected: {change.reason}'
        for receipt in payment.invoices.filter(status='active'):
            cancel_invoice(receipt, reason=reason, user=actor)
        issue_receipt(payment, user=actor)

    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=change.reason,
        performed_by=actor,
        before=before,
        after=after,
    )

    change.status = Status.APPROVED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


def approve(change, *, actor):
    """Apply a waiting correction, or mark it Outdated if the payment moved on.

    The request and payment are locked in one transaction; if anything fails,
    nothing changes. When the payment changed, voided or was deleted after the
    request was made, the request is saved as Outdated and the refusal raised
    after that save commits (so the Outdated status stays).
    """
    outdated_message = None
    with transaction.atomic():
        change = _lock_change(change)
        _ensure_pending(change)
        can_decide(change, actor)

        payment = None
        if change.payment_id:
            payment = Payment.objects.select_for_update(of=('self',)).select_related(
                'account', 'enrollment',
            ).filter(pk=change.payment_id).first()
        if payment is None:
            _mark_outdated(change)
            outdated_message = (
                'The payment was deleted after this correction was asked. '
                'The request is now outdated.'
            )
        elif snapshot_of(payment) != change.snapshot:
            _mark_outdated(change)
            outdated_message = (
                'The payment changed after this correction was asked. '
                'The request is now outdated; ask for a new correction.'
            )
        else:
            _apply(change, payment, actor)

    if outdated_message:
        raise ActionRefused(outdated_message)
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    change = _lock_change(change)
    _ensure_pending(change)
    can_decide(change, actor)
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason for rejecting the correction.')
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    return change


@transaction.atomic
def withdraw(change, *, actor):
    """The requester can take back their own waiting request."""
    change = _lock_change(change)
    if change.requested_by_id is None or actor.pk != change.requested_by_id:
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    _ensure_pending(change)
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = WITHDRAWN_REASON
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    return change
