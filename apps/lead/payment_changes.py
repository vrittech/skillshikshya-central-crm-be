"""Payment corrections: ask, approve, reject and withdraw.

A payment is never edited directly. Someone with lead.change_payment asks for
a correction of a pending or successful payment's amount, date, account,
reference or notes, with a reason. A different person with
lead.approve_paymentchangerequest approves (applying it once, in one
transaction) or rejects it. The requester can withdraw it while it waits.

- Only one request waits per payment at a time.
- Approving checks the payment still matches the snapshot taken when asked;
  if it changed, was voided or deleted meanwhile, the request becomes Outdated.
- Approving checks the new amount like a new payment, counting the payment's
  own current amount as paid back (services.payment_refusal).
- An approved correction writes a "Payment corrected" history row with the
  before and after values and both people's names, and reissues the receipt
  when the amount or date changed.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_filters import rest_framework as filters
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import ReadRights, can, needs
from apps.lead import services
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount,
    PaymentChangeRequest,
)

ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# A receipt shows these: changing one cancels the old receipt and issues a new one.
# Reference and notes alone leave the receipt as it is.
ON_RECEIPT = {'amount', 'payment_date', 'account'}
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChangeRequest.Status


def can_ask(user):
    return can(user, ASK)


def can_approve(user):
    return can(user, APPROVE)


# ---------------------------------------------------------------- values


def _amount_text(value):
    return str(Decimal(value).quantize(Decimal('0.01')))


def snapshot_of(payment):
    """The payment's values as stored in snapshot."""
    return {
        'amount': _amount_text(payment.amount),
        'payment_date': payment.payment_date.isoformat() if payment.payment_date else None,
        'account': payment.account_id,
        'account_name': payment.account_name or '',
        'transaction_reference': payment.transaction_reference or None,
        'notes': payment.notes or None,
    }


def _new_value(field, value):
    if field == 'amount':
        return _amount_text(value)
    if field == 'payment_date':
        return value.isoformat() if value is not None else None
    if field == 'account':
        return value.pk if value is not None else None
    return (value or '').strip() or None


def _same_old(field, old, new):
    if field == 'payment_date' and old and new:
        left, right = parse_datetime(old), parse_datetime(new)
        if left is not None and right is not None:
            return left == right
    return old == new


def diff(snapshot, data):
    """The changed fields, from the snapshot's old values to the new ones."""
    changes = {}
    for field in FIELDS:
        if field not in data:
            continue
        new = _new_value(field, data[field])
        old = snapshot.get(field)
        if not _same_old(field, old, new):
            changes[field] = new
    if 'account' in changes:
        account = PaymentAccount.objects.filter(pk=changes['account']).first()
        changes['account_name'] = account.name if account else ''
    return changes


def _npr(amount):
    from apps.lead.emails import npr

    return npr(amount)


def _date_text(value):
    moment = parse_datetime(value) if value else None
    return timezone.localtime(moment).strftime('%-d %b %Y') if moment else '-'


def summary(snapshot, changes):
    """One line per changed field: "Amount: NPR 5,000 → NPR 6,000"."""
    lines = []
    for field in FIELDS:
        if field not in changes:
            continue
        old, new = snapshot.get(field), changes.get(field)
        if field == 'amount':
            old, new = _npr(old), _npr(new)
        elif field == 'payment_date':
            old, new = _date_text(old), _date_text(new)
        elif field == 'account':
            old, new = snapshot.get('account_name') or '-', changes.get('account_name') or '-'
        else:
            old, new = old or '-', new or '-'
        lines.append(f'{LABELS[field]}: {old} → {new}')
    return lines


# ---------------------------------------------------------------- refusals


def _refuse(message):
    raise services.ActionRefused(message)


def _refuse_field(field, message):
    raise services.ActionRefused({field: [message], 'detail': message})


def _is_online(payment):
    return payment.payment_method == Payment.Method.FONEPAY or OnlinePayment._base_manager.filter(
        payment=payment,
    ).exists()


def check_changes(payment, changes):
    """Refuse changes that can't be made to the payment as it is now."""
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        _refuse(f'A {payment.get_status_display().lower()} payment can\'t be corrected.')
    if _is_online(payment) and {'amount', 'account'} & set(changes):
        _refuse('This payment was made online (Fonepay): its amount and account can\'t change.')
    if 'account' in changes:
        account = PaymentAccount.objects.filter(pk=changes['account']).first()
        if account is None or not account.is_active:
            _refuse_field('account', 'Pick an account in use.')
    if 'payment_date' in changes:
        refusal = services.payment_date_refusal(parse_datetime(changes['payment_date']))
        if refusal:
            _refuse_field('payment_date', refusal)
    if 'amount' in changes:
        new = Decimal(changes['amount'])
        if new <= 0:
            _refuse_field('amount', 'Amount must be more than 0.')
        enrollment = payment.enrollment
        refusal = services.payment_refusal(enrollment, new, leave_out=payment)
        if refusal:
            _refuse_field('amount', refusal)
        if payment.status == Payment.Status.SUCCESSFUL:
            paid_after = Decimal(enrollment.total_paid) - payment.amount + new
            if paid_after < enrollment.refunds_total:
                _refuse_field(
                    'amount',
                    f'The refunds ({_npr(enrollment.refunds_total)}) would be more than what was paid. '
                    'Check the amount.',
                )


# ---------------------------------------------------------------- actions


def _lock_payment(payment_id):
    # Lock the payment row only: selecting nullable relations with FOR UPDATE
    # makes a join Postgres won't lock. Relations load when needed.
    return Payment._base_manager.select_for_update().get(pk=payment_id)


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for a correction. Always waits for someone else to approve it."""
    if not can_ask(actor):
        raise PermissionDenied("You can't request payment corrections.")
    reason = (reason or '').strip()
    if not reason:
        _refuse('Say why the payment needs to be corrected.')
    payment = _lock_payment(payment.pk)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        _refuse(f'A {payment.get_status_display().lower()} payment can\'t be corrected.')
    if PaymentChangeRequest._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        _refuse('A correction of this payment is already waiting. Approve or reject it first.')
    snapshot = snapshot_of(payment)
    changes = diff(snapshot, data)
    if not changes:
        _refuse('Nothing changed. Change a value first.')
    check_changes(payment, changes)
    change = PaymentChangeRequest.objects.create(
        payment=payment,
        enrollment=payment.enrollment,
        snapshot=snapshot,
        changes=changes,
        reason=reason,
        requested_by=actor,
    )
    transaction.on_commit(lambda: _notify_approvers(change))
    return change


def _mark_outdated(change, note=''):
    change.status = Status.OUTDATED
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_at'])


def mark_outdated_for(payment, reason=''):
    """Any waiting request of this payment becomes Outdated (void or delete)."""
    return PaymentChangeRequest._base_manager.filter(
        payment=payment, status=Status.PENDING,
    ).update(status=Status.OUTDATED, decided_at=timezone.now())


def _is_stale(payment, change):
    current = snapshot_of(payment)
    snapshot = change.snapshot or {}
    for field in FIELDS:
        if field not in snapshot:
            continue
        if not _same_old(field, snapshot.get(field), current.get(field)):
            return True
    if 'account' in snapshot and snapshot.get('account_name', '') != current.get('account_name', ''):
        return True
    return False


def _apply(change, payment, actor):
    changes = change.changes
    update_fields = []
    for field in FIELDS:
        if field not in changes:
            continue
        value = changes[field]
        if field == 'amount':
            value = Decimal(value)
        elif field == 'payment_date':
            value = parse_datetime(value)
        elif field == 'account':
            value = int(value) if value is not None else None
        elif field in ('transaction_reference', 'notes'):
            value = value or None
        setattr(payment, 'account_id' if field == 'account' else field, value)
        update_fields.append(field)
    payment.save(update_fields=update_fields)
    change.status = Status.APPROVED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])

    changed = [field for field in FIELDS if field in changes]
    before = {'payment': payment.id}
    after = {'payment': payment.id}
    for field in changed:
        if field == 'account':
            before['account'] = change.snapshot.get('account_name') or '-'
            after['account'] = changes.get('account_name') or '-'
        else:
            before[field] = change.snapshot.get(field)
            after[field] = changes.get(field)
    lines = summary(change.snapshot, changes)
    asked_by = change.requested_by.name if change.requested_by else 'Someone'
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=(
            f'{" ; ".join(lines)}. Reason: {change.reason} '
            f'Asked by {asked_by}. Approved by {actor.name}.'
        ),
        performed_by=actor,
        before=before,
        after=after,
    )
    if payment.status == Payment.Status.SUCCESSFUL and ON_RECEIPT & set(changes):
        from apps.invoices.services import cancel_invoice

        for receipt in payment.invoices.filter(status='active'):
            cancel_invoice(receipt, reason=f'Payment corrected: {change.reason}', user=actor)
        services.reissue_receipt(payment, user=actor)


def approve(change, *, actor):
    change, refusal = _approve(change, actor)
    if refusal:
        raise services.ActionRefused(refusal)
    return change


@transaction.atomic
def _approve(change, actor):
    if not can_approve(actor):
        raise PermissionDenied("You can't approve payment corrections.")
    payment_id = PaymentChangeRequest._base_manager.filter(pk=change.pk).values_list(
        'payment_id', flat=True,
    ).first()
    payment = None
    if payment_id is not None:
        try:
            payment = _lock_payment(payment_id)
        except Payment.DoesNotExist:
            payment = None
    change = PaymentChangeRequest._base_manager.select_for_update().get(pk=change.pk)
    if change.status != Status.PENDING:
        _refuse(f'This request was already {change.get_status_display().lower()}.')
    if change.requested_by_id == actor.pk:
        _refuse("You can't decide your own payment correction. Someone else must approve or reject it.")
    if payment is None or change.payment_id is None:
        _mark_outdated(change)
        return change, 'The payment was deleted since this correction was asked. Ask again.'
    if payment.enrollment_id != change.enrollment_id:
        _mark_outdated(change)
        return change, 'The payment changed since this correction was asked. It is now Outdated.'
    enrollment = Enrollment._base_manager.select_for_update().get(pk=payment.enrollment_id)
    payment.enrollment = enrollment
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        _mark_outdated(change)
        return change, (
            f'The payment was {payment.get_status_display().lower()} since this correction was asked. '
            'It is now Outdated.'
        )
    if _is_stale(payment, change):
        _mark_outdated(change)
        return change, 'The payment changed since this correction was asked. It is now Outdated. Ask again.'
    check_changes(payment, change.changes)
    _apply(change, payment, actor)
    transaction.on_commit(lambda: _notify_requester(change))
    return change, None


@transaction.atomic
def reject(change, *, reason, actor):
    if not can_approve(actor):
        raise PermissionDenied("You can't reject payment corrections.")
    change = PaymentChangeRequest._base_manager.select_for_update().get(pk=change.pk)
    if change.status != Status.PENDING:
        _refuse(f'This request was already {change.get_status_display().lower()}.')
    if change.requested_by_id == actor.pk:
        _refuse("You can't decide your own payment correction. Someone else must approve or reject it.")
    reason = (reason or '').strip()
    if not reason:
        _refuse('Say why the correction is rejected.')
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def withdraw(change, *, actor):
    change = PaymentChangeRequest._base_manager.select_for_update().get(pk=change.pk)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this request.')
    if change.status != Status.PENDING:
        _refuse(f'This request was already {change.get_status_display().lower()}.')
    change.status = Status.WITHDRAWN
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    return change.enrollment.course.workspace_id


def _link(change):
    return f'/leads/{change.enrollment.lead_id}?enrollment={change.enrollment_id}'


def approvers(change):
    """Active users who can approve corrections and open its workspace."""
    from apps.workspace.access import can_open_q

    perm = Permission.objects.filter(
        content_type__app_label='lead', codename='approve_paymentchangerequest',
    ).first()
    who = Q(is_superuser=True)
    if perm is not None:
        who |= Q(user_permissions=perm) | Q(groups__permissions=perm)
    return get_user_model().objects.filter(
        who, can_open_q(_workspace_id(change)), is_active=True,
    ).exclude(pk=change.requested_by_id).distinct()


def _notify_approvers(change):
    change = PaymentChangeRequest._base_manager.select_related(
        'enrollment__lead', 'enrollment__course', 'requested_by',
        'payment',
    ).get(pk=change.pk)
    lead = change.enrollment.lead
    who = change.requested_by.name if change.requested_by else 'Someone'
    lines = '; '.join(summary(change.snapshot, change.changes))
    for user in approvers(change):
        Notification._base_manager.create(
            workspace_id=_workspace_id(change),
            recipient=user,
            title='Payment correction to approve',
            message=f'{who} asked to correct a payment of {lead.display_name}: {lines}. Reason: {change.reason}',
            link=_link(change),
        )


def _notify_requester(change):
    change = PaymentChangeRequest._base_manager.select_related(
        'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    lead = change.enrollment.lead
    approved = change.status == Status.APPROVED
    decided = 'approved and applied' if approved else 'rejected'
    message = (
        f'{change.decided_by.name if change.decided_by else "Someone"} {decided} '
        f'your payment correction of {lead.display_name}.'
    )
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=_workspace_id(change),
        recipient=change.requested_by,
        title=f'Payment correction {"approved" if approved else "rejected"}',
        message=message,
        link=_link(change),
    )


# ---------------------------------------------------------------- API


class AskPaymentChangeSerializer(serializers.Serializer):
    """POST ./payments/{id}/request-change/: the correction and a reason."""

    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    payment_date = serializers.DateTimeField(required=False)
    account = serializers.PrimaryKeyRelatedField(queryset=PaymentAccount.objects.all(), required=False)
    transaction_reference = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, max_length=255,
    )
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    reason = serializers.CharField(allow_blank=True)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('Amount must be more than 0.')
        return value

    def validate_reason(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError('Say why the payment needs to be corrected.')
        return value


class PaymentChangeRequestSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    enrollment = serializers.IntegerField(source='enrollment_id', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    student_name = serializers.SerializerMethodField()
    course = serializers.IntegerField(source='enrollment.course_id', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    payment = serializers.IntegerField(source='payment_id', read_only=True, allow_null=True)
    payment_amount = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    summary = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()
    can_withdraw = serializers.SerializerMethodField()

    class Meta:
        model = PaymentChangeRequest
        fields = [
            'id', 'payment', 'enrollment', 'lead', 'lead_name', 'student_name', 'course', 'course_name',
            'payment_amount', 'payment_status',
            'snapshot', 'changes', 'summary', 'reason', 'status', 'status_display',
            'requested_by', 'requested_by_name', 'decided_by', 'decided_by_name', 'decided_at',
            'reject_reason', 'created_at', 'can_decide', 'can_withdraw',
        ]
        read_only_fields = fields

    def _user(self):
        request = self.context.get('request')
        return request.user if request else None

    def get_student_name(self, change):
        enrollment = change.enrollment
        return enrollment.student.full_name if enrollment.student_id else enrollment.lead.display_name

    def get_payment_amount(self, change):
        if change.payment_id:
            return str(change.payment.amount)
        return change.snapshot.get('amount')

    def get_payment_status(self, change):
        return change.payment.status if change.payment_id else None

    def get_summary(self, change):
        return summary(change.snapshot or {}, change.changes or {})

    def get_can_decide(self, change):
        user = self._user()
        return (
            change.status == Status.PENDING and user is not None
            and can_approve(user) and change.requested_by_id != user.pk
        )

    def get_can_withdraw(self, change):
        user = self._user()
        return (
            change.status == Status.PENDING and user is not None
            and change.requested_by_id == user.pk
        )


def _brief(change):
    return {
        'id': change.id,
        'summary': summary(change.snapshot or {}, change.changes or {}),
        'snapshot': change.snapshot or {},
        'changes': change.changes or {},
        'reason': change.reason,
        'requested_by_name': change.requested_by.name if change.requested_by_id else None,
        'decided_by_name': change.decided_by.name if change.decided_by_id else None,
        'decided_at': change.decided_at,
        'reject_reason': change.reject_reason,
        'created_at': change.created_at,
    }


def pending_change_of(payment):
    """The id of the correction waiting on a payment, or None. Uses the prefetch."""
    for change in payment.change_requests.all():
        if change.status == Status.PENDING:
            return change.id
    return None


def pending_change_mine_of(payment, user):
    """True when the waiting correction was asked for by this user."""
    if user is None:
        return False
    for change in payment.change_requests.all():
        if change.status == Status.PENDING:
            return change.requested_by_id == user.pk
    return False


def latest_correction_of(payment):
    """The newest approved correction of a payment, for the Corrected marker, or None."""
    for change in payment.change_requests.all():
        if change.status == Status.APPROVED:
            return _brief(change)
    return None


def my_rejected_change_of(payment, user):
    """The requester's own newest rejected correction on a payment, or None."""
    if user is None:
        return None
    for change in payment.change_requests.all():
        if change.status == Status.REJECTED and change.requested_by_id == user.pk:
            return _brief(change)
    return None


class PaymentChangeRequestFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    payment = filters.NumberFilter(field_name='payment_id')
    enrollment = filters.NumberFilter(field_name='enrollment_id')
    lead = filters.NumberFilter(field_name='enrollment__lead_id')
    mine = filters.BooleanFilter(method='filter_mine')

    class Meta:
        model = PaymentChangeRequest
        fields = ['status', 'payment', 'enrollment', 'lead']

    def filter_mine(self, queryset, name, value):
        if value:
            return queryset.filter(requested_by=self.request.user)
        return queryset


class PaymentChangeRequestViewSet(ReadRights, viewsets.ReadOnlyModelViewSet):
    """Payment corrections: GET lists them (?status=), newest first.

    POST  payment-changes/{id}/approve/   (lead.approve_paymentchangerequest)
    POST  payment-changes/{id}/reject/    (lead.approve_paymentchangerequest) {"reason": "..."}
    POST  payment-changes/{id}/withdraw/  the requester, while it waits
    """

    read_perm = APPROVE
    serializer_class = PaymentChangeRequestSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeRequestFilter

    def get_queryset(self):
        return PaymentChangeRequest.objects.select_related(
            'payment', 'enrollment__lead', 'enrollment__student', 'enrollment__course',
            'requested_by', 'decided_by',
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
