"""Correcting a payment's amount, date, account, reference or note.

A correction always needs two people, like a sign-in email change
(apps.account.email_change), and each one is kept (PaymentChange):

- Someone with lead.change_payment asks for it, with a reason. It waits, one
  at a time per payment. They can withdraw it while it waits.
- Someone else with lead.approve_paymentchangerequest approves it (it is
  applied at once) or rejects it with a reason. Nobody decides their own
  request, not even the super admin.
- When the payment was changed, voided or deleted after the request, the
  request is outdated and can't be applied.

Only pending and successful payments can be corrected. A payment made online
(Fonepay) keeps its amount and account. The new amount is checked like a new
payment (services.payment_refusal), when asked and again when approved, and a
successful payment can't drop below what was refunded.

When a successful payment's amount or date changes, its receipt is cancelled
and a new one (new number) is made and emailed, as with "New receipt". Any
other change keeps the receipt, as Change account does. The enrollment's
history gets a "Payment corrected" row.

Locks are always taken in the order payment, enrollment, request, the same as
Void and Confirm, so they can't wait on each other.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_filters import rest_framework as filters
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.permissions import ReadRights, can, needs
from apps.lead.models import EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount, PaymentChange
from apps.global_config.pagination import CustomPagination
from apps.lead import services

ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# A change to one of these makes a new receipt.
NEW_RECEIPT = {'amount', 'payment_date'}
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChange.Status


def can_decide(user, change):
    """Holds the approve right and isn't the person who asked (the super admin included)."""
    return can(user, APPROVE) and change.requested_by_id != user.pk


# ---------------------------------------------------------------- values


def _value(payment, field):
    """A field's value as stored in before/after."""
    value = getattr(payment, field if field != 'account' else 'account_id')
    if field == 'amount':
        return str(Decimal(value).quantize(Decimal('0.01')))
    if field == 'payment_date':
        return value.isoformat() if value else None
    return value or None


def _new_value(field, value):
    if field == 'amount':
        return str(Decimal(value).quantize(Decimal('0.01')))
    if field == 'payment_date':
        return value.isoformat()
    if field == 'account':
        return value.pk if value is not None else None
    return (value or '').strip() or None


def _snapshot(payment):
    """The payment as it is now, to tell later whether it changed."""
    return {'status': payment.status, **{field: _value(payment, field) for field in FIELDS}}


def _diff(payment, data):
    """(before, after) for the fields that change."""
    before, after = {}, {}
    for field in FIELDS:
        if field not in data:
            continue
        new = _new_value(field, data[field])
        old = _value(payment, field)
        if field == 'payment_date' and old and new:
            if parse_datetime(old) == parse_datetime(new):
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
    moment = parse_datetime(value) if value else None
    return timezone.localtime(moment).strftime('%-d %b %Y, %-I:%M %p') if moment else '–'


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


def _is_online(payment):
    return payment.payment_method == Payment.Method.FONEPAY or OnlinePayment._base_manager.filter(
        payment=payment,
    ).exists()


def check(payment, after):
    """Refuse a correction that can't be made to the payment as it is now."""
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise services.ActionRefused(f'A {payment.get_status_display().lower()} payment can’t be corrected.')
    if {'amount', 'account'} & set(after) and _is_online(payment):
        raise services.ActionRefused('This payment was made online (Fonepay): its amount and account can’t change.')
    if 'account' in after:
        account = PaymentAccount.objects.filter(pk=after['account']).first()
        if account is None or not account.is_active:
            raise ValidationError({'account': ['Pick an account in use.']})
    if 'amount' in after:
        new = Decimal(after['amount'])
        enrollment = payment.enrollment
        refusal = services.payment_refusal(enrollment, new, leave_out=payment)
        if refusal:
            raise ValidationError({'amount': [refusal]})
        if payment.status == Payment.Status.SUCCESSFUL:
            paid_after = Decimal(enrollment.total_paid) - payment.amount + new
            if paid_after < enrollment.refunds_total:
                raise ValidationError({'amount': [
                    f'The refunds ({_npr(enrollment.refunds_total)}) would be more than what was paid. '
                    'Check the amount.',
                ]})


# ---------------------------------------------------------------- actions


def _lock_payment(pk):
    """The payment and its enrollment, locked and read again, or None when it was deleted."""
    payment = Payment.objects.select_for_update().filter(pk=pk).first()
    if payment is not None:
        # Locked too, so another payment can't take the same room while this one is checked.
        payment.enrollment = services._lock(payment.enrollment)
    return payment


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for a correction. Nothing changes until someone else approves it."""
    if not can(actor, ASK):
        raise PermissionDenied('You can’t ask for payment corrections.')
    payment = _lock_payment(payment.pk)
    if payment is None:
        raise services.ActionRefused('This payment was deleted.')
    before, after = _diff(payment, data)
    check(payment, after)
    if not after:
        raise services.ActionRefused('Nothing changed. Change a value first.')
    if PaymentChange.objects.filter(payment=payment, status=Status.PENDING).exists():
        raise services.ActionRefused('A correction of this payment is already waiting for approval.')
    change = PaymentChange.objects.create(
        payment=payment, enrollment=payment.enrollment, snapshot=_snapshot(payment),
        before=before, after=after, reason=reason.strip(), requested_by=actor,
    )
    transaction.on_commit(lambda: _notify_approvers(change))
    return change


def _apply(change, payment, actor):
    after = change.after
    for field in FIELDS:
        if field in after:
            value = after[field]
            if field == 'amount':
                value = Decimal(value)
            elif field == 'payment_date':
                value = parse_datetime(value)
            setattr(payment, 'account_id' if field == 'account' else field, value)
    payment.save(update_fields=[field for field in FIELDS if field in after])
    _decide(change, Status.APPROVED, actor)

    people = {
        'requested_by': change.requested_by.name if change.requested_by else None,
        'approved_by': actor.name,
    }
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=change.reason,
        performed_by=actor,
        before={'payment': payment.id, **_for_history(change.before), **people},
        after={'payment': payment.id, **_for_history(after), **people},
    )
    if payment.status == Payment.Status.SUCCESSFUL and NEW_RECEIPT & set(after):
        services.cancel_receipts(payment, reason=f'Payment corrected: {change.reason}', user=actor)
        services.reissue_receipt(payment, user=actor)


def _for_history(values):
    """Values as history rows keep them: an account by name, with its id beside it."""
    values = dict(values)
    if 'account' in values:
        values['account_id'] = values['account']
        values['account'] = values.pop('account_name')
    return values


def _decide(change, decision, actor):
    change.status = decision
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])


def _pending(change):
    """The request, locked and read again. Refused when someone decided it first."""
    change = PaymentChange.objects.select_for_update().get(pk=change.pk)
    if change.status == Status.OUTDATED:
        raise services.ActionRefused(OUTDATED)
    if change.status != Status.PENDING:
        raise services.ActionRefused(f'This correction was already {change.get_status_display().lower()}.')
    return change


OUTDATED = 'This request is outdated: the payment was changed, voided or deleted after it was asked. Ask again if it is still wrong.'


def outdate(payment):
    """The payment is going away (void, delete): a request waiting on it can't be applied any more."""
    for change in PaymentChange.objects.select_for_update().filter(payment=payment, status=Status.PENDING):
        _decide(change, Status.OUTDATED, None)


def _check_can_decide(change, actor):
    if not can(actor, APPROVE):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    if not can_decide(actor, change):
        raise PermissionDenied('You asked for this correction, so someone else has to approve or reject it.')


def approve(change, *, actor):
    """Apply the correction, or mark it outdated when the payment is not as it was."""
    _check_can_decide(change, actor)
    with transaction.atomic():
        payment = _lock_payment(change.payment_id)
        change = _pending(change)
        outdated = payment is None or _snapshot(payment) != change.snapshot
        if outdated:
            _decide(change, Status.OUTDATED, None)
        else:
            check(payment, change.after)
            _apply(change, payment, actor)
            transaction.on_commit(lambda: _notify_requester(change))
    if outdated:
        # Raised out here: an error inside the block would undo the new status.
        raise services.ActionRefused(OUTDATED)
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    _check_can_decide(change, actor)
    reason = str(reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Say why it is rejected.']})
    change = _pending(change)
    change.reject_reason = reason
    _decide(change, Status.REJECTED, actor)
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def cancel(change, *, actor):
    """The person who asked takes the request back."""
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this request.')
    change = _pending(change)
    _decide(change, Status.CANCELLED, actor)
    return change


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    return change.enrollment.course.workspace_id


def _link(change):
    return f'/leads/{change.enrollment.lead_id}?enrollment={change.enrollment_id}'


def approvers(change):
    """Active users who can approve it and open its workspace, but not the person who asked."""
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
            link='/payment-corrections',
        )


def _notify_requester(change):
    change = PaymentChange._base_manager.select_related(
        'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    lead = change.enrollment.lead
    decided = 'approved and applied' if change.status == Status.APPROVED else 'rejected'
    message = f'{change.decided_by.name if change.decided_by else "Someone"} {decided} your correction of a payment of {lead.display_name}.'
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=_workspace_id(change),
        recipient=change.requested_by,
        title=f'Payment correction {"approved" if change.status == Status.APPROVED else "rejected"}',
        message=message,
        link=_link(change),
    )


# ---------------------------------------------------------------- API


class RequestChangeSerializer(serializers.Serializer):
    """POST …/payments/{id}/request-change/: only the fields to change, and a reason."""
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

    def validate_payment_date(self, value):
        refusal = services.payment_date_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the payment is wrong.')
        return value.strip()


class PaymentChangeSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    # Null once the payment was deleted.
    payment_amount = serializers.DecimalField(
        source='payment.amount', max_digits=12, decimal_places=2, read_only=True, default=None,
    )
    payment_status = serializers.CharField(source='payment.status', read_only=True, default=None)
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    summary = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()

    class Meta:
        model = PaymentChange
        fields = [
            'id', 'payment', 'enrollment', 'lead', 'lead_name', 'course_name', 'payment_amount', 'payment_status',
            'before', 'after', 'summary', 'reason', 'status', 'status_display',
            'requested_by', 'requested_by_name', 'decided_by', 'decided_by_name', 'decided_at', 'reject_reason',
            'created_at', 'can_decide', 'can_cancel',
        ]
        read_only_fields = fields

    def _user(self):
        request = self.context.get('request')
        return request.user if request else None

    def get_summary(self, change):
        return summary(change.before, change.after)

    def get_can_decide(self, change):
        return change.status == Status.PENDING and can_decide(self._user(), change)

    def get_can_cancel(self, change):
        user = self._user()
        return change.status == Status.PENDING and user is not None and change.requested_by_id == user.pk


def _short(change):
    return {
        'id': change.id, 'summary': summary(change.before, change.after), 'reason': change.reason,
        'requested_by': change.requested_by_id,
        'requested_by_name': change.requested_by.name if change.requested_by else None,
        'created_at': change.created_at,
        'decided_by_name': change.decided_by.name if change.decided_by else None,
        'decided_at': change.decided_at, 'reject_reason': change.reject_reason,
    }


# These three read payment.changes.all(), newest first, so lists prefetch it.


def pending_change_of(payment):
    """The correction waiting on a payment, or None."""
    return next((_short(c) for c in payment.changes.all() if c.status == Status.PENDING), None)


def last_correction_of(payment):
    """The newest correction that was applied, or None."""
    applied = [c for c in payment.changes.all() if c.status == Status.APPROVED]
    return _short(max(applied, key=lambda c: c.decided_at)) if applied else None


def rejected_change_of(payment, user):
    """The user's newest request on this payment when it was rejected, or None."""
    mine = next((c for c in payment.changes.all() if c.requested_by_id == user.pk), None)
    return _short(mine) if mine is not None and mine.status == Status.REJECTED else None


class PaymentChangeFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    payment = filters.NumberFilter(field_name='payment_id')
    enrollment = filters.NumberFilter(field_name='enrollment_id')
    lead = filters.NumberFilter(field_name='enrollment__lead_id')
    mine = filters.BooleanFilter(method='filter_mine')

    class Meta:
        model = PaymentChange
        fields = ['status', 'payment', 'enrollment', 'lead']

    def filter_mine(self, queryset, name, value):
        if value:
            return queryset.filter(requested_by=self.request.user)
        return queryset


class PaymentChangeViewSet(ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Payment corrections: the ones waiting and the record of past ones.

    GET  payment-changes/?status=pending&lead=&enrollment=&payment=
    GET  payment-changes/?mine=true      what I asked for (lead.change_payment)
    POST payment-changes/{id}/approve/   applies it
    POST payment-changes/{id}/reject/    {"reason": "..."}
    POST payment-changes/{id}/cancel/    the person who asked, while it waits

    All but mine and cancel need lead.approve_paymentchangerequest.
    """
    read_perm = APPROVE
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter

    def read_right(self):
        # People who ask follow their own requests without seeing the inbox.
        if self.action == 'list' and self.request.query_params.get('mine') == 'true':
            return (ASK, APPROVE)
        return super().read_right()

    def get_queryset(self):
        return PaymentChange.objects.select_related(
            'payment', 'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
        )

    def get_permissions(self):
        if self.action in ('approve', 'reject'):
            return [IsAuthenticated(), needs(APPROVE)()]
        return [IsAuthenticated()]

    def _reply(self, change):
        return Response(self.get_serializer(self.get_queryset().get(pk=change.pk)).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, *args, **kwargs):
        return self._reply(approve(self.get_object(), actor=request.user))

    @action(detail=True, methods=['post'])
    def reject(self, request, *args, **kwargs):
        return self._reply(reject(self.get_object(), reason=request.data.get('reason'), actor=request.user))

    @action(detail=True, methods=['post'])
    def cancel(self, request, *args, **kwargs):
        return self._reply(cancel(self.get_object(), actor=request.user))
