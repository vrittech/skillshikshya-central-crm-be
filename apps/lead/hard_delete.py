"""Hard deletes that clear money records on purpose: enrollments (for a batch or
a student), one payment, one certificate.

The models keep PROTECT, so a stray cascade elsewhere (deleting a lead,
course or user) is still refused. These functions are the only places that
remove money records. Each runs in one transaction: everything goes or nothing
does.

- delete_enrollments(ids): the enrollments and everything of them (payments,
  online payments, invoices and receipts, money entries, due dates, history,
  seat history, certificates, Teams licences, reminder logs). Links from
  records that stay (Change course, repeat seats, credits) are cleared first.
- delete_student(student): the student, their enrollments (repeat seats
  included), their documents and branch moves. The lead stays, not converted
  once nothing live is left.
- delete_payment(payment): the payment with its receipt and online payment,
  and a "Payment deleted" history row on the enrollment.
- delete_certificate(cert): the certificate. Its PDF is made when asked for,
  never stored, so there is no file to remove.

The *_counts functions say what a delete would remove, for the warning first.
"""
from django.db import transaction
from django.db.models import Q

from apps.lead.services import ActionRefused, _npr, unconvert_if_nothing_live


def with_repeats(ids):
    """The enrollment ids plus the repeat seats of those enrollments."""
    from apps.lead.models import Enrollment

    ids = set(ids)
    return ids | set(Enrollment._base_manager.filter(repeat_of_id__in=ids).values_list('id', flat=True))


def enrollment_counts(ids):
    """Payments, invoices, money entries, certificates and seat rows of these enrollments."""
    from apps.course.models import Certificate
    from apps.invoices.models import Invoice
    from apps.lead.models import Adjustment, Payment, Placement

    return {
        'enrollments': len(ids),
        'payments': Payment._base_manager.filter(enrollment_id__in=ids).count(),
        'invoices': Invoice._base_manager.filter(enrollment_id__in=ids).count(),
        'money_entries': Adjustment._base_manager.filter(enrollment_id__in=ids).count(),
        'certificates': Certificate._base_manager.filter(enrollment_id__in=ids).count(),
        'placements': Placement._base_manager.filter(enrollment_id__in=ids).count(),
    }


def delete_enrollments(ids):
    """Delete these enrollments and everything of them. Call inside a transaction.

    Returns (lead ids, student ids) they belonged to, for the caller's clean-up.
    """
    from apps.course.models import Certificate
    from apps.global_config.models import EmailLog
    from apps.invoices.models import Invoice
    from apps.lead.models import (
        Adjustment, Enrollment, EnrollmentHistory, FollowUp, Installment, OnlinePayment, Payment, PaymentPlan,
        Placement, ReminderLog, TeamsLicence,
    )

    ids = set(ids)
    enrollments = Enrollment._base_manager.filter(pk__in=ids)
    lead_ids = set(enrollments.values_list('lead_id', flat=True))
    student_ids = set(enrollments.exclude(student__isnull=True).values_list('student_id', flat=True))

    # Links from enrollments and money entries that stay.
    others = Enrollment._base_manager.exclude(pk__in=ids)
    others.filter(changed_from_id__in=ids).update(changed_from=None)
    others.filter(repeat_of_id__in=ids).update(repeat_of=None)
    Adjustment._base_manager.filter(linked_enrollment_id__in=ids).exclude(enrollment_id__in=ids).update(
        linked_enrollment=None,
    )

    certificates = Certificate._base_manager.filter(enrollment_id__in=ids)
    EmailLog._base_manager.filter(certificate__in=certificates).update(certificate=None)
    certificates.delete()
    invoices = Invoice._base_manager.filter(enrollment_id__in=ids)
    EmailLog._base_manager.filter(invoice__in=invoices).update(invoice=None)
    invoices.delete()
    OnlinePayment._base_manager.filter(enrollment_id__in=ids).delete()
    Payment._base_manager.filter(enrollment_id__in=ids).delete()
    Adjustment._base_manager.filter(Q(enrollment_id__in=ids) | Q(linked_enrollment_id__in=ids)).delete()
    Installment._base_manager.filter(plan__enrollment_id__in=ids).delete()
    PaymentPlan._base_manager.filter(enrollment_id__in=ids).delete()
    EnrollmentHistory._base_manager.filter(enrollment_id__in=ids).delete()
    Placement._base_manager.filter(enrollment_id__in=ids).delete()
    TeamsLicence._base_manager.filter(enrollment_id__in=ids).delete()
    ReminderLog._base_manager.filter(enrollment_id__in=ids).delete()
    FollowUp._base_manager.filter(enrollment_id__in=ids).update(enrollment=None)
    EmailLog._base_manager.filter(enrollment_id__in=ids).update(enrollment=None)
    # Repeat seats first: they point at the enrollments they repeat.
    enrollments.filter(repeat_of__isnull=False).delete()
    enrollments.update(changed_from=None)
    enrollments.delete()
    return lead_ids, student_ids


def delete_students_without_enrollments(student_ids):
    """Delete those of these students left with no enrollment (with documents and branch moves)."""
    from apps.invoices.models import Invoice
    from apps.lead.models import Enrollment
    from apps.student.models import BranchMove, Student, StudentDocument

    gone = list(Student._base_manager.filter(pk__in=student_ids).exclude(
        pk__in=Enrollment._base_manager.filter(student_id__in=student_ids).values('student_id'),
    ).values_list('pk', flat=True))
    BranchMove._base_manager.filter(student_id__in=gone).delete()
    StudentDocument._base_manager.filter(student_id__in=gone).delete()
    Invoice._base_manager.filter(student_id__in=gone).update(student=None)
    Student._base_manager.filter(pk__in=gone).delete()
    return gone


def unconvert_leads(lead_ids, user=None):
    from apps.lead.models import Lead

    for lead in Lead._base_manager.filter(pk__in=lead_ids):
        unconvert_if_nothing_live(lead, user)


# ---------------------------------------------------------------- student


def _student_enrollment_ids(student):
    from apps.lead.models import Enrollment

    return with_repeats(Enrollment._base_manager.filter(student=student).values_list('id', flat=True))


def student_delete_counts(student):
    from apps.student.models import StudentDocument

    ids = _student_enrollment_ids(student)
    return {
        'student': student.pk,
        'name': student.full_name,
        **enrollment_counts(ids),
        'documents': StudentDocument._base_manager.filter(student=student).count(),
    }


@transaction.atomic
def delete_student(student, *, user=None):
    """Delete the student and everything of theirs. The lead stays."""
    from apps.student.models import Student

    student = Student._base_manager.select_for_update().get(pk=student.pk)
    counts = student_delete_counts(student)
    lead_ids, _ = delete_enrollments(_student_enrollment_ids(student))
    if student.lead_id:
        lead_ids.add(student.lead_id)
    delete_students_without_enrollments([student.pk])
    unconvert_leads(lead_ids, user)
    return counts


# ---------------------------------------------------------------- payment


@transaction.atomic
def delete_payment(payment, *, reason, user):
    """Delete a payment with its receipt and online payment, and note it on the enrollment.

    Paid and left to pay are counted from the payments, so they follow at once.
    """
    from apps.global_config.models import EmailLog
    from apps.invoices.models import Invoice
    from apps.lead.models import EnrollmentHistory, OnlinePayment, Payment

    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason.')
    payment = Payment._base_manager.select_for_update().select_related('enrollment').get(pk=payment.pk)
    enrollment = payment.enrollment
    balance_before = enrollment.remaining_amount
    receipts = Invoice._base_manager.filter(payment=payment)
    receipt_numbers = list(receipts.values_list('invoice_number', flat=True))
    EmailLog._base_manager.filter(invoice__in=receipts).update(invoice=None)
    receipts.delete()
    OnlinePayment._base_manager.filter(payment=payment).delete()
    # Keep the request in the record but stop it waiting. The payment link is
    # SET_NULL, so the Outdated row survives the delete below.
    from apps.lead.payment_edits import outdate_waiting_for

    outdate_waiting_for(payment, reason='The payment was deleted after this correction was requested.')
    before = {
        'amount': str(payment.amount),
        'status': payment.status,
        'date': payment.payment_date.isoformat() if payment.payment_date else None,
        'account': payment.account_name,
        'reference': payment.transaction_reference or '',
        'receipts': receipt_numbers,
        'balance': str(balance_before),
    }
    Payment._base_manager.filter(pk=payment.pk).delete()
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.DELETE_PAYMENT,
        reason=f'Payment of {_npr(payment.amount)} deleted. {reason}',
        performed_by=user,
        before=before,
        after={'amount': str(payment.amount), 'balance': str(enrollment.remaining_amount)},
    )
    return enrollment


# ---------------------------------------------------------------- certificate


@transaction.atomic
def delete_certificate(cert):
    """Delete a certificate. Emails that sent it keep their row, unlinked."""
    from apps.course.models import Certificate
    from apps.global_config.models import EmailLog

    EmailLog._base_manager.filter(certificate_id=cert.pk).update(certificate=None)
    Certificate._base_manager.filter(pk=cert.pk).delete()
