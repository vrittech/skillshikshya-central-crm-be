"""Correcting a payment: one person asks, another one approves.

A wrong amount, date, account, reference or note is fixed on the payment
itself, so the student keeps one payment. Every correction is kept as a
PaymentChangeRequest:

- Asking needs lead.change_payment and a reason. Nothing changes yet.
- Deciding needs lead.approve_paymentchangerequest, and is never done by the
  person who asked, not even the super admin. They can cancel it instead.
- One request waits at a time. It keeps a snapshot of the payment; if the
  payment is changed, voided or deleted meanwhile, the request is Outdated.

Applying one saves the payment, cancels the old receipt for a new one when
the amount or date changed, and adds "Payment corrected" to the enrollment's
history, all in one transaction.
"""
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.lead.models import (
    EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount, PaymentChangeRequest,
)
from apps.lead.services import ActionRefused, _lock, _npr, payment_refusal, reissue_receipt

APPROVE = 'lead.approve_paymentchangerequest'
Status = PaymentChangeRequest.Status
FIELDS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Notes',
}
# The receipt keeps these two. It reads the account and reference from the payment.
ON_RECEIPT = {'amount', 'payment_date'}


# ---------------------------------------------------------------- values


def _stored(field, value):
    """A field's value as it is kept in the request's JSON. Blank is None."""
    if value in (None, ''):
        return None
    if field == 'amount':
        return f'{value:.2f}'
    if field == 'payment_date':
        return value.astimezone(dt_timezone.utc).isoformat()
    if field == 'account':
        return value.pk
    return value.strip() or None


def _snapshot(payment):
    """The payment as it is now, to compare with when the request is approved."""
    values = {field: _stored(field, getattr(payment, field)) for field in FIELDS}
    return {**values, 'account_name': payment.account_name, 'status': payment.status}


def _is_outdated(change, payment):
    """The payment is gone, or no longer as it was when the change was asked for."""
    if payment is None:
        return True
    now = _snapshot(payment)
    return any(now[key] != value for key, value in change.snapshot.items() if key != 'account_name')


def _shown(field, values):
    """A stored value as staff read it."""
    value = values.get(field)
    if value is None:
        return '–'
    if field == 'amount':
        return _npr(Decimal(value))
    if field == 'payment_date':
        return timezone.localtime(parse_datetime(value)).strftime('%-d %b %Y, %-I:%M %p')
    if field == 'account':
        return values['account_name']
    return value


def diff(change):
    """What changes, for the screens: [{'label', 'before', 'after'}]."""
    return [
        {'label': label, 'before': _shown(field, change.snapshot), 'after': _shown(field, change.changes)}
        for field, label in FIELDS.items() if field in change.changes
    ]


def summary(change):
    """The same in one line: "Amount: NPR 5,000 → NPR 15,000; Reference: – → TX-1"."""
    return '; '.join(f"{row['label']}: {row['before']} → {row['after']}" for row in diff(change))


# ---------------------------------------------------------------- checks


def _check(payment, changes):
    """Refuse changes the payment can't take as it is now. Run when asked and again when approved."""
    online = payment.payment_method == Payment.Method.FONEPAY or OnlinePayment.objects.filter(payment=payment).exists()
    if online and ({'amount', 'account'} & set(changes)):
        raise ActionRefused('This payment was made online (Fonepay): its amount and account can’t change.')
    if 'account' in changes and not PaymentAccount.objects.filter(pk=changes['account'], is_active=True).exists():
        raise ValidationError({'account': ['Pick an account in use.']})
    if 'amount' in changes:
        enrollment = _lock(payment.enrollment)
        amount = Decimal(changes['amount'])
        refusal = payment_refusal(enrollment, amount, leave_out=payment)
        if refusal:
            raise ValidationError({'amount': [refusal]})
        if (
            payment.status == Payment.Status.SUCCESSFUL
            and enrollment.total_paid - payment.amount + amount < enrollment.refunds_total
        ):
            raise ValidationError({'amount': [
                f'The refunds ({_npr(enrollment.refunds_total)}) would be more than what was paid.',
            ]})


def _close(change, status, *, actor=None, reject_reason=''):
    change.status = status
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reject_reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])


def _waiting(change):
    """The request, locked, so two people can't decide it at once.

    Only its own row: locking the enrollment here too could deadlock with a void.
    """
    change = PaymentChangeRequest.objects.select_for_update(of=('self',)).get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ActionRefused(f'This correction was already {change.get_status_display().lower()}.')
    return change


def _not_own(change, actor):
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('You asked for this correction, so someone else has to approve or reject it.')


# ---------------------------------------------------------------- actions


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for a correction. `data` holds the fields sent; the ones that differ are kept."""
    payment = _lock(payment)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ActionRefused(f"A {payment.get_status_display().lower()} payment can't be corrected.")
    if payment.change_requests.filter(status=Status.PENDING).exists():
        raise ActionRefused('A correction of this payment is already waiting for approval.')
    snapshot = _snapshot(payment)
    changes = {
        field: _stored(field, value) for field, value in data.items() if _stored(field, value) != snapshot[field]
    }
    if not changes:
        raise ActionRefused('Nothing changed. Change a value first.')
    if 'account' in changes:
        changes['account_name'] = data['account'].name
    _check(payment, changes)
    change = PaymentChangeRequest.objects.create(
        enrollment=payment.enrollment, payment=payment, snapshot=snapshot, changes=changes,
        reason=reason, requested_by=actor,
    )
    transaction.on_commit(lambda: _tell_approvers(change))
    return change


def approve(change, *, actor):
    """Apply a waiting request, or mark it Outdated when the payment changed meanwhile."""
    _not_own(change, actor)
    with transaction.atomic():
        # The payment first, then the request: void and delete lock them in this order too.
        payment = Payment.objects.select_for_update().filter(pk=change.payment_id).first()
        change = _waiting(change)
        outdated = _is_outdated(change, payment)
        if outdated:
            _close(change, Status.OUTDATED)
        else:
            _check(payment, change.changes)
            _apply(change, payment, actor)
            transaction.on_commit(lambda: _tell_requester(change))
    # Raised outside the transaction: an error inside would also undo "Outdated".
    if outdated:
        raise ActionRefused('The payment changed after this was asked, so the request is now outdated. Ask again.')
    return change


def _apply(change, payment, actor):
    from apps.invoices.services import cancel_invoice

    new = change.changes
    if 'amount' in new:
        payment.amount = Decimal(new['amount'])
    if 'payment_date' in new:
        payment.payment_date = parse_datetime(new['payment_date'])
    if 'account' in new:
        payment.account_id = new['account']
    if 'transaction_reference' in new:
        payment.transaction_reference = new['transaction_reference']
    if 'notes' in new:
        payment.notes = new['notes']
    changed = [field for field in FIELDS if field in new]
    payment.save(update_fields=changed)
    _close(change, Status.APPROVED, actor=actor)

    asked_by = change.requested_by.name if change.requested_by else 'a deleted user'
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=f'{summary(change)}. Reason: {change.reason} (asked by {asked_by}, approved by {actor.name})',
        performed_by=actor,
        before={'payment': payment.pk, **{field: change.snapshot[field] for field in changed}},
        after={
            'payment': payment.pk, **{field: new[field] for field in changed},
            'asked_by': asked_by, 'approved_by': actor.name,
        },
    )
    if ON_RECEIPT & set(changed):
        receipts = list(payment.invoices.filter(status='active'))
        for receipt in receipts:
            cancel_invoice(receipt, reason=f'Payment corrected: {change.reason}', user=actor)
        if receipts:
            reissue_receipt(payment, user=actor)


@transaction.atomic
def reject(change, *, reason, actor):
    _not_own(change, actor)
    change = _waiting(change)
    _close(change, Status.REJECTED, actor=actor, reject_reason=reason)
    transaction.on_commit(lambda: _tell_requester(change))
    return change


@transaction.atomic
def cancel(change, *, actor):
    """Withdraw a waiting request: only the person who asked."""
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    change = _waiting(change)
    _close(change, Status.CANCELLED, actor=actor)
    return change


def outdate_waiting(payment):
    """Void and delete call this: a request on a payment that no longer counts is Outdated."""
    PaymentChangeRequest._base_manager.filter(payment=payment, status=Status.PENDING).update(
        status=Status.OUTDATED, decided_at=timezone.now(),
    )


# ---------------------------------------------------------------- notices


def _tell_approvers(change):
    """A bell notice to everyone who can approve it and open its workspace."""
    from apps.workspace.access import can_open_q

    app_label, codename = APPROVE.split('.')
    right = {'content_type__app_label': app_label, 'codename': codename}
    enrollment = change.enrollment
    who = (
        Q(is_superuser=True)
        | Q(**{f'user_permissions__{key}': value for key, value in right.items()})
        | Q(**{f'groups__permissions__{key}': value for key, value in right.items()})
    )
    approvers = get_user_model().objects.filter(
        who, can_open_q(enrollment.course.workspace_id), is_active=True,
    ).exclude(pk=change.requested_by_id).distinct()
    for user in approvers:
        Notification._base_manager.create(
            workspace_id=enrollment.course.workspace_id, recipient=user,
            title='Payment correction to approve',
            message=f'{change.requested_by.name} asked to correct a payment of {enrollment.lead.display_name}. '
                    f'{summary(change)}. Reason: {change.reason}',
            link='/payment-corrections',
        )


def _tell_requester(change):
    if change.requested_by is None:
        return
    enrollment = change.enrollment
    message = f'{change.decided_by.name} {change.status} your correction of a payment of {enrollment.lead.display_name}.'
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=enrollment.course.workspace_id, recipient=change.requested_by,
        title=f'Payment correction {change.status}', message=message,
        link=f'/leads/{enrollment.lead_id}?enrollment={enrollment.pk}',
    )
