"""Payment correction requests and decisions.

Requesters need lead.change_payment. A different user with
lead.approve_paymentchangerequest approves or rejects each request. Only one request may
wait per payment. Amounts and relevant values are checked again on approval.

Changes to receipt fields replace a successful payment's receipt. Notes
retain it. All approved changes are recorded in enrollment history.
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

ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# What a receipt shows: a change to amount or date makes a new receipt.
ON_RECEIPT = {'amount', 'payment_date'}
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChange.Status


def can_edit(user):
    return can(user, APPROVE)


def can_ask(user):
    return can(user, ASK)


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
    from apps.lead.models import Enrollment

    payment = Payment._base_manager.select_for_update().get(pk=payment.pk)
    Enrollment._base_manager.select_for_update().get(pk=payment.enrollment_id)
    return payment


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Create a correction request for a separate approver."""
    if not can_ask(actor):
        raise PermissionDenied('You can’t edit payments or ask for an edit.')
    payment = _lock(payment)
    before, after = _diff(payment, data)
    if not after:
        raise ValidationError('Nothing changed. Change a value first.')
    if PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        raise ValidationError('An edit of this payment is already waiting. Approve or reject it first.')
    check(payment, after)
    change = PaymentChange.objects.create(
        payment=payment, workspace_id=payment.enrollment.course.workspace_id,
        payment_snapshot={
            'payment': payment.pk, 'enrollment': payment.enrollment_id,
            'lead': payment.enrollment.lead_id, 'lead_name': payment.enrollment.lead.display_name,
            'course_name': payment.enrollment.course.name, 'payment_amount': str(payment.amount),
            'payment_status': payment.status,
        },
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
    from apps.lead.services import _make_receipt

    for receipt in payment.invoices.filter(status='active'):
        cancel_invoice(receipt, reason=f'Payment edited: {reason}', user=actor)
    _make_receipt(payment, user=actor)


def _pending(change):
    change = PaymentChange._base_manager.select_for_update().get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ValidationError(f'This edit was already {change.get_status_display().lower()}.')
    return change


def mark_outdated(change, reason):
    change.status = Status.OUTDATED
    change.reject_reason = reason
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'reject_reason', 'decided_at'])
    transaction.on_commit(lambda: _notify_requester(change.pk))
    return change


def expire_pending(payment, reason):
    pending = PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING)
    ids = list(pending.values_list('pk', flat=True))
    pending.update(
        status=Status.OUTDATED, reject_reason=reason, decided_at=timezone.now(),
    )
    for pk in ids:
        transaction.on_commit(lambda pk=pk: _notify_requester(pk))


@transaction.atomic
def approve(change, *, actor):
    if not can_edit(actor):
        raise PermissionDenied('You can’t approve payment corrections.')
    payment = _lock(change.payment) if change.payment_id else None
    change = _pending(change)
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('A different person must decide this correction.')
    if payment is None:
        return mark_outdated(change, 'The payment was deleted.')
    if change.payment_snapshot.get('payment_status', payment.status) != payment.status:
        return mark_outdated(change, 'The payment status changed after this request.')
    if Decimal(change.payment_snapshot.get('payment_amount', str(payment.amount))) != payment.amount:
        return mark_outdated(change, 'The payment amount changed after this request.')
    for field, old in change.before.items():
        if field != 'account_name' and _value(payment, field) != old:
            return mark_outdated(change, 'The payment changed after this request.')
    try:
        check(payment, change.after)
    except ValidationError:
        return mark_outdated(change, 'The payment or available balance changed after this request.')
    _apply(change, payment, actor)
    transaction.on_commit(lambda: _notify_requester(change.pk))
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    if not can_edit(actor):
        raise PermissionDenied('You can’t reject payment edits.')
    change = _pending(change)
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('A different person must decide this correction.')
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError({'reason': ['Say why this correction is rejected.']})
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason.strip()
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    transaction.on_commit(lambda: _notify_requester(change.pk))
    return change


@transaction.atomic
def cancel(change, *, actor):
    change = _pending(change)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can cancel this edit.')
    change.status = Status.CANCELLED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    return change.workspace_id


def _link(change):
    snapshot = change.payment_snapshot
    return f'/leads/{snapshot["lead"]}?enrollment={snapshot["enrollment"]}'


def approvers(change):
    """Active users who can approve the edit and open its workspace: the super admin and holders of the edit right."""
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
        'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by',
    ).filter(pk=change.pk).first()
    if not change or not change.payment_id or change.status != Status.PENDING:
        return
    lead = change.payment.enrollment.lead
    who = change.requested_by.name if change.requested_by else 'Someone'
    for user in approvers(change):
        Notification._base_manager.create(
            workspace_id=_workspace_id(change),
            recipient=user,
            title='Payment edit to approve',
            message=f'{who} asked to edit a payment of {lead.display_name}: '
                    f'{"; ".join(summary(change.before, change.after))}. Reason: {change.reason}',
            link=_link(change),
        )


def _notify_requester(change_id):
    change = PaymentChange._base_manager.select_related(
        'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
    ).filter(pk=change_id).first()
    if not change:
        return
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    lead_name = change.payment_snapshot.get('lead_name', 'the student')
    decided = {
        Status.APPROVED: 'approved and applied',
        Status.REJECTED: 'rejected',
        Status.OUTDATED: 'marked outdated',
    }.get(change.status)
    if not decided:
        return
    message = f'{change.decided_by.name if change.decided_by else "The system"} {decided} your edit of a payment of {lead_name}.'
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=_workspace_id(change),
        recipient=change.requested_by,
        title=f'Payment edit {change.status}',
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

    def validate_payment_date(self, value):
        from apps.lead.services import payment_date_refusal

        refusal = payment_date_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the payment is edited.')
        return value.strip()


class PaymentChangeSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    enrollment = serializers.SerializerMethodField()
    lead = serializers.SerializerMethodField()
    lead_name = serializers.SerializerMethodField()
    course_name = serializers.SerializerMethodField()
    payment_amount = serializers.SerializerMethodField()
    payment_status = serializers.SerializerMethodField()
    payment = serializers.SerializerMethodField()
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

    def get_payment(self, change):
        return change.payment_id or change.payment_snapshot.get('payment')

    def _context_value(self, change, key):
        return change.payment_snapshot.get(key)

    def get_enrollment(self, change):
        return self._context_value(change, 'enrollment')

    def get_lead(self, change):
        return self._context_value(change, 'lead')

    def get_lead_name(self, change):
        return self._context_value(change, 'lead_name')

    def get_course_name(self, change):
        return self._context_value(change, 'course_name')

    def get_payment_amount(self, change):
        return self._context_value(change, 'payment_amount')

    def get_payment_status(self, change):
        return self._context_value(change, 'payment_status')

    def _user(self):
        request = self.context.get('request')
        return request.user if request else None

    def get_summary(self, change):
        return summary(change.before, change.after)

    def get_can_decide(self, change):
        return (change.status == Status.PENDING and self._user() is not None
                and change.requested_by_id != self._user().pk and can_edit(self._user()))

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


def latest_rejection_of(payment, user):
    if not user or not user.is_authenticated:
        return None
    latest = next(iter(payment.changes.all()), None)
    if latest and latest.status == Status.REJECTED and latest.requested_by_id == user.pk:
        return {'id': latest.pk, 'reason': latest.reject_reason}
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
    """Payment edits: the ones waiting and the record of past ones.

    GET  payment-changes/?status=pending&lead=&enrollment=&payment=&mine=true
    POST payment-changes/{id}/approve/   (lead.approve_paymentchangerequest) applies it
    POST payment-changes/{id}/reject/    (lead.approve_paymentchangerequest) {"reason": "..."}
    POST payment-changes/{id}/cancel/    the person who asked, while it waits
    """
    # The default collection is the approval inbox. The dynamic read_right()
    # below also permits a requester to list their own changes with mine=true.
    read_perm = APPROVE
    read_perms = {'retrieve': 'lead.view_payment'}
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter
    permission_classes = [IsAuthenticated]

    def read_right(self):
        # The full corrections inbox belongs to approvers. Requesters can still
        # inspect their own requests, and payment readers can inspect one
        # payment's correction history from that payment.
        if self.action == 'list':
            if self.request.query_params.get('mine') == 'true' or self.request.query_params.get('payment'):
                return 'lead.view_payment'
            return APPROVE
        if self.action == 'retrieve':
            return 'lead.view_payment'
        return self.read_perm

    def get_queryset(self):
        return PaymentChange.objects.select_related(
            'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
        )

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


def edit_reply(change, payment_data, request):
    """Return the submitted correction and current payment."""
    applied = change.status == Status.APPROVED
    return Response(
        {
            'applied': applied,
            'change': PaymentChangeSerializer(change, context={'request': request}).data,
            'payment': payment_data,
        },
        status=status.HTTP_200_OK if applied else status.HTTP_202_ACCEPTED,
    )
