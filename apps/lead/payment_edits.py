"""Editing a payment (requirement 20).

A payment's amount, date, account, reference and note can change, with a
reason. Every edit is kept as a PaymentChange:

- Someone with lead.change_payment or lead.add_paymentchange asks for the
  edit. It always waits, and they can cancel it while it does.
- Someone else with lead.approve_paymentchangerequest approves it, and it is
  applied then, or rejects it. Nobody decides their own edit, not even the
  super admin: every edit needs two people.
- One edit at a time: while one waits, the payment can't be edited.
- If the payment is changed, voided or deleted while the edit waits, the edit
  becomes outdated: it can't be applied any more.

Only pending and successful payments can be edited. A payment made online
(Fonepay) keeps its amount and account. The new amount is checked like a new
payment: it can't be more than what is left to pay, and a successful payment
can't drop below what was refunded.

When a successful payment's amount, date or account changes, its receipt is
cancelled and a new one (new number) is made and emailed, as with "New
receipt". The enrollment's history gets a "Payment corrected" row.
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
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.permissions import ReadRights, can, needs
from apps.lead.models import EnrollmentHistory, Notification, OnlinePayment, Payment, PaymentAccount, PaymentChange
from apps.global_config.pagination import CustomPagination

ASK = ('lead.change_payment', 'lead.add_paymentchange')
APPROVE = 'lead.approve_paymentchangerequest'
FIELDS = ['amount', 'payment_date', 'account', 'transaction_reference', 'notes']
# A change to one of these makes a new receipt. The account is there because the
# receipt shows it as the payment method. A new reference keeps the receipt: its
# PDF is made when opened, so it shows the new one.
NEW_RECEIPT_FOR = {'amount', 'payment_date', 'account'}
EDITABLE = (Payment.Status.PENDING, Payment.Status.SUCCESSFUL)
LABELS = {
    'amount': 'Amount', 'payment_date': 'Date', 'account': 'Account',
    'transaction_reference': 'Reference', 'notes': 'Note',
}
Status = PaymentChange.Status


def can_approve(user):
    return can(user, APPROVE)


def _is_own(change, user):
    return change.requested_by_id == user.pk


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
    """(before, after): every value as it is now, and the new ones of the fields that change."""
    before = {field: _value(payment, field) for field in FIELDS}
    before['account_name'] = payment.account_name
    after = {}
    for field in FIELDS:
        if field not in data:
            continue
        new = _new_value(field, data[field])
        old = before[field]
        if field == 'payment_date' and old and new:
            from django.utils.dateparse import parse_datetime

            if parse_datetime(old) == parse_datetime(new):
                continue
        if new != old:
            after[field] = new
    if 'account' in after:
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
    if payment.status not in EDITABLE:
        raise ValidationError(f'A {payment.get_status_display().lower()} payment can’t be corrected.')
    if _is_online(payment) and ({'amount', 'account'} & set(after)):
        raise ValidationError('This payment was made online (Fonepay): its amount and account can’t change.')
    if 'account' in after:
        account = PaymentAccount.objects.filter(pk=after['account']).first()
        if account is None or not account.is_active:
            raise ValidationError({'account': ['Pick an account in use.']})
    if 'amount' in after:
        from apps.lead.services import payment_refusal

        new = Decimal(after['amount'])
        enrollment = payment.enrollment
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


def _lock(payment_id):
    """The payment and its enrollment, both locked, or None once deleted.

    Recording a payment locks the enrollment too, so no other payment can come
    in between the amount check and the save. Always lock the payment before
    its edit, as void and delete do, so that two people can't block each other.
    """
    return Payment._base_manager.select_for_update().select_related('enrollment').filter(pk=payment_id).first()


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for an edit of the payment. It waits until someone else approves it."""
    if not can(actor, ASK):
        raise PermissionDenied('You can’t ask for a payment correction.')
    payment = _lock(payment.pk)
    if payment is None:
        raise NotFound()
    before, after = _diff(payment, data)
    if not after:
        raise ValidationError('Nothing changed. Change a value first.')
    if PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).exists():
        raise ValidationError('A correction of this payment is already waiting. It has to be decided or withdrawn first.')
    check(payment, after)
    change = PaymentChange.objects.create(
        enrollment=payment.enrollment, payment=payment, before=before, after=after,
        reason=reason.strip(), requested_by=actor,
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
    people = f'Approved by {actor.name}.'
    if change.requested_by_id:
        people = f'Asked by {change.requested_by.name}, approved by {actor.name}.'
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.EDIT_PAYMENT,
        reason=f'{"; ".join(lines)}. {people} Reason: {change.reason}',
        performed_by=actor,
        before={'payment': payment.id, **{field: change.before.get(field) for field in after}},
        after={'payment': payment.id, **after},
    )
    if payment.status == Payment.Status.SUCCESSFUL and NEW_RECEIPT_FOR & set(after):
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


def _check_can_decide(change, actor):
    if not can_approve(actor):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    # Compares people, not rights: the super admin has every right.
    if _is_own(change, actor):
        raise PermissionDenied('You can’t approve or reject your own correction. Someone else has to.')


def _is_outdated(change, payment):
    """The payment is gone, can't be edited any more, or isn't as it was when this was asked."""
    if payment is None or payment.status not in EDITABLE:
        return True
    return any(_value(payment, field) != change.before[field] for field in FIELDS if field in change.before)


def mark_outdated(payment):
    """Close the payment's waiting edit. Call with the payment locked, in the same transaction."""
    PaymentChange._base_manager.filter(payment=payment, status=Status.PENDING).update(
        status=Status.OUTDATED, decided_at=timezone.now(),
    )


def approve(change, *, actor):
    _check_can_decide(change, actor)
    change = _approve_or_outdate(change, actor)
    # Raised out here, after the transaction: inside, it would undo the new status too.
    if change.status == Status.OUTDATED:
        raise ValidationError('The payment changed since this was asked, so this correction is outdated. Ask again.')
    return change


@transaction.atomic
def _approve_or_outdate(change, actor):
    payment = _lock(change.payment_id)
    change = _pending(change)
    if _is_outdated(change, payment):
        change.status = Status.OUTDATED
        change.decided_at = timezone.now()
        change.save(update_fields=['status', 'decided_at'])
        return change
    check(payment, change.after)
    _apply(change, payment, actor)
    transaction.on_commit(lambda: _notify_requester(change))
    return change


@transaction.atomic
def reject(change, *, reason, actor):
    _check_can_decide(change, actor)
    reason = str(reason or '').strip()
    if not reason:
        raise ValidationError({'reason': ['Say why you are rejecting this correction.']})
    change = _pending(change)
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
    if not _is_own(change, actor):
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    change.status = Status.CANCELLED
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
    """Active users who can approve the edit and open its workspace, without the person who asked."""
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
        'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=change.pk)
    if change.requested_by is None:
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
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    # Empty once the payment was deleted.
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
        user = self._user()
        return change.status == Status.PENDING and can_approve(user) and not _is_own(change, user)

    def get_can_cancel(self, change):
        user = self._user()
        return change.status == Status.PENDING and user is not None and _is_own(change, user)


# What a payment says about its edits. These read payment.changes.all(), newest
# first, so a list that prefetches it runs no query per payment.


def _short(change):
    """An edit as shown on its payment, or None."""
    if change is None:
        return None
    return {
        'id': change.id, 'after': change.after, 'summary': summary(change.before, change.after),
        'reason': change.reason, 'requested_by': change.requested_by_id,
        'requested_by_name': change.requested_by.name if change.requested_by else None,
        'decided_by_name': change.decided_by.name if change.decided_by else None,
        'reject_reason': change.reject_reason,
        'created_at': change.created_at,
    }


def _newest(payment, status):
    return next((change for change in payment.changes.all() if change.status == status), None)


def pending_change_of(payment):
    """The edit waiting on a payment, or None."""
    return _short(_newest(payment, Status.PENDING))


def latest_correction_of(payment):
    """The last edit applied to a payment, or None."""
    return _short(_newest(payment, Status.APPROVED))


def my_rejected_change_of(payment, user):
    """The user's own last edit of a payment if it was rejected, or None. Asking again clears it."""
    mine = next((change for change in payment.changes.all() if _is_own(change, user)), None)
    return _short(mine) if mine and mine.status == Status.REJECTED else None


def edit_count_of(payment):
    return sum(1 for change in payment.changes.all() if change.status == Status.APPROVED)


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
    """Payment edits: the ones waiting and the record of past ones.

    Approvers see them all. Others see the ones they asked for, and the
    approved ones, which are part of a payment's record.

    GET  payment-changes/?status=pending&lead=&enrollment=&payment=&mine=true
    POST payment-changes/{id}/approve/   (lead.approve_paymentchangerequest) applies it; not your own
    POST payment-changes/{id}/reject/    (lead.approve_paymentchangerequest) {"reason": "..."}; not your own
    POST payment-changes/{id}/cancel/    the person who asked, while it waits
    """
    read_perm = ('lead.view_payment', APPROVE)
    serializer_class = PaymentChangeSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeFilter

    def get_permissions(self):
        if self.action in ('approve', 'reject'):
            return [IsAuthenticated(), needs(APPROVE)()]
        return [IsAuthenticated()]

    def get_queryset(self):
        changes = PaymentChange.objects.select_related(
            'payment', 'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
        )
        if can_approve(self.request.user):
            return changes
        return changes.filter(Q(requested_by=self.request.user) | Q(status=Status.APPROVED))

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
    """The answer to POST …/payments/{id}/edit/: 202, as the edit waits for an approval."""
    return Response(
        {
            'change': PaymentChangeSerializer(change, context={'request': request}).data,
            'payment': payment_data,
        },
        status=status.HTTP_202_ACCEPTED,
    )
