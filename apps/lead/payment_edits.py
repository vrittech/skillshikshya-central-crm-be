"""Payment correction requests.

A payment is money the student has already been told about, so it is never
edited directly. The flow has two people:

- Someone with lead.change_payment asks for a correction, with a reason.
- Someone else with lead.approve_paymentchangerequest approves or rejects it.
  A requester can never decide their own request, super admin included; they
  can only withdraw it while it waits.

Approval is guarded twice: the payment must still match the snapshot taken
when the request was made, and the new amount is checked again against the
money left to pay. A mismatch marks the request Outdated instead of applying
it to a payment that has moved on.

All receipt and history writes happen in the same transaction as the payment
change. The replacement receipt email is queued only after that commits.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_filters import rest_framework as filters
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import ReadRights, can, needs
from apps.invoices.models import Invoice
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentAccount, PaymentChange

ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# The fields a printed receipt shows. A reference or note is internal detail
# and keeps the receipt; changing the amount, date or receiving account makes
# the old PDF wrong, so it is cancelled and a replacement issued.
ON_RECEIPT = {'amount', 'payment_date', 'account'}
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChange.Status


def can_ask(user):
    return can(user, ASK)


def can_approve(user):
    return can(user, APPROVE)


# ---------------------------------------------------------------- values


def _text(value):
    return (value or '').strip() or None


def _amount(value):
    return str(Decimal(value).quantize(Decimal('0.01')))


def _value(payment, field):
    """One payment value in the canonical form stored in snapshot/before/after."""
    if field == 'amount':
        return _amount(payment.amount)
    if field == 'payment_date':
        return payment.payment_date.isoformat() if payment.payment_date else None
    if field == 'account':
        return payment.account_id
    return _text(getattr(payment, field))


def _new_value(field, value):
    if field == 'amount':
        return _amount(value)
    if field == 'payment_date':
        return value.isoformat()
    if field == 'account':
        return value.pk if value is not None else None
    return _text(value)


def _snapshot(payment):
    """Everything that must still match when the request is approved.

    Status is included on purpose: confirming or voiding a pending payment
    changes what the request was checked against, so it must be asked again.
    """
    data = {field: _value(payment, field) for field in FIELDS}
    data['status'] = payment.status
    data['account_name'] = payment.account_name
    return data


def _matches(payment, snapshot):
    """True when every guarded payment value still equals the request snapshot."""
    return all(snapshot.get(field) == _value(payment, field) for field in [*FIELDS, 'status'])


def _diff(payment, data):
    """(before, after) for the fields the caller actually changed."""
    before, after = {}, {}
    for field in FIELDS:
        if field not in data:
            continue
        new = _new_value(field, data[field])
        old = _value(payment, field)
        if field == 'payment_date' and payment.payment_date == data[field]:
            continue
        if new != old:
            before[field], after[field] = old, new
    if 'account' in after:
        before['account_name'] = payment.account_name
        account = PaymentAccount.objects.filter(pk=after['account']).first()
        after['account_name'] = account.name if account else ''
    return before, after


def _npr(amount):
    from apps.lead.emails import npr

    return npr(amount)


def _date_text(value):
    from django.utils.dateparse import parse_datetime

    moment = parse_datetime(value) if value else None
    return timezone.localtime(moment).strftime('%-d %b %Y') if moment else '–'


def summary(before, after):
    """One line per change: "Amount: NPR 10,000 → NPR 12,000"."""
    lines = []
    for field in FIELDS:
        if field not in after:
            continue
        old, new = before.get(field), after.get(field)
        if field == 'amount':
            old, new = _npr(old), _npr(new)
        elif field == 'payment_date':
            old, new = _date_text(old), _date_text(new)
        elif field == 'account':
            old, new = before.get('account_name') or '–', after.get('account_name') or '–'
        else:
            old, new = old or '–', new or '–'
        lines.append(f'{LABELS[field]}: {old} → {new}')
    return lines


# ---------------------------------------------------------------- checks


def check(payment, after):
    """Refuse a correction that can't be made to the payment as it is now."""
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ValidationError(f'A {payment.get_status_display().lower()} payment can’t be corrected.')
    if 'account' in after:
        account = PaymentAccount.objects.filter(pk=after['account']).first()
        if account is None or not account.is_active:
            raise ValidationError({'account': ['Pick an account in use.']})
    if 'payment_date' in after:
        from django.utils.dateparse import parse_datetime

        from apps.lead.services import payment_date_refusal

        refusal = payment_date_refusal(parse_datetime(after['payment_date']))
        if refusal:
            raise ValidationError({'payment_date': [refusal]})
    if 'amount' in after:
        new = Decimal(after['amount'])
        enrollment = payment.enrollment
        # The old amount is already accounted for: a successful payment is in
        # remaining_amount, a pending one is in pending_total. Adding it back
        # gives the room this payment may occupy without exceeding the fee.
        left = Decimal(enrollment.remaining_amount) + Decimal(payment.amount) - Decimal(enrollment.pending_total)
        if new > left:
            raise ValidationError({'amount': [
                f'This is more than what is left to pay ({_npr(max(left, Decimal("0")))}). Check the amount.',
            ]})
        if payment.status == Payment.Status.SUCCESSFUL:
            paid_after = Decimal(enrollment.total_paid) - payment.amount + new
            if paid_after < enrollment.refunds_total:
                raise ValidationError({'amount': [
                    f'The refunds ({_npr(enrollment.refunds_total)}) would be more than what was paid. '
                    'Check the amount.',
                ]})


# ---------------------------------------------------------------- locking


def _lock(payment):
    # Lock only the payment row: account is nullable, and Postgres refuses
    # FOR UPDATE on the nullable side of an outer join (which select_related
    # creates for account).
    return Payment._base_manager.select_for_update(of=('self',)).select_related(
        'enrollment', 'account',
    ).get(pk=payment.pk)


def _lock_request(pk):
    # Same outer-join reason as _lock: decided_by is nullable.
    return PaymentChange._base_manager.select_for_update(of=('self',)).select_related(
        'enrollment', 'requested_by', 'decided_by',
    ).get(pk=pk)


# ---------------------------------------------------------------- actions


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for a correction. Nothing on the payment changes until it is approved."""
    if not can_ask(actor):
        raise PermissionDenied('You can’t ask for a payment correction.')
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Say why the payment needs correcting.']})
    # Lock the payment while checking for a waiting request and taking the
    # snapshot, so two simultaneous asks cannot both create one.
    payment = _lock(payment)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ValidationError(f'A {payment.get_status_display().lower()} payment can’t be corrected.')
    if PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        raise ValidationError('A correction for this payment is already waiting. Approve, reject or withdraw it first.')
    before, after = _diff(payment, data)
    if not after:
        raise ValidationError('Nothing changed. Change at least one value.')
    check(payment, after)
    change = PaymentChange.objects.create(
        payment=payment,
        enrollment=payment.enrollment,
        snapshot=_snapshot(payment),
        before=before,
        after=after,
        reason=reason,
        requested_by=actor,
    )
    transaction.on_commit(lambda: _notify_approvers(change))
    return change


def _apply(change, payment, actor):
    """Write the approved fields, history and receipt inside the caller's transaction."""
    after = change.after
    for field in FIELDS:
        if field not in after:
            continue
        value = after[field]
        if field == 'amount':
            value = Decimal(value)
        elif field == 'payment_date':
            from django.utils.dateparse import parse_datetime

            value = parse_datetime(value)
        elif field in ('transaction_reference', 'notes'):
            value = value or None
        setattr(payment, 'account_id' if field == 'account' else field, value)
    payment.save(update_fields=[field for field in FIELDS if field in after])

    change.status = Status.APPROVED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = ''
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])

    asked = change.requested_by.name if change.requested_by_id else 'Unknown'
    EnrollmentHistory.record(
        enrollment=change.enrollment,
        action=EnrollmentHistory.Action.PAYMENT_CORRECTED,
        # The reason is kept on its own; the before/after fields and both
        # names are rendered from the structured values below instead of
        # being duplicated in this text.
        reason=change.reason,
        performed_by=actor,
        # Names are copied as text, like the other money history rows, so the
        # record still reads correctly if a user account is removed later.
        before={'payment': payment.id, **change.before, 'requested_by': asked, 'requested_by_id': change.requested_by_id},
        after={
            'payment': payment.id, **after, 'requested_by': asked, 'requested_by_id': change.requested_by_id,
            'approved_by': actor.name, 'approved_by_id': actor.pk,
        },
    )
    if payment.status == Payment.Status.SUCCESSFUL and ON_RECEIPT & set(after):
        _replace_receipt(payment, change=change, actor=actor)


def _replace_receipt(payment, *, change, actor):
    """Cancel the receipt that now shows the wrong figures and issue its replacement."""
    from apps.invoices.services import cancel_invoice
    from apps.lead.emails import invoice_again
    from apps.lead.services import _make_receipt

    active = list(Invoice._base_manager.filter(payment=payment, status=Invoice.Status.ACTIVE))
    for receipt in active:
        cancel_invoice(receipt, reason=f'Payment corrected: {change.reason}', user=actor)
    replacement = _make_receipt(payment, user=actor)
    # Email only after the correction has committed. A rollback must not leave
    # the student holding a receipt for a change that did not happen.
    transaction.on_commit(lambda: invoice_again(replacement, user=actor))


def approve(change, *, actor):
    """Apply a waiting correction, or mark it Outdated if the payment moved on.

    Lock order is always payment first, then request. Void and delete take the
    payment lock before touching waiting requests too, which rules out a
    deadlock between two decisions on the same payment.

    There is deliberately no @transaction.atomic on this function: when the
    payment is outdated, the inner transaction must commit the Outdated status
    before the ValidationError is raised, otherwise the exception would roll
    that status back too.
    """
    if not can_approve(actor):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    raw = PaymentChange._base_manager.only('id', 'payment_id', 'requested_by_id').get(pk=change.pk)
    if raw.requested_by_id == actor.pk:
        raise PermissionDenied('You can’t approve or reject your own payment correction.')

    refusal = None
    with transaction.atomic():
        # Lock the payment first (if it still exists), then the request. A
        # second approver waits on this lock and then sees it is no longer waiting.
        payment = None
        if raw.payment_id is not None:
            payment = Payment._base_manager.select_for_update(of=('self',)).select_related(
                'enrollment', 'account',
            ).filter(pk=raw.payment_id).first()
        request = _lock_request(change.pk)
        if request.status != Status.PENDING:
            raise ValidationError(f'This correction was already {request.get_status_display().lower()}.')

        if payment is None or not _matches(payment, request.snapshot):
            # Persist Outdated and return normally so this transaction commits.
            # Raising inside this block would roll the status change back too.
            request.status = Status.OUTDATED
            request.decided_by = None
            request.decided_at = timezone.now()
            request.reject_reason = 'The payment changed after this correction was requested.'
            request.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
            refusal = (
                'This request is now outdated: the payment was changed, voided or deleted after it was asked. '
                'Ask for a new correction.'
            )
        else:
            # Other payments may have arrived since the request; check the
            # amount against the figures as they are at approval time.
            check(payment, request.after)
            _apply(request, payment, actor)
            change = request

    if refusal:
        # The Outdated status is committed now; the caller gets a clear error.
        raise ValidationError(refusal)
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    if not can_approve(actor):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Say why this correction is rejected.']})
    raw = PaymentChange._base_manager.only('id', 'requested_by_id').get(pk=change.pk)
    if raw.requested_by_id == actor.pk:
        raise PermissionDenied('You can’t approve or reject your own payment correction.')
    change = _lock_request(change.pk)
    if change.status != Status.PENDING:
        raise ValidationError(f'This correction was already {change.get_status_display().lower()}.')
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def withdraw(change, *, actor):
    """The person who asked takes their request back while it is still waiting."""
    change = _lock_request(change.pk)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    if change.status != Status.PENDING:
        raise ValidationError(f'This correction was already {change.get_status_display().lower()}.')
    change.status = Status.CANCELLED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


def outdate_waiting_for(payment, *, reason='The payment changed after this correction was requested.'):
    """Mark waiting requests Outdated when a payment is voided or deleted.

    Called by void_payment and delete_payment while they hold the payment
    lock, so an approval cannot slip in between the check and the change.
    """
    PaymentChange._base_manager.filter(
        payment_id=payment.pk, status=Status.PENDING,
    ).update(status=Status.OUTDATED, decided_by=None, decided_at=timezone.now(), reject_reason=reason)


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    return change.enrollment.course.workspace_id


def _link(change):
    return f'/leads/{change.enrollment.lead_id}?enrollment={change.enrollment_id}'


def approvers(change):
    """Active users who can approve corrections and open this workspace."""
    from apps.workspace.access import can_open_q

    perm = Permission.objects.filter(content_type__app_label='lead', codename='approve_paymentchangerequest').first()
    who = Q(is_superuser=True)
    if perm is not None:
        who |= Q(user_permissions=perm) | Q(groups__permissions=perm)
    return get_user_model().objects.filter(
        who, can_open_q(_workspace_id(change)), is_active=True,
    ).exclude(pk=change.requested_by_id).distinct()


def _notify_approvers(change):
    change = PaymentChange._base_manager.select_related(
        'enrollment__lead', 'enrollment__course', 'requested_by',
    ).get(pk=change.pk)
    lead = change.enrollment.lead
    who = change.requested_by.name if change.requested_by else 'Someone'
    for user in approvers(change):
        Notification._base_manager.create(
            workspace_id=_workspace_id(change),
            recipient=user,
            title='Payment correction to approve',
            message=f'{who} asked to correct a payment of {lead.display_name}: '
                    f'{"; ".join(summary(change.before, change.after))}. Reason: {change.reason}',
            link=_link(change),
        )


def _notify_requester(change):
    change = PaymentChange._base_manager.select_related(
        'enrollment__lead', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    decided = 'approved and applied' if change.status == Status.APPROVED else 'rejected'
    message = (
        f'{change.decided_by.name if change.decided_by else "Someone"} {decided} your correction of a payment '
        f'of {change.enrollment.lead.display_name}.'
    )
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=_workspace_id(change),
        recipient=change.requested_by,
        title=f'Payment correction {"approved" if change.status == Status.APPROVED else "rejected"}',
        message=message,
        link=_link(change),
    )


# ---------------------------------------------------------------- payment row helpers


def pending_correction_of(payment):
    """The correction waiting on a payment, short, or None. Uses the prefetch."""
    for change in payment.changes.all():
        if change.status == Status.PENDING:
            return {
                'id': change.id, 'after': change.after, 'summary': summary(change.before, change.after),
                'reason': change.reason, 'requested_by': change.requested_by_id,
                'requested_by_name': change.requested_by.name if change.requested_by else None,
                'created_at': change.created_at,
            }
    return None


def correction_count_of(payment):
    return sum(1 for change in payment.changes.all() if change.status == Status.APPROVED)


def latest_correction_of(payment):
    """The latest approved correction, for the payment row's Corrected marker."""
    for change in payment.changes.all():
        if change.status == Status.APPROVED:
            return {
                'id': change.id, 'summary': summary(change.before, change.after),
                'reason': change.reason, 'created_at': change.created_at,
                'decided_at': change.decided_at,
                'requested_by_name': change.requested_by.name if change.requested_by else None,
                'decided_by_name': change.decided_by.name if change.decided_by else None,
            }
    return None


def my_rejected_correction_of(payment, user):
    """The signed-in requester's latest rejected request, with its reject reason."""
    if not user or not user.is_authenticated:
        return None
    for change in payment.changes.all():
        if change.status == Status.REJECTED and change.requested_by_id == user.pk:
            return {
                'id': change.id, 'summary': summary(change.before, change.after),
                'reason': change.reason, 'reject_reason': change.reject_reason,
                'decided_at': change.decided_at,
                'decided_by_name': change.decided_by.name if change.decided_by else None,
            }
    return None


# ---------------------------------------------------------------- API


class CorrectionSerializer(serializers.Serializer):
    """POST …/payments/{id}/correction-requests/: new values and a reason.

    Only supplied fields are compared, so the frontend may send the whole
    current form; unchanged values simply drop out of before/after.
    """
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    payment_date = serializers.DateTimeField(required=False)
    account = serializers.PrimaryKeyRelatedField(queryset=PaymentAccount.objects.all(), required=False)
    transaction_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    reason = serializers.CharField(allow_blank=True)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('Amount must be more than 0.')
        return value

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the payment needs correcting.')
        return value.strip()


class PaymentChangeSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    enrollment = serializers.IntegerField(source='enrollment_id', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    payment_amount = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    summary = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()
    can_withdraw = serializers.SerializerMethodField()

    class Meta:
        model = PaymentChange
        fields = [
            'id', 'payment', 'enrollment', 'lead', 'lead_name', 'course_name', 'payment_amount', 'payment_status',
            'before', 'after', 'summary', 'reason', 'status', 'status_display',
            'requested_by', 'requested_by_name', 'decided_by', 'decided_by_name', 'decided_at', 'reject_reason',
            'created_at', 'can_decide', 'can_withdraw',
        ]
        read_only_fields = fields

    def _user(self):
        request = self.context.get('request')
        return request.user if request else None

    def _snapshot_value(self, change, field):
        # The snapshot is the payment at request time and survives its deletion.
        return change.snapshot.get(field)

    def get_payment_amount(self, change):
        return self._snapshot_value(change, 'amount')

    def get_payment_status(self, change):
        return self._snapshot_value(change, 'status')

    def get_summary(self, change):
        return summary(change.before, change.after)

    def get_can_decide(self, change):
        user = self._user()
        return (
            change.status == Status.PENDING
            and user is not None
            and can_approve(user)
            and change.requested_by_id != user.pk
        )

    def get_can_withdraw(self, change):
        user = self._user()
        return (
            change.status == Status.PENDING
            and user is not None
            and change.requested_by_id == user.pk
        )


def correction_reply(change, request):
    """201 with the waiting request, after the payment and request were saved."""
    return Response(PaymentChangeSerializer(change, context={'request': request}).data, status=201)


class PaymentChangeFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    payment = filters.NumberFilter(field_name='payment_id')
    enrollment = filters.NumberFilter(field_name='enrollment_id')
    lead = filters.NumberFilter(field_name='enrollment__lead_id')

    class Meta:
        model = PaymentChange
        fields = ['status', 'payment', 'enrollment', 'lead']


class PaymentChangeViewSet(ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Payment correction requests: the approval inbox and its record.

    GET  payment-corrections/?status=pending&lead=&enrollment=&payment=
    POST payment-corrections/{id}/approve/    (lead.approve_paymentchangerequest)
    POST payment-corrections/{id}/reject/     (lead.approve_paymentchangerequest) {"reason": "..."}
    POST payment-corrections/{id}/withdraw/   the requester, while it waits

    The default manager scopes every query to the workspace open in the
    request, so a request from another workspace is a 404, never a 403.
    """
    read_perm = APPROVE
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return PaymentChange.objects.select_related(
            'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by', 'payment',
        )

    def get_permissions(self):
        if self.action == 'withdraw':
            return [IsAuthenticated()]
        return [IsAuthenticated(), needs(APPROVE)()]

    def _reply(self, change):
        change = self.get_queryset().get(pk=change.pk)
        return Response(self.get_serializer(change).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, *args, **kwargs):
        return self._reply(approve(self.get_object(), actor=request.user))

    @action(detail=True, methods=['post'])
    def reject(self, request, *args, **kwargs):
        reason = request.data.get('reason') if hasattr(request.data, 'get') else ''
        return self._reply(reject(self.get_object(), reason=reason, actor=request.user))

    @action(detail=True, methods=['post'])
    def withdraw(self, request, *args, **kwargs):
        return self._reply(withdraw(self.get_object(), actor=request.user))
