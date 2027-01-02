"""Deleting a lead forever, from the recycle bin.

A lead with money that counts never goes: an enrollment that isn't cancelled,
a payment that isn't voided, a refund, or a payment made online. Nor one with
a Teams licence still in use. A lead whose enrollments were all cancelled with
their payments voided (a test lead, or one made by mistake) goes with
everything under it: its enrollments and their voided payments, cancelled
invoices, history, seats and freed Teams licences, and the students made from it.
"""
from django.db import transaction
from django.db.models import Q

from apps.lead.models import (
    Adjustment, Enrollment, EnrollmentHistory, FollowUp, Installment, OnlinePayment, Payment,
    PaymentChange, PaymentPlan, Placement, ReminderLog, TeamsLicence,
)

KEPT = "It can stay in the recycle bin."


def purge_refusal(lead):
    """Why the lead can't be deleted forever, or None."""
    enrollments = Enrollment._base_manager.filter(lead=lead)
    if enrollments.exclude(status=Enrollment.Status.CANCELLED).exists() or Payment._base_manager.filter(
        enrollment__lead=lead,
    ).exclude(status__in=[Payment.Status.VOIDED, Payment.Status.FAILED]).exists():
        return (
            'This lead has money records that count (an enrollment that isn\'t cancelled, '
            f'or payments that aren\'t voided), so it can\'t be deleted forever. {KEPT}'
        )
    if Adjustment._base_manager.filter(enrollment__lead=lead, kind=Adjustment.Kind.REFUND).exists():
        return f'This lead has a refund, so it can\'t be deleted forever. {KEPT}'
    if OnlinePayment._base_manager.filter(
        enrollment__lead=lead, status__in=[OnlinePayment.Status.PAID, OnlinePayment.Status.CHECKING],
    ).exists():
        return f'This lead paid online, so it can\'t be deleted forever. {KEPT}'
    if TeamsLicence._base_manager.filter(enrollment__lead=lead, released_at__isnull=True).exists():
        return 'This lead still has a Teams licence. Free it first, then delete forever.'
    return None


@transaction.atomic
def purge_lead(lead):
    """Delete the lead and everything under it. Call purge_refusal() first."""
    from apps.invoices.models import Invoice
    from apps.student.models import BranchMove, Student

    ids = list(Enrollment._base_manager.filter(lead=lead).values_list('id', flat=True))
    student_ids = set(Student._base_manager.filter(lead=lead).values_list('id', flat=True))
    student_ids |= set(
        Enrollment._base_manager.filter(id__in=ids, student__isnull=False).values_list('student_id', flat=True)
    )
    # Children first: these point at enrollments or payments and protect them.
    Invoice._base_manager.filter(Q(enrollment_id__in=ids) | Q(payment__enrollment_id__in=ids)).delete()
    OnlinePayment._base_manager.filter(enrollment_id__in=ids).delete()
    PaymentChange._base_manager.filter(
        Q(payment__enrollment_id__in=ids) | Q(payment_snapshot__enrollment__in=ids),
    ).delete()
    Payment._base_manager.filter(enrollment_id__in=ids).delete()
    Installment._base_manager.filter(plan__enrollment_id__in=ids).delete()
    PaymentPlan._base_manager.filter(enrollment_id__in=ids).delete()
    for model in (Adjustment, EnrollmentHistory, Placement, ReminderLog, TeamsLicence):
        model._base_manager.filter(enrollment_id__in=ids).delete()
    FollowUp._base_manager.filter(enrollment_id__in=ids).delete()
    Enrollment._base_manager.filter(id__in=ids).delete()
    # Its students, unless another lead's enrollment still uses one.
    for student in Student._base_manager.filter(id__in=student_ids):
        if not Enrollment._base_manager.filter(student=student).exists():
            BranchMove._base_manager.filter(student=student).delete()
            student.delete()
    lead.delete()
