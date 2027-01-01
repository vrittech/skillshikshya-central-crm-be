"""Payment correction requests: ask, approve, reject, and outdated handling."""
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.lead import services
from apps.lead.models import EnrollmentHistory, Payment, PaymentAccount, PaymentChangeRequest

Status = PaymentChangeRequest.Status


def snapshot_for(payment):
    """Capture the editable fields of a payment for outdated detection."""
    return {
        'amount': f'{Decimal(payment.amount):.2f}',
        'payment_date': payment.payment_date.isoformat() if payment.payment_date else None,
        'account_id': payment.account_id,
        'transaction_reference': payment.transaction_reference or '',
        'notes': payment.notes or '',
    }


def _clean_changes(payment, raw_changes):
    """Validate and keep only fields that actually differ from `payment`."""
    if not isinstance(raw_changes, dict):
        raise services.ActionRefused('Changes must be a JSON object.')

    cleaned = {}

    if 'amount' in raw_changes and raw_changes['amount'] is not None:
        try:
            new_amount = Decimal(str(raw_changes['amount'])).quantize(Decimal('0.01'))
        except (InvalidOperation, ValueError):
            raise services.ActionRefused('Enter a valid amount.')
        if new_amount <= 0:
            raise services.ActionRefused('Amount must be greater than zero.')
        if new_amount != Decimal(payment.amount).quantize(Decimal('0.01')):
            cleaned['amount'] = f'{new_amount:.2f}'

    if 'payment_date' in raw_changes and raw_changes['payment_date'] is not None:
        raw_dt = raw_changes['payment_date']
        parsed = parse_datetime(str(raw_dt)) if isinstance(raw_dt, str) else raw_dt
        if parsed is None:
            raise services.ActionRefused('Enter a valid payment date.')
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        refusal = services.payment_date_refusal(parsed)
        if refusal:
            raise services.ActionRefused(refusal)
        if payment.payment_date is None or parsed != payment.payment_date:
            cleaned['payment_date'] = parsed.isoformat()

    if 'account_id' in raw_changes:
        new_acc_id = raw_changes['account_id']
        if new_acc_id is not None:
            try:
                new_acc_id = int(new_acc_id)
            except (TypeError, ValueError):
                raise services.ActionRefused('Invalid payment account.')
            if not PaymentAccount.objects.filter(pk=new_acc_id).exists():
                raise services.ActionRefused('Payment account not found.')
        if new_acc_id != payment.account_id:
            cleaned['account_id'] = new_acc_id

    if 'transaction_reference' in raw_changes and raw_changes['transaction_reference'] is not None:
        new_ref = str(raw_changes['transaction_reference']).strip()
        if new_ref != (payment.transaction_reference or ''):
            cleaned['transaction_reference'] = new_ref

    if 'notes' in raw_changes and raw_changes['notes'] is not None:
        new_notes = str(raw_changes['notes']).strip()
        if new_notes != (payment.notes or ''):
            cleaned['notes'] = new_notes

    return cleaned


@transaction.atomic
def ask(payment, *, changes, reason, actor):
    """Create a pending payment correction request."""
    reason = (reason or '').strip()
    if not reason:
        raise services.ActionRefused('Give a reason for the correction.')

    payment = services._lock(payment)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise services.ActionRefused(
            f'A {payment.get_status_display().lower()} payment cannot be corrected.'
        )
    if PaymentChangeRequest.objects.filter(payment=payment, status=Status.PENDING).exists():
        raise services.ActionRefused('A correction request for this payment is already waiting.')

    cleaned = _clean_changes(payment, changes)
    if not cleaned:
        raise services.ActionRefused('Nothing changed. Update at least one field.')

    if 'amount' in cleaned:
        refusal = services.payment_refusal(
            services._lock(payment.enrollment),
            Decimal(cleaned['amount']),
            leave_out=payment,
        )
        if refusal:
            raise services.ActionRefused(refusal)

    return PaymentChangeRequest.objects.create(
        payment=payment,
        changes=cleaned,
        snapshot=snapshot_for(payment),
        reason=reason,
        requested_by=actor,
    )


def approve(change_req, *, actor):
    """Approve and apply a waiting payment correction request."""
    with transaction.atomic():
        req = PaymentChangeRequest.objects.select_for_update(of=('self',)).select_related(
            'payment__enrollment', 'payment__account', 'requested_by',
        ).get(pk=change_req.pk)
        if req.status != Status.PENDING:
            raise services.ActionRefused(
                f'This request is already {req.get_status_display().lower()}.'
            )
        if req.requested_by_id == actor.id:
            raise services.ActionRefused('You cannot approve your own correction request.')

        payment = Payment._base_manager.select_for_update(of=('self',)).select_related(
            'enrollment', 'account',
        ).filter(pk=req.payment_id).first()

        is_outdated = (
            payment is None
            or payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL)
            or snapshot_for(payment) != req.snapshot
        )
        if is_outdated:
            req.status = Status.OUTDATED
            req.decided_by = actor
            req.decided_at = timezone.now()
            req.save(update_fields=['status', 'decided_by', 'decided_at'])
            # Return outside atomic so OUTDATED is committed, then raise below.
            outdated_marked = True
        else:
            outdated_marked = False

    if outdated_marked:
        raise services.ActionRefused(
            'This payment changed since the request was made. The request has been marked outdated.'
        )

    with transaction.atomic():
        req = PaymentChangeRequest.objects.select_for_update(of=('self',)).select_related(
            'payment__enrollment', 'payment__account', 'requested_by',
        ).get(pk=change_req.pk)
        if req.status != Status.PENDING:
            raise services.ActionRefused(
                f'This request is already {req.get_status_display().lower()}.'
            )
        payment = services._lock(req.payment)
        enrollment = services._lock(payment.enrollment)

        changes = req.changes
        if 'amount' in changes:
            refusal = services.payment_refusal(
                enrollment,
                Decimal(changes['amount']),
                leave_out=payment,
            )
            if refusal:
                raise services.ActionRefused(refusal)

        before = {'payment': payment.id}
        after = {'payment': payment.id}
        update_fields = []

        if 'amount' in changes:
            before['amount'] = str(payment.amount)
            payment.amount = Decimal(changes['amount'])
            after['amount'] = str(payment.amount)
            update_fields.append('amount')

        if 'payment_date' in changes:
            before['payment_date'] = payment.payment_date.isoformat() if payment.payment_date else None
            payment.payment_date = parse_datetime(changes['payment_date'])
            after['payment_date'] = payment.payment_date.isoformat() if payment.payment_date else None
            update_fields.append('payment_date')

        if 'account_id' in changes:
            before['account'] = payment.account_name
            new_acc = PaymentAccount.objects.filter(pk=changes['account_id']).first() if changes['account_id'] else None
            payment.account = new_acc
            if new_acc:
                payment.account_name = new_acc.name
            after['account'] = payment.account_name
            update_fields.extend(['account', 'account_name'])

        if 'transaction_reference' in changes:
            before['transaction_reference'] = payment.transaction_reference or ''
            payment.transaction_reference = changes['transaction_reference']
            after['transaction_reference'] = payment.transaction_reference
            update_fields.append('transaction_reference')

        if 'notes' in changes:
            before['notes'] = payment.notes or ''
            payment.notes = changes['notes']
            after['notes'] = payment.notes
            update_fields.append('notes')

        if update_fields:
            payment.save(update_fields=update_fields)

        requester_name = req.requested_by.name if req.requested_by else 'Unknown'
        approver_name = actor.name if actor else 'Unknown'
        EnrollmentHistory.record(
            enrollment=enrollment,
            action=EnrollmentHistory.Action.CORRECT_PAYMENT,
            reason=f'{req.reason} (Asked by {requester_name}, approved by {approver_name})',
            performed_by=actor,
            before=before,
            after=after,
        )

        if payment.status == Payment.Status.SUCCESSFUL and ('amount' in changes or 'payment_date' in changes):
            from apps.invoices.services import cancel_invoice

            for receipt in payment.invoices.filter(status='active'):
                cancel_invoice(receipt, reason=f'Payment corrected: {req.reason}', user=actor)
            services.reissue_receipt(payment, user=actor)

        req.status = Status.APPROVED
        req.decided_by = actor
        req.decided_at = timezone.now()
        req.save(update_fields=['status', 'decided_by', 'decided_at'])
        return req


@transaction.atomic
def reject(change_req, *, reason, actor):
    """Reject a waiting payment correction request."""
    reason = (reason or '').strip()
    if not reason:
        raise services.ActionRefused('Give a reason for rejecting.')

    req = PaymentChangeRequest.objects.select_for_update().get(pk=change_req.pk)
    if req.status != Status.PENDING:
        raise services.ActionRefused(
            f'This request is already {req.get_status_display().lower()}.'
        )
    if req.requested_by_id == actor.id:
        raise services.ActionRefused('You cannot reject your own correction request.')

    req.status = Status.REJECTED
    req.decided_by = actor
    req.decided_at = timezone.now()
    req.reject_reason = reason
    req.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    return req


def mark_outdated_for_payment(payment):
    """Mark any waiting correction requests for `payment` as outdated."""
    PaymentChangeRequest.objects.filter(
        payment=payment, status=Status.PENDING,
    ).update(status=Status.OUTDATED)
