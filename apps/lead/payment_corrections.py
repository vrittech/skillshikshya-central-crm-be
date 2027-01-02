"""Correcting a payment with two people (US-1 to US-4).

Someone with lead.change_payment asks for a payment's amount, date, account,
reference or note to be corrected, with a reason. Nothing changes until
someone else, with lead.approve_paymentchangerequest, approves it. Modelled on
changing a sign-in email (apps.account.email_change):

- Nobody decides their own request, the super admin included.
- One request waits per payment. The person who asked can withdraw it.
- Each request keeps the payment's values as they were. When the payment no
  longer has them, or was voided or deleted, the request is Outdated and can't
  be approved.
- Approving checks the amount again: what is left to pay may have changed.

This is the only way to change those values of one payment. The older addresses
payments/{id}/edit/ and payments/{id}/account/ ask for a correction too.

Who can approve is told when one is asked for, and who asked when it is decided.

What may be corrected, and to what, follows the same rules as a payment edit
(payment_edits.check). Approving adds a "Payment corrected" history row. A new
amount or date also cancels the receipt and makes a new one; another account,
reference or note keeps it.

Locks are always taken payment first, then the request, as voiding and deleting
a payment do. The other order could leave the two waiting for each other.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django_filters import rest_framework as filters
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import ReadRights, can, needs
from apps.lead import payment_edits
from apps.lead.models import EnrollmentHistory, Notification, Payment, PaymentChange, PaymentChangeRequest
from apps.lead.services import ActionRefused, payment_date_refusal, reissue_receipt

ASK = 'lead.change_payment'
DECIDE = payment_edits.DECIDE
FIELDS = payment_edits.FIELDS
# A change to one of these makes a new receipt.
NEW_RECEIPT = {'amount', 'payment_date'}
Status = PaymentChangeRequest.Status


# ---------------------------------------------------------------- values


def _stored(row, name):
    """A value as the row stores it: an account as its id, so a list loads no account per row."""
    return getattr(row, f'{name}_id' if name.endswith('account') else name)


def changes(correction):
    """(before, after) of the fields that change, in the form payment_edits uses."""
    before, after = {}, {}
    for field in FIELDS:
        old, new = _stored(correction, f'original_{field}'), _stored(correction, f'requested_{field}')
        if old != new:
            before[field] = old if field == 'account' else payment_edits._new_value(field, old)
            after[field] = new if field == 'account' else payment_edits._new_value(field, new)
    if 'account' in after:
        before['account_name'] = correction.original_account_name
        after['account_name'] = correction.requested_account_name
    return before, after


def outdated_reason(correction, payment):
    """Why the request no longer fits the payment (None: deleted), or None when it does."""
    if payment is None:
        return 'The payment was deleted since this was asked.'
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        return f'The payment was {payment.get_status_display().lower()} since this was asked.'
    if any((_stored(payment, field) or None) != (_stored(correction, f'original_{field}') or None) for field in FIELDS):
        return 'The payment changed since this was asked.'
    if correction.requested_account_id is None and (
        correction.requested_account_name != correction.original_account_name
    ):
        return f'The account {correction.requested_account_name} was removed since this was asked.'
    return None


# ---------------------------------------------------------------- locks


def _lock_payment(pk):
    """The payment with its enrollment, both locked, so what is left to pay can't move. None when deleted."""
    return Payment._base_manager.select_for_update().select_related('enrollment').filter(pk=pk).first()


def _waiting(correction):
    correction = PaymentChangeRequest._base_manager.select_for_update().get(pk=correction.pk)
    if correction.status != Status.WAITING:
        raise ActionRefused(f'This correction was already {correction.get_status_display().lower()}.')
    return correction


def _close(correction, status, *, actor=None, reject_reason=''):
    correction.status = status
    correction.decided_by = actor
    correction.decided_at = timezone.now()
    correction.reject_reason = reject_reason
    correction.save(update_fields=['status', 'decided_by', 'decided_at', 'reject_reason', 'updated_at'])
    return correction


# ---------------------------------------------------------------- actions


@transaction.atomic
def ask(payment, *, data, reason, actor):
    """Ask for a correction. `data` has only the fields to change."""
    if not can(actor, ASK):
        raise PermissionDenied('You can’t ask for payment corrections.')
    payment = _lock_payment(payment.pk)
    if payment is None:
        raise ActionRefused('This payment was deleted.')
    _before, after = payment_edits._diff(payment, data)
    payment_edits.check(payment, after)
    if not after:
        raise ActionRefused('Nothing changed. Change a value first.')
    if PaymentChangeRequest._base_manager.filter(payment=payment, status=Status.WAITING).exists():
        raise ActionRefused('A correction of this payment is already waiting. Decide or withdraw it first.')
    if PaymentChange._base_manager.filter(payment=payment, status=PaymentChange.Status.PENDING).exists():
        raise ActionRefused('An edit of this payment is already waiting. Decide or cancel it first.')
    values = {}
    for field in FIELDS:
        old = getattr(payment, field)
        values[f'original_{field}'] = old
        values[f'requested_{field}'] = data[field] if field in after else old
        if field in after and field in ('transaction_reference', 'notes'):
            values[f'requested_{field}'] = after[field]  # trimmed, None when cleared
    correction = PaymentChangeRequest.objects.create(
        payment=payment, enrollment=payment.enrollment, reason=reason.strip(), requested_by=actor,
        original_account_name=payment.account_name,
        requested_account_name=after.get('account_name', payment.account_name),
        **values,
    )
    transaction.on_commit(lambda: _notify_approvers(correction.pk))
    return correction


def _check_decider(correction, actor):
    if not can(actor, DECIDE):
        raise PermissionDenied('You can’t approve or reject payment corrections.')
    if correction.requested_by_id == actor.pk:
        raise PermissionDenied('You asked for this correction, so someone else has to decide it.')


def approve(correction, *, actor):
    """Apply the correction, or mark it Outdated and refuse when it no longer fits the payment.

    The refusal is raised after the transaction: raised inside, it would undo
    the Outdated mark. Don't call this inside another transaction.
    """
    _check_decider(correction, actor)
    with transaction.atomic():
        payment = _lock_payment(correction.payment_id)
        correction = _waiting(correction)
        outdated = outdated_reason(correction, payment)
        if outdated:
            _close(correction, Status.OUTDATED)
        else:
            _apply(correction, payment, actor)
            transaction.on_commit(lambda: _notify_requester(correction.pk))
    if outdated:
        raise ActionRefused(f'{outdated} This correction is now outdated: ask for a new one.')
    return correction


def _apply(correction, payment, actor):
    before, after = changes(correction)
    payment_edits.check(payment, after)
    changed = [field for field in FIELDS if field in after]
    for field in changed:
        setattr(payment, field, getattr(correction, f'requested_{field}'))
    payment.save(update_fields=changed)
    _close(correction, Status.APPROVED, actor=actor)

    asked_by = correction.requested_by.name if correction.requested_by else 'a removed user'
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CORRECT_PAYMENT,
        reason=(
            f'{"; ".join(payment_edits.summary(before, after))}. {correction.reason} '
            f'(Asked by {asked_by}, approved by {actor.name}.)'
        ),
        performed_by=actor,
        before={'payment': payment.id, **before},
        after={'payment': payment.id, **after, 'requested_by': asked_by, 'approved_by': actor.name},
    )
    if payment.status == Payment.Status.SUCCESSFUL and NEW_RECEIPT & set(changed):
        from apps.invoices.services import cancel_invoice

        for receipt in payment.invoices.filter(status='active'):
            cancel_invoice(receipt, reason=f'Payment corrected: {correction.reason}', user=actor)
        reissue_receipt(payment, user=actor)


@transaction.atomic
def reject(correction, *, reason, actor):
    _check_decider(correction, actor)
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason.')
    correction = _close(_waiting(correction), Status.REJECTED, actor=actor, reject_reason=reason)
    transaction.on_commit(lambda: _notify_requester(correction.pk))
    return correction


@transaction.atomic
def withdraw(correction, *, actor):
    if correction.requested_by_id != actor.pk:
        raise PermissionDenied('Only the person who asked can withdraw this correction.')
    return _close(_waiting(correction), Status.WITHDRAWN, actor=actor)


def outdate_waiting(payment):
    """The payment is being voided or deleted: a correction waiting on it can't be applied.
    Call it in the same transaction, with the payment locked."""
    for correction in PaymentChangeRequest._base_manager.select_for_update().filter(
        payment=payment, status=Status.WAITING,
    ):
        _close(correction, Status.OUTDATED)


# ---------------------------------------------------------------- notices


def _for_notice(pk):
    return PaymentChangeRequest._base_manager.select_related(
        'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
    ).get(pk=pk)


def _notify(correction, recipient, title, message):
    Notification._base_manager.create(
        workspace_id=correction.enrollment.course.workspace_id, recipient=recipient, title=title, message=message,
        link=f'/leads/{correction.enrollment.lead_id}?enrollment={correction.enrollment_id}',
    )


def approvers(correction):
    """Active users who can decide it and open its workspace, but not the person who asked."""
    from apps.workspace.access import can_open_q

    right = Permission.objects.filter(content_type__app_label='lead', codename=DECIDE.split('.')[1])
    return get_user_model().objects.filter(
        Q(is_superuser=True) | Q(user_permissions__in=right) | Q(groups__permissions__in=right),
        can_open_q(correction.enrollment.course.workspace_id), is_active=True,
    ).exclude(pk=correction.requested_by_id).distinct()


def _notify_approvers(pk):
    correction = _for_notice(pk)
    lines = '; '.join(payment_edits.summary(*changes(correction)))
    for user in approvers(correction):
        _notify(
            correction, user, 'Payment correction to approve',
            f'{correction.requested_by.name} asked to correct a payment of '
            f'{correction.enrollment.lead.display_name}: {lines}. Reason: {correction.reason}',
        )


def _notify_requester(pk):
    correction = _for_notice(pk)
    if correction.requested_by is None:
        return
    approved = correction.status == Status.APPROVED
    message = (
        f'{correction.decided_by.name} {"approved and applied" if approved else "rejected"} your correction of a '
        f'payment of {correction.enrollment.lead.display_name}.'
    )
    if correction.reject_reason:
        message += f' Reason: {correction.reject_reason}'
    _notify(correction, correction.requested_by, f'Payment correction {"approved" if approved else "rejected"}', message)


# ---------------------------------------------------------------- API


class AskCorrectionSerializer(payment_edits.EditPaymentSerializer):
    """POST …/payments/{id}/request-correction/: only the fields to change, and a reason."""

    def validate_payment_date(self, value):
        refusal = payment_date_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_reason(self, value):
        if not value.strip():
            raise serializers.ValidationError('Say why the payment is corrected.')
        return value.strip()


class PaymentChangeRequestSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    summary = serializers.SerializerMethodField()
    can_decide = serializers.SerializerMethodField()
    can_withdraw = serializers.SerializerMethodField()

    class Meta:
        model = PaymentChangeRequest
        fields = [
            'id', 'payment', 'enrollment', 'lead', 'lead_name', 'course_name',
            'original_amount', 'original_payment_date', 'original_account', 'original_account_name',
            'original_transaction_reference', 'original_notes',
            'requested_amount', 'requested_payment_date', 'requested_account', 'requested_account_name',
            'requested_transaction_reference', 'requested_notes',
            'summary', 'reason', 'status', 'status_display',
            'requested_by', 'requested_by_name', 'decided_by', 'decided_by_name', 'decided_at', 'reject_reason',
            'created_at', 'updated_at', 'can_decide', 'can_withdraw',
        ]
        read_only_fields = fields

    def _is_mine(self, correction):
        return correction.requested_by_id == self.context['request'].user.pk

    def get_summary(self, correction):
        return payment_edits.summary(*changes(correction))

    def get_can_decide(self, correction):
        return (
            correction.status == Status.WAITING and not self._is_mine(correction)
            and can(self.context['request'].user, DECIDE)
        )

    def get_can_withdraw(self, correction):
        return correction.status == Status.WAITING and self._is_mine(correction)


def waiting_correction_of(payment):
    """The correction waiting on a payment, short, or None. Uses the prefetch when there is one."""
    for correction in payment.corrections.all():
        if correction.status == Status.WAITING:
            return {
                'id': correction.id,
                'summary': payment_edits.summary(*changes(correction)),
                'reason': correction.reason,
                'requested_by': correction.requested_by_id,
                'requested_by_name': correction.requested_by.name if correction.requested_by else None,
                'created_at': correction.created_at,
            }
    return None


def rejected_correction_of(payment, user):
    """The user's own correction of a payment when it was rejected, with why, or None.

    Only who asked gets it: the list of corrections is for those who decide them.
    It is gone once a newer correction waits or was decided another way; a
    withdrawn one doesn't count. Uses the prefetch when there is one.
    """
    if user is None:
        return None
    for correction in payment.corrections.all():  # newest first
        if correction.status == Status.REJECTED:
            if correction.requested_by_id == user.pk:
                return {
                    'id': correction.id,
                    'summary': payment_edits.summary(*changes(correction)),
                    'reason': correction.reason,
                    'reject_reason': correction.reject_reason,
                    'decided_by_name': correction.decided_by.name if correction.decided_by else None,
                    'decided_at': correction.decided_at,
                }
        elif correction.status != Status.WITHDRAWN:
            return None
    return None


class PaymentChangeRequestFilter(filters.FilterSet):
    status = filters.ChoiceFilter(choices=Status.choices)
    lead = filters.NumberFilter(field_name='enrollment__lead_id')
    enrollment = filters.NumberFilter(field_name='enrollment_id')
    payment = filters.NumberFilter(field_name='payment_id')

    class Meta:
        model = PaymentChangeRequest
        fields = ['status', 'lead', 'enrollment', 'payment']


class PaymentChangeRequestViewSet(
    ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet,
):
    """Payment corrections: the inbox of who decides them, and the record of past ones.

    GET  payment-corrections/?status=waiting&lead=&enrollment=&payment=
    POST payment-corrections/{id}/approve/   applies it
    POST payment-corrections/{id}/reject/    {"reason": "..."}
    POST payment-corrections/{id}/withdraw/  the person who asked, while it waits

    All but withdraw need lead.approve_paymentchangerequest. Asking is
    POST …/payments/{id}/request-correction/. Another workspace's are a 404.
    """
    read_perm = DECIDE
    serializer_class = PaymentChangeRequestSerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = PaymentChangeRequestFilter

    def get_queryset(self):
        return PaymentChangeRequest.objects.select_related(
            'enrollment__lead', 'enrollment__course', 'requested_by', 'decided_by',
        )

    def get_permissions(self):
        if self.action in ('approve', 'reject'):
            return [IsAuthenticated(), needs(DECIDE)()]
        return [IsAuthenticated()]

    def _reply(self, correction):
        return Response(self.get_serializer(self.get_queryset().get(pk=correction.pk)).data)

    @action(detail=True, methods=['post'])
    def approve(self, request, *args, **kwargs):
        return self._reply(approve(self.get_object(), actor=request.user))

    @action(detail=True, methods=['post'])
    def reject(self, request, *args, **kwargs):
        from apps.lead.serializers import ReasonSerializer

        correction = self.get_object()
        body = ReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return self._reply(reject(correction, reason=body.validated_data['reason'], actor=request.user))

    @action(detail=True, methods=['post'])
    def withdraw(self, request, *args, **kwargs):
        return self._reply(withdraw(self.get_object(), actor=request.user))
