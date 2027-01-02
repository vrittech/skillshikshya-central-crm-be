"""Correcting a payment, two-person (US-1, US-3, US-4).

A payment is never edited directly. To fix a wrong amount, date, account,
reference or note, someone asks for a correction, with a reason, and someone
else decides it. Each request is a PaymentChange, built on the same idea as
the sign-in email change (apps.account.email_change):

- Someone with lead.change_payment asks for the correction. It waits.
- Someone else with lead.approve_paymentchangerequest approves it (it is
  applied then) or rejects it with a reason. Nobody can decide their own
  request, not even the super admin; the requester can withdraw it while it
  waits.
- One request at a time: while one waits, the payment can't get another.

Only pending and successful payments can be corrected. A payment made online
(Fonepay) keeps its amount and account. The new amount is checked like a new
payment, both when asked and again at approval (other payments may have come
in since): it can't be more than what is left to pay, and a successful
payment can't drop below what was refunded.

A request is applied in one transaction: the payment changes, the enrollment's
history gets a "Payment corrected" row with both people's names, and when the
amount or date changes the old receipt is cancelled and a new one (new number)
is made and emailed. If any step fails, nothing changes.

An approved correction must match the payment as it was asked. If the payment
changed, was voided or deleted in the meantime (its fields no longer match the
snapshot), approving fails and the request becomes Outdated. Voiding or
deleting a payment with a waiting request also makes the request Outdated.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django_filters import rest_framework as filters
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.permissions import ReadRights, can
from apps.lead.models import EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount, PaymentChange
from apps.global_config.pagination import CustomPagination

ASK = 'lead.change_payment'                      # ask to correct a payment
APPROVE = 'lead.approve_paymentchangerequest'    # approve or reject the request
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# What a receipt shows: a change to one of these makes a new receipt.
ON_RECEIPT = {'amount', 'payment_date', 'account', 'transaction_reference'}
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


def _diff(payment, data):
    """(before, after) for the fields that change."""
    before, after = {}, {}
    for field in FIELDS:
        if field not in data:
            continue
        new = _new_value(field, data[field])
        old = _value(payment, field)
        if field == 'payment_date' and old and new:
            from django.utils.dateparse import parse_datetime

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


def _is_online(payment):
    return payment.payment_method == Payment.Method.FONEPAY or OnlinePayment._base_manager.filter(
        payment=payment,
    ).exists()


def check(payment, after):
    """Refuse an edit that can't be made to the payment as it is now."""
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ValidationError(f'A {payment.get_status_display().lower()} payment can’t be edited.')
    if _is_online(payment) and ({'amount', 'account'} & set(after)):
        raise ValidationError('This payment was made online (Fonepay): its amount and account can’t change.')
    if 'account' in after:
        account = PaymentAccount.objects.filter(pk=after['account']).first()
        if account is None or not account.is_active:
            raise ValidationError({'account': ['Pick an account in use.']})
    if 'amount' in after:
        new = Decimal(after['amount'])
        enrollment = payment.enrollment
        left = Decimal(enrollment.remaining_amount)
        if payment.status == Payment.Status.SUCCESSFUL:
            left += payment.amount
        left -= enrollment.payments.filter(status=Payment.Status.PENDING).exclude(pk=payment.pk).aggregate(
            total=Sum('amount'),
        )['total'] or 0
        if new > left:
            raise ValidationError({'amount': [f'This is more than what is left to pay ({_npr(max(left, 0))}). Check the amount.']})
        if payment.status == Payment.Status.SUCCESSFUL:
            paid_after = Decimal(enrollment.total_paid) - payment.amount + new
            if paid_after < enrollment.refunds_total:
                raise ValidationError({'amount': [
                    f'The refunds ({_npr(enrollment.refunds_total)}) would be more than what was paid. '
                    'Check the amount.',
                ]})


# ---------------------------------------------------------------- actions


def _lock(payment):
    return Payment._base_manager.select_for_update().select_related('enrollment').get(pk=payment.pk)


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask to correct the payment. It waits for a different person to approve it."""
    if not can_ask(actor):
        raise PermissionDenied('You can’t ask to correct payments.')
    payment = _lock(payment)
    before, after = _diff(payment, data)
    if not after:
        raise ValidationError('Nothing changed. Change a value first.')
    if PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        raise ValidationError('A correction of this payment is already waiting. Approve or reject it first.')
    check(payment, after)
    change = PaymentChange.objects.create(
        payment=payment, before=before, after=after, reason=reason.strip(), requested_by=actor,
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
                from django.utils.dateparse import parse_datetime

                value = parse_datetime(value)
            elif field in ('transaction_reference', 'notes'):
                value = value or None
            setattr(payment, 'account_id' if field == 'account' else field, value)
    payment.save(update_fields=[field for field in FIELDS if field in after])
    change.status = Status.APPROVED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])

    lines = summary(change.before, after)
    asked = ''
    if change.requested_by_id and change.requested_by_id != actor.pk:
        asked = f' Asked by {change.requested_by.name}.'
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.EDIT_PAYMENT,
        reason=f'{"; ".join(lines)}. {change.reason}{asked}',
        performed_by=actor,
        before={'payment': payment.id, **change.before},
        after={'payment': payment.id, **after},
    )
    if payment.status == Payment.Status.SUCCESSFUL and ON_RECEIPT & set(after):
        _new_receipt(payment, reason=change.reason, actor=actor)


def _new_receipt(payment, *, reason, actor):
    from apps.invoices.services import cancel_invoice
    from apps.lead.emails import invoice_again
    from apps.lead.services import _make_receipt

    for receipt in payment.invoices.filter(status='active'):
        cancel_invoice(receipt, reason=f'Payment corrected: {reason}', user=actor)
    invoice_again(_make_receipt(payment, user=actor), user=actor)


def _pending(change):
    change = PaymentChange._base_manager.select_for_update().get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ValidationError(f'This correction was already {change.get_status_display().lower()}.')
    return change


def _snapshot_matches(payment, before):
    """The payment still has the values it had when the correction was asked."""
    for field, old in before.items():
        if field == 'account_name':
            continue
        if _value(payment, field) != old:
            return False
    return True


def _mark(change, status, *, actor=None):
    change.status = status
    if actor is not None:
        change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])


def approve(change, *, actor):
    """Apply an approved correction, safely and by a second person (US-3, US-4)."""
    if not can_approve(actor):
        raise PermissionDenied('You can’t approve payment corrections.')
    outdated = False
    with transaction.atomic():
        change = _pending(change)
        if change.requested_by_id == actor.pk:
            # Two different people, always: nobody approves their own (US-4).
            raise PermissionDenied('You can’t approve your own correction. Someone else must.')
        payment = _lock(change.payment)
        # The payment must be what it was when asked; the amount is checked again
        # because other payments may have come in since (US-3).
        if not _snapshot_matches(payment, change.before):
            _mark(change, Status.OUTDATED, actor=actor)
            outdated = True
        else:
            check(payment, change.after)
            _apply(change, payment, actor)
            transaction.on_commit(lambda: _notify_requester(change))
    if outdated:
        raise ValidationError(
            'The payment changed since this was asked, so this correction is now outdated. '
            'Ask again if it still needs correcting.',
        )
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    if not can_approve(actor):
        raise PermissionDenied('You can’t reject payment corrections.')
    change = _pending(change)
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('You can’t reject your own correction. You can withdraw it instead.')
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Say why the correction is rejected.']})
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def cancel(change, *, actor):
    """Withdraw a waiting request. Only the person who asked can."""
    change = _pending(change)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    change.status = Status.CANCELLED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


def mark_outdated(payment, *, actor=None):
    """Any correction waiting on this payment goes Outdated: the payment was
    voided or is being deleted, so the snapshot can never match again (US-3)."""
    for change in PaymentChange._base_manager.select_for_update().filter(
        payment=payment, status=Status.PENDING,
    ):
        _mark(change, Status.OUTDATED, actor=actor)


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    return change.payment.enrollment.course.workspace_id


def _link(change):
    return f'/leads/{change.payment.enrollment.lead_id}?enrollment={change.payment.enrollment_id}'


def approvers(change):
    """Active users who can decide the correction and open its workspace: the
    super admin and holders of the approve right, never the requester (US-4)."""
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
    change = PaymentChange._base_manager.select_related(
        'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by',
    ).get(pk=change.pk)
    lead = change.payment.enrollment.lead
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
        'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    lead = change.payment.enrollment.lead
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


class EditPaymentSerializer(serializers.Serializer):
    """POST …/payments/{id}/edit/: only the fields to change, and a reason."""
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
    enrollment = serializers.IntegerField(source='payment.enrollment_id', read_only=True)
    lead = serializers.IntegerField(source='payment.enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='payment.enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='payment.enrollment.course.name', read_only=True)
    payment_amount = serializers.DecimalField(source='payment.amount', max_digits=12, decimal_places=2, read_only=True)
    payment_status = serializers.CharField(source='payment.status', read_only=True)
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
        # A second person with the approve right, never the requester (US-4).
        user = self._user()
        return (
            change.status == Status.PENDING
            and can_approve(user)
            and user is not None
            and change.requested_by_id != user.pk
        )

    def get_can_cancel(self, change):
        user = self._user()
        return change.status == Status.PENDING and user is not None and change.requested_by_id == user.pk


def pending_change_of(payment):
    """The edit waiting on a payment, short, or None. Uses the prefetch when there is one."""
    for change in payment.changes.all():
        if change.status == Status.PENDING:
            return {
                'id': change.id, 'after': change.after, 'summary': summary(change.before, change.after),
                'reason': change.reason, 'requested_by': change.requested_by_id,
                'requested_by_name': change.requested_by.name if change.requested_by else None,
                'created_at': change.created_at,
            }
    return None


def edit_count_of(payment):
    return sum(1 for change in payment.changes.all() if change.status == Status.APPROVED)


class PaymentChangeFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    payment = filters.NumberFilter(field_name='payment_id')
    enrollment = filters.NumberFilter(field_name='payment__enrollment_id')
    lead = filters.NumberFilter(field_name='payment__enrollment__lead_id')
    mine = filters.BooleanFilter(method='filter_mine')

    class Meta:
        model = PaymentChange
        fields = ['status', 'payment', 'enrollment', 'lead']

    def filter_mine(self, queryset, name, value):
        if value:
            return queryset.filter(requested_by=self.request.user)
        return queryset


class PaymentChangeViewSet(ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Payment corrections: the inbox of waiting requests and the record of past ones.

    GET  payment-changes/?status=pending&lead=&enrollment=&payment=&mine=true
    GET  payment-changes/waiting-count/  {"count": n} for the menu badge
    POST payment-changes/{id}/approve/   (lead.approve_paymentchangerequest) applies it
    POST payment-changes/{id}/reject/    (lead.approve_paymentchangerequest) {"reason": "..."}
    POST payment-changes/{id}/cancel/    the person who asked withdraws it, while it waits
    """
    read_perm = 'lead.view_payment'
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # Scoped to the current workspace: a request from another workspace is
        # not found (404), never a 403 (US-4). Users without the approve right
        # see only their own requests, so they can read a rejection (US-5).
        from apps.global_config.permissions import is_super_admin
        from apps.workspace.context import current_workspace_id

        qs = PaymentChange.objects.select_related(
            'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
        ).filter(payment__enrollment__course__workspace_id=current_workspace_id())
        user = self.request.user
        if not (is_super_admin(user) or can_approve(user)):
            qs = qs.filter(requested_by=user)
        return qs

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
    def cancel(self, request, *args, **kwargs):
        return self._reply(cancel(self.get_object(), actor=request.user))

    @action(detail=False, methods=['get'], url_path='waiting-count')
    def waiting_count(self, request, *args, **kwargs):
        """How many corrections are waiting in this workspace, for the menu badge (US-2)."""
        return Response({'count': self.get_queryset().filter(status=Status.PENDING).count()})


def edit_reply(change, payment_data, request):
    """The answer to POST …/payments/{id}/edit/: 200 when applied, 202 when it waits."""
    applied = change.status == Status.APPROVED
    return Response(
        {
            'applied': applied,
            'change': PaymentChangeSerializer(change, context={'request': request}).data,
            'payment': payment_data,
        },
        status=status.HTTP_200_OK if applied else status.HTTP_202_ACCEPTED,
    )
