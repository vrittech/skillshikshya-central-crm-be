"""The student's fee page: a link anyone who has it can open, without signing in.

It shows what the student owes today (fee, discount, paid, due, the due dates)
and every invoice and receipt to download. The emails about money link to it,
and staff can copy it from the enrollment to send on WhatsApp.

The link carries the enrollment's id signed with the server's secret key, so
it can't be guessed or changed, and nothing needs saving for it.

GET public/fees/<code>/                       the page's numbers
GET public/fees/<code>/documents/<number>/    one invoice or receipt as a PDF

Paying online from the page is in apps.lead.online_pay.
"""
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.http import Http404, HttpResponse
from django.utils import timezone
from rest_framework.decorators import api_view, authentication_classes, permission_classes, throttle_classes
from rest_framework.response import Response

from apps.global_config.permissions import PublicReads
from apps.global_config.throttles import FeePageThrottle
from apps.workspace.context import use_workspace

SALT = 'apps.lead.fee_page'


def _signer():
    return signing.Signer(salt=SALT, sep='.')


def fee_code(enrollment):
    return _signer().sign(str(enrollment.pk))


def fee_link(enrollment):
    """The fee page's address, for emails and for staff to copy."""
    frontend = (getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')
    return f'{frontend}/fees/{fee_code(enrollment)}'


def enrollment_for(code):
    """The enrollment a fee page code is for. 404 when the code is wrong or the lead is deleted."""
    from apps.lead.models import Enrollment

    try:
        pk = int(_signer().unsign(code))
    except (signing.BadSignature, ValueError):
        raise Http404 from None
    enrollment = (
        Enrollment._base_manager.select_related(
            'lead', 'student', 'course', 'batch__batch', 'current_batch__batch', 'shift__shift',
        )
        .filter(pk=pk, lead__is_deleted=False)
        .first()
    )
    if enrollment is None:
        raise Http404
    return enrollment


def _money(value):
    return str(Decimal(value or 0).quantize(Decimal('0.01')))


def _batch(enrollment):
    batch = enrollment.current_batch or enrollment.batch
    if batch is None:
        return None
    from apps.course.models import shift_of

    shift = shift_of(enrollment, batch)
    times = ''
    if shift and shift.start_time and shift.end_time:
        times = f"{shift.start_time.strftime('%-I:%M %p')} – {shift.end_time.strftime('%-I:%M %p')}"
    return {
        'name': batch.name,
        'starts_on': batch.start_date,
        'class_time': f'{shift.name}, {times}' if shift and times else (shift.name if shift else ''),
        'mode': batch.get_mode_display(),
    }


def _documents(enrollment):
    from apps.invoices.models import Invoice

    invoices = Invoice._base_manager.filter(
        enrollment=enrollment, status=Invoice.Status.ACTIVE,
    ).order_by('created_at', 'id')
    return [
        {
            'number': invoice.invoice_number,
            'kind': 'receipt' if invoice.type == Invoice.Type.PAYMENT else 'invoice',
            'date': timezone.localtime(invoice.created_at).date(),
            'amount': _money(invoice.amount),
        }
        for invoice in invoices
    ]


def fee_summary(enrollment):
    """What the fee page shows: the student's fees as they are now."""
    from apps.global_config.mailer import organisation
    from apps.lead.emails import _balance, _discount, _name, _next_due, _paid
    from apps.lead.online_pay import can_pay_online
    from apps.lead.services import due_rows

    org = organisation()
    student = enrollment.student
    next_due = _next_due(enrollment)
    return {
        'organisation': {
            'name': org.name, 'logo_url': org.logo_url, 'phone': org.phone, 'email': org.email,
            'website': org.website, 'address': org.address,
        },
        'name': _name(enrollment),
        'student_id': student.student_id if student else '',
        'course': enrollment.course.name,
        'status': enrollment.status,
        'status_label': enrollment.get_status_display(),
        'batch': _batch(enrollment),
        'course_fee': _money(enrollment.listed_fee),
        'discount': _money(_discount(enrollment)),
        'amount_to_pay': _money(enrollment.agreed_amount),
        'paid': _money(_paid(enrollment)),
        'due': _money(_balance(enrollment)),
        'next_due': {'due_on': next_due['due_on'], 'amount': _money(next_due['left'])} if next_due else None,
        'schedule': [
            {
                'due_on': row['due_on'], 'amount': _money(row['amount']), 'paid': _money(row['paid']),
                'left': _money(row['left']), 'status': row['status'],
            }
            for row in due_rows(enrollment)
        ],
        'documents': _documents(enrollment),
        'pay_online': can_pay_online(enrollment),
    }


@api_view(['GET'])
@authentication_classes([])
@permission_classes([PublicReads])
@throttle_classes([FeePageThrottle])
def fee_page(request, code):
    enrollment = enrollment_for(code)
    with use_workspace(enrollment.lead.workspace_id):
        return Response(fee_summary(enrollment))


@api_view(['GET'])
@authentication_classes([])
@permission_classes([PublicReads])
@throttle_classes([FeePageThrottle])
def fee_document(request, code, number):
    from apps.invoices.models import Invoice
    from apps.invoices.pdf import invoice_pdf

    enrollment = enrollment_for(code)
    invoice = (
        Invoice._base_manager.select_related(
            'enrollment__lead', 'enrollment__course', 'enrollment__batch__batch', 'student', 'payment__received_by',
        )
        .filter(enrollment=enrollment, invoice_number=number, status=Invoice.Status.ACTIVE)
        .first()
    )
    if invoice is None:
        raise Http404
    with use_workspace(enrollment.lead.workspace_id):
        response = HttpResponse(invoice_pdf(invoice), content_type='application/pdf')
    response['Content-Disposition'] = f'inline; filename="{invoice.invoice_number}.pdf"'
    response['X-Robots-Tag'] = 'noindex'
    return response
