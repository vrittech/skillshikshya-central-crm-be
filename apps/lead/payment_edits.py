"""Payment correction requests.

A payment's amount, date, account, reference and note can change, with a
reason. Every request is kept as a PaymentChange:

- Someone with lead.change_payment asks for the correction.
- A different person with lead.approve_paymentchangerequest approves or
  rejects it. The requester can withdraw it while it waits.
- One request at a time: while one waits, the payment can't be asked about
  again.
- A request becomes Outdated when the payment changes, is voided or is
  deleted before it is approved.

Only pending and successful payments can be edited. A payment made online
(Fonepay) keeps its amount and account. The new amount is checked like a new
payment: it can't be more than what is left to pay, and a successful payment
can't drop below what was refunded.

When a successful payment's amount or date changes, its receipt is cancelled
and a new one (new number) is made. A reference or note change keeps it. The
enrollment's history gets a "Payment corrected" row.
"""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_filters import rest_framework as filters
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.permissions import ReadRights, can, needs
from apps.lead.models import (
    Enrollment, EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount, PaymentChange,
)
from apps.global_config.pagination import CustomPagination

ASK = 'lead.change_payment'
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# A change to the amount or date makes a new receipt. A reference or note change keeps it.
ON_RECEIPT = {'amount', 'payment_date'}
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChange.Status


def can_edit(user):
    """May approve or reject a correction request."""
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


def _payment_values(payment):
    """The whole payment state a correction was asked against."""
    values = {field: _value(payment, field) for field in FIELDS}
    values['status'] = payment.status
    return values


def _snapshot(payment):
    """What the inbox needs to show even if the payment is deleted later."""
    enrollment = payment.enrollment
    return {
        'payment': payment.pk,
        'enrollment': enrollment.pk,
        'workspace': enrollment.course.workspace_id,
        'lead': enrollment.lead_id,
        'lead_name': enrollment.lead.display_name,
        'course_name': enrollment.course.name,
        'payment_amount': str(payment.amount),
        'payment_status': payment.status,
        'values': _payment_values(payment),
    }


def _stale_reason(change, payment):
    """Why the payment no longer matches what the requester saw, or None."""
    snapshot = change.payment_snapshot or {}
    if change.payment_id != payment.pk:
        return 'The payment changed after this request was made.'
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        return f'The payment is now {payment.get_status_display().lower()}.'
    if snapshot.get('values'):
        if snapshot['values'] != _payment_values(payment):
            return 'The payment changed after this request was made.'
        return None
    # Requests made before the snapshot field was added only stored the changed
    # fields. Check those, and the status when it was recorded.
    for field, old in change.before.items():
        if field != 'account_name' and _value(payment, field) != old:
            return 'The payment changed after this request was made.'
    if snapshot.get('payment_status') and snapshot['payment_status'] != payment.status:
        return 'The payment changed after this request was made.'
    return None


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
        from apps.lead.services import payment_refusal

        refusal = payment_refusal(enrollment, new, leave_out=payment)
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


def _lock(payment):
    payment = Payment._base_manager.select_for_update().select_related(
        'enrollment__lead', 'enrollment__course',
    ).get(pk=payment.pk)
    Enrollment._base_manager.select_for_update().get(pk=payment.enrollment_id)
    return payment


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Create a correction request. A different person must approve it."""
    if not can_ask(actor):
        raise PermissionDenied('You can’t request a correction to a payment.')
    payment = _lock(payment)
    before, after = _diff(payment, data)
    if not after:
        raise ValidationError('Nothing changed. Change a value first.')
    if PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        raise ValidationError('A correction for this payment is already waiting. Approve or reject it first.')
    check(payment, after)
    change = PaymentChange.objects.create(
        payment=payment,
        workspace_id=payment.enrollment.course.workspace_id,
        payment_snapshot=_snapshot(payment),
        before=before,
        after=after,
        reason=reason.strip(),
        requested_by=actor,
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
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=f'{"; ".join(lines)}. {change.reason}{asked} Approved by {actor.name}.',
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
        cancel_invoice(receipt, reason=f'Payment corrected: {reason}', user=actor)
    _make_receipt(payment, user=actor)


def _pending(change):
    change = PaymentChange._base_manager.select_for_update().get(pk=change.pk)
    if change.status != Status.PENDING:
        raise ValidationError(f'This correction was already {change.get_status_display().lower()}.')
    return change


def _refusal_text(exc):
    if hasattr(exc, 'message_dict'):
        return ' '.join(message for messages in exc.message_dict.values() for message in messages)
    return ' '.join(getattr(exc, 'messages', [str(exc)]))


def mark_outdated(change, reason):
    """Stop a waiting request because its payment is no longer what was asked against."""
    change.status = Status.OUTDATED
    change.reject_reason = reason
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'reject_reason', 'decided_at'])
    transaction.on_commit(lambda: _notify_requester(change))
    return change


def expire_pending(payment, reason):
    """Mark every waiting correction for this payment Outdated."""
    for change in PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING):
        mark_outdated(change, reason)


def _locked_request_and_payment(change):
    """Lock the payment before the request, the same order ask and void use."""
    payment_id = PaymentChange._base_manager.filter(pk=change.pk).values_list('payment_id', flat=True).first()
    payment = None
    if payment_id is not None:
        try:
            payment = _lock(Payment._base_manager.get(pk=payment_id))
        except Payment.DoesNotExist:
            payment = None
    change = PaymentChange._base_manager.select_for_update().get(pk=change.pk)
    return change, payment


@transaction.atomic
def approve(change, *, actor):
    if not can_edit(actor):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    change, payment = _locked_request_and_payment(change)
    if change.status != Status.PENDING:
        raise ValidationError(f'This correction was already {change.get_status_display().lower()}.')
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('You can’t approve a correction you asked for.')
    if payment is None or change.payment_id is None:
        return mark_outdated(change, 'The payment was deleted.')
    stale = _stale_reason(change, payment)
    if stale:
        return mark_outdated(change, stale)
    try:
        check(payment, change.after)
    except ValidationError as refused:
        return mark_outdated(
            change,
            _refusal_text(refused) or 'The payment or the amount left changed after this request was made.',
        )
    _apply(change, payment, actor)
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    if not can_edit(actor):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    change = _pending(change)
    if change.requested_by_id == actor.pk:
        raise PermissionDenied('You can’t reject a correction you asked for.')
    reason = (reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Give a reason for rejecting this correction.']})
    change.status = Status.REJECTED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.reject_reason = reason
    change.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason'])
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def cancel(change, *, actor):
    change = _pending(change)
    if change.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this correction request.')
    change.status = Status.CANCELLED
    change.decided_by = actor
    change.decided_at = timezone.now()
    change.save(update_fields=['status', 'decided_by', 'decided_at'])
    return change


# ---------------------------------------------------------------- notices


def _workspace_id(change):
    if change.workspace_id:
        return change.workspace_id
    return (change.payment_snapshot or {}).get('workspace')


def _link(change):
    snapshot = change.payment_snapshot or {}
    lead_id = change.payment.enrollment.lead_id if change.payment_id else snapshot.get('lead')
    enrollment_id = change.payment.enrollment_id if change.payment_id else snapshot.get('enrollment')
    return f'/leads/{lead_id}?enrollment={enrollment_id}'


def approvers(change):
    """Active users who can decide a correction in its workspace, not the person who asked."""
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
    ).get(pk=change.pk)
    snapshot = change.payment_snapshot or {}
    lead_name = change.payment.enrollment.lead.display_name if change.payment_id else snapshot.get('lead_name', 'a student')
    who = change.requested_by.name if change.requested_by else 'Someone'
    for user in approvers(change):
        Notification._base_manager.create(
            workspace_id=_workspace_id(change),
            recipient=user,
            title='Payment correction to approve',
            message=f'{who} asked to correct a payment of {lead_name}: '
                    f'{"; ".join(summary(change.before, change.after))}. Reason: {change.reason}',
            link=_link(change),
        )


def _notify_requester(change):
    change = PaymentChange._base_manager.select_related(
        'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None or change.requested_by_id == change.decided_by_id:
        return
    snapshot = change.payment_snapshot or {}
    lead_name = change.payment.enrollment.lead.display_name if change.payment_id else snapshot.get('lead_name', 'a student')
    decisions = {
        Status.APPROVED: ('approved and applied', 'approved'),
        Status.REJECTED: ('rejected', 'rejected'),
        Status.OUTDATED: ('marked outdated', 'outdated'),
        Status.CANCELLED: ('withdrawn', 'withdrawn'),
    }
    decided, title_word = decisions.get(change.status, (change.get_status_display().lower(), 'updated'))
    message = f'{change.decided_by.name if change.decided_by else "Someone"} {decided} your correction of a payment of {lead_name}.'
    if change.reject_reason:
        message += f' Reason: {change.reject_reason}'
    Notification._base_manager.create(
        workspace_id=_workspace_id(change),
        recipient=change.requested_by,
        title=f'Payment correction {title_word}',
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

    def get_enrollment(self, change):
        return change.payment.enrollment_id if change.payment_id else change.payment_snapshot.get('enrollment')

    def get_lead(self, change):
        return change.payment.enrollment.lead_id if change.payment_id else change.payment_snapshot.get('lead')

    def get_lead_name(self, change):
        if change.payment_id:
            return change.payment.enrollment.lead.display_name
        return change.payment_snapshot.get('lead_name')

    def get_course_name(self, change):
        if change.payment_id:
            return change.payment.enrollment.course.name
        return change.payment_snapshot.get('course_name')

    def get_payment_amount(self, change):
        if change.payment_id:
            return str(change.payment.amount)
        return change.payment_snapshot.get('payment_amount')

    def get_payment_status(self, change):
        if change.payment_id:
            return change.payment.status
        return change.payment_snapshot.get('payment_status')

    def get_can_decide(self, change):
        user = self._user()
        if 'can_approve' in self.context:
            may_approve = self.context['can_approve']
        else:
            may_approve = can_edit(user) if user else False
        return (
            change.status == Status.PENDING
            and may_approve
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


def latest_rejection_of(payment, user):
    """The requester's latest rejected correction, so the payment row can show why."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return None
    for change in payment.changes.all():
        if change.status == Status.REJECTED and change.requested_by_id == user.pk:
            return {
                'id': change.id,
                'summary': summary(change.before, change.after),
                'reason': change.reason,
                'reject_reason': change.reject_reason,
                'decided_by_name': change.decided_by.name if change.decided_by else None,
                'decided_at': change.decided_at,
                'created_at': change.created_at,
            }
    return None


def latest_correction_of(payment):
    """The latest approved correction, for the Corrected marker."""
    for change in payment.changes.all():
        if change.status == Status.APPROVED:
            return {
                'id': change.id,
                'summary': summary(change.before, change.after),
                'reason': change.reason,
                'requested_by_name': change.requested_by.name if change.requested_by else None,
                'decided_by_name': change.decided_by.name if change.decided_by else None,
                'decided_at': change.decided_at,
                'created_at': change.created_at,
            }
    return None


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
    """Payment correction requests: the approval inbox and the record of past ones.

    GET  payment-changes/?status=pending&lead=&enrollment=&payment=&mine=true
    POST payment-changes/{id}/approve/   (lead.approve_paymentchangerequest) applies it
    POST payment-changes/{id}/reject/    (lead.approve_paymentchangerequest) {"reason": "..."}
    POST payment-changes/{id}/cancel/    the person who asked, while it waits
    """
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    read_perm = 'lead.approve_paymentchangerequest'
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.action in ('list', 'retrieve', 'approve', 'reject'):
            return [IsAuthenticated(), needs(APPROVE)()]
        return [IsAuthenticated()]

    def get_queryset(self):
        return PaymentChange.objects.select_related(
            'payment__enrollment__lead', 'payment__enrollment__course', 'requested_by', 'decided_by',
        )

    def get_serializer_context(self):
        context = super().get_serializer_context()
        user = self.request.user
        context['can_approve'] = bool(user and user.is_authenticated and can_edit(user))
        return context

    def _reply(self, change):
        change = self.get_queryset().get(pk=change.pk)
        return Response(self.get_serializer(change).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, *args, **kwargs):
        change = approve(self.get_object(), actor=request.user)
        if change.status != Status.APPROVED:
            # The payment changed, or the amount left no longer allows it. The
            # request is now Outdated; say so instead of pretending it applied.
            change = self.get_queryset().get(pk=change.pk)
            return Response(
                {
                    'detail': change.reject_reason or 'This correction can no longer be approved.',
                    'status': change.status,
                    'change': self.get_serializer(change).data,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        return self._reply(change)

    @action(detail=True, methods=['post'])
    def reject(self, request, *args, **kwargs):
        reason = request.data.get('reason') if hasattr(request.data, 'get') else ''
        return self._reply(reject(self.get_object(), reason=reason, actor=request.user))

    @action(detail=True, methods=['post'])
    def cancel(self, request, *args, **kwargs):
        return self._reply(cancel(self.get_object(), actor=request.user))

    @action(detail=True, methods=['post'])
    def withdraw(self, request, *args, **kwargs):
        return self._reply(cancel(self.get_object(), actor=request.user))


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
