"""Paying fees online from the fee page, with Fonepay.

POST public/fees/<code>/pay/   {amount} -> {redirect_url}: the Fonepay page to send the student to
GET  public/fonepay/return/    Fonepay sends the student back here, then on to the fee page

The server decides what may be paid: never more than what is left. Money is
recorded only after Fonepay itself confirms the payment (fonepay.verify),
then it gets a receipt and the receipt email like any payment. One online
payment becomes one Payment, however often the return address is opened.

When Fonepay signed the return as paid but couldn't be asked, the payment
waits as "checking" and recheck_online_payments() asks again every 10 minutes
for a day.
"""
import logging
import secrets
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.http import Http404, HttpResponseRedirect
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.global_config.fonepay import (
    FonepayError, fonepay_config, payment_address, return_is_signed, return_says_paid, verify,
)
from apps.global_config.permissions import PublicReads
from apps.global_config.throttles import FeePageThrottle, FeePayThrottle
from apps.lead.fee_page import enrollment_for, fee_link
from apps.lead.models import Enrollment, OnlinePayment, Payment
from apps.workspace.context import use_workspace

logger = logging.getLogger(__name__)

# Fees can be paid online on these enrollments.
PAYABLE = (Enrollment.Status.CONFIRMED, Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED)
KEEP_CHECKING = timedelta(days=1)


def can_pay_online(enrollment, cfg=None):
    cfg = cfg or fonepay_config()
    return cfg.takes_payments and enrollment.status in PAYABLE and enrollment.remaining_amount > 0


def _new_prn():
    return f'CRM-{secrets.token_hex(8).upper()}'


class PaySerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('1'))


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
@throttle_classes([FeePayThrottle])
def start_payment(request, code):
    """Start paying `amount`: returns the Fonepay page to send the student to."""
    from apps.lead.services import payment_refusal

    enrollment = enrollment_for(code)
    with use_workspace(enrollment.lead.workspace_id):
        cfg = fonepay_config()
        if not can_pay_online(enrollment, cfg):
            return Response(
                {'detail': "Online payment isn't available for this enrollment."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = PaySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        amount = body.validated_data['amount']
        with transaction.atomic():
            locked = Enrollment._base_manager.select_for_update().get(pk=enrollment.pk)
            refusal = payment_refusal(locked, amount)
            if refusal:
                return Response({'amount': [refusal]}, status=status.HTTP_400_BAD_REQUEST)
            online = OnlinePayment.objects.create(
                enrollment=locked, prn=_new_prn(), amount=amount, is_live=cfg.is_live,
            )
        student = enrollment.student
        address = payment_address(
            cfg, prn=online.prn, amount=amount, on_date=timezone.localdate(),
            remark1=enrollment.course.name,
            remark2=student.student_id if student else f'Enrollment {enrollment.pk}',
        )
    return Response({'redirect_url': address})


@api_view(['GET'])
@authentication_classes([])
@permission_classes([PublicReads])
@throttle_classes([FeePageThrottle])
def fonepay_return(request):
    """Fonepay sends the student here after paying (or not), then on to the fee page."""
    online = (
        OnlinePayment._base_manager.select_related('enrollment__lead')
        .filter(prn=str(request.GET.get('PRN', ''))[:25]).first()
    )
    if online is None:
        raise Http404
    with use_workspace(online.enrollment.lead.workspace_id):
        result = settle(online, request.GET.dict())
    return HttpResponseRedirect(f'{fee_link(online.enrollment)}?payment={result}')


def _record(online, *, uid, cfg):
    """Fonepay confirmed it: the Payment, its receipt and the receipt email."""
    from apps.lead.services import issue_receipt

    enrollment = Enrollment._base_manager.select_for_update().get(pk=online.enrollment_id)
    # The money has arrived, so it is recorded even if the balance changed
    # since it was started; anything paid over shows as credit.
    payment = Payment._base_manager.create(
        enrollment=enrollment,
        amount=online.amount,
        payment_date=timezone.now(),
        account_id=cfg.account_id,
        payment_method=Payment.Method.FONEPAY,
        transaction_reference=uid,
        status=Payment.Status.SUCCESSFUL,
        notes=f'Paid online with Fonepay ({online.prn}).',
    )
    online.payment = payment
    online.status = OnlinePayment.Status.PAID
    online.fonepay_uid = uid
    online.message = ''
    online.save(update_fields=['payment', 'status', 'fonepay_uid', 'message', 'reply', 'updated_at'])
    issue_receipt(payment, user=None)
    return payment


def _ask_fonepay(online, cfg, uid):
    """Fonepay's word, or None when it couldn't be asked."""
    try:
        return verify(cfg, prn=online.prn, amount=online.amount, uid=uid)
    except FonepayError as exc:
        logger.warning('Fonepay check of %s failed: %s', online.prn, exc)
        online.message = str(exc)[:255]
        return None


def _confirmed(online, answer):
    return answer is not None and answer.paid and (answer.amount is None or answer.amount == online.amount)


def settle(online, params):
    """What came back with the student. Returns 'paid', 'failed' or 'checking'.

    Only a return Fonepay signed can mark a payment not paid or waiting; an
    unsigned one changes nothing unless Fonepay confirms the payment.
    """
    cfg = fonepay_config()
    with transaction.atomic():
        online = OnlinePayment._base_manager.select_for_update().get(pk=online.pk)
        if online.status in (OnlinePayment.Status.PAID, OnlinePayment.Status.FAILED):
            return online.status
        signed = return_is_signed(cfg, params)
        uid = str(params.get('UID', '')).strip()[:100]
        if signed:
            online.reply = {k: str(v)[:255] for k, v in params.items() if k != 'DV'}
            if not return_says_paid(params):
                online.status = OnlinePayment.Status.FAILED
                online.message = str(params.get('RC', ''))[:255]
                online.save(update_fields=['reply', 'status', 'message', 'updated_at'])
                return online.status
        if not uid or not cfg.ready:
            if signed:
                online.status = OnlinePayment.Status.CHECKING
                online.fonepay_uid = uid
                online.save(update_fields=['reply', 'status', 'fonepay_uid', 'updated_at'])
                return online.status
            return OnlinePayment.Status.FAILED
        answer = _ask_fonepay(online, cfg, uid)
        if _confirmed(online, answer):
            _record(online, uid=uid, cfg=cfg)
            return OnlinePayment.Status.PAID
        if not signed:
            return OnlinePayment.Status.FAILED
        # Fonepay signed it as paid: never dropped on one bad check.
        if answer is not None:
            online.message = (answer.message or 'Fonepay did not confirm the payment.')[:255]
            if answer.paid:
                logger.error('Fonepay amount differs for %s: %s', online.prn, answer.amount)
        online.status = OnlinePayment.Status.CHECKING
        online.fonepay_uid = uid
        online.save(update_fields=['reply', 'status', 'fonepay_uid', 'message', 'updated_at'])
        return online.status


def recheck(online):
    """Ask Fonepay again about a payment waiting as 'checking'. After a day it counts as not paid."""
    cfg = fonepay_config()
    with transaction.atomic():
        online = OnlinePayment._base_manager.select_for_update().get(pk=online.pk)
        if online.status != OnlinePayment.Status.CHECKING:
            return online.status
        answer = _ask_fonepay(online, cfg, online.fonepay_uid) if cfg.ready and online.fonepay_uid else None
        if _confirmed(online, answer):
            _record(online, uid=online.fonepay_uid, cfg=cfg)
            return OnlinePayment.Status.PAID
        if answer is not None:
            online.message = (answer.message or 'Fonepay did not confirm the payment.')[:255]
        if timezone.now() - online.created_at > KEEP_CHECKING:
            online.status = OnlinePayment.Status.FAILED
        online.save(update_fields=['status', 'message', 'updated_at'])
        return online.status


def recheck_online_payments():
    waiting = OnlinePayment._base_manager.filter(
        status=OnlinePayment.Status.CHECKING,
    ).select_related('enrollment__lead')
    done = 0
    for online in waiting:
        with use_workspace(online.enrollment.lead.workspace_id):
            if recheck(online) == OnlinePayment.Status.PAID:
                done += 1
    return done
