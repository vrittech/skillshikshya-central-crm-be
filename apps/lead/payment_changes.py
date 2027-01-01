"""Asking for a payment to be corrected (apps.lead.payment_changes).

A payment is never edited directly. Someone with lead.change_payment asks for
a correction, with a reason; someone else with lead.approve_paymentchangerequest
approves or rejects it. The request keeps only the fields that really change
(`changes`) and the payment's values when it was asked (`snapshot`), so an
approval can tell whether the payment moved on since (Outdated).

This module holds the ask half; approve/reject are added with the inbox.
"""
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.db import transaction
from django.db.models import OuterRef, Subquery
from rest_framework.exceptions import ValidationError

from apps.lead.models import Payment, PaymentChangeRequest
from apps.lead.services import (
    ActionRefused, _lock, payment_date_refusal, payment_refusal,
)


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
    """Annotate each payment with its waiting request id (no query per row)."""
    waiting = PaymentChangeRequest.objects.filter(
        payment=OuterRef('pk'), status=PaymentChangeRequest.Status.PENDING,
    ).order_by('id')
    return queryset.annotate(pending_change_id=Subquery(waiting.values('id')[:1]))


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
