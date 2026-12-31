"""Deleting a course batch with everything that belongs to it.

The models keep PROTECT on money records, so nothing is lost through a
stray cascade elsewhere. Deleting a batch is the one place that clears them,
on purpose, in one transaction:

- The batch's enrollments: every enrollment whose money batch is this batch,
  whatever its status, and the repeat seats of those enrollments (wherever
  they sit). With each: payments, online payments, receipts and invoices,
  money entries, due dates, history, seat history, certificates, Teams
  licences and reminder logs. Follow-ups linked to them stay on the lead,
  unlinked.
- Their students, when the student has no other enrollment left. A student
  who also takes another course stays, with that course.
- The batch's own costs, mentor payments, close and reopen rows, certificates
  and shifts.

Enrollments whose money is on another batch stay: a student who only moved
through this batch, sits in it now or paused out of it keeps everything; only
their seat here is freed and their seat history here removed.
Change course links to deleted enrollments are cleared on the newer
enrollment (its credit stays). Leads stay; a lead left with nothing live is
a lead again, not converted.

batch_delete_counts() says what a delete would remove, for the warning shown
before it.
"""
from django.db import transaction
from django.db.models import Q

from apps.course.models import BatchClosing, BatchCost, Certificate, CourseBatch


def _batch_enrollment_ids(batch):
    from apps.lead.hard_delete import with_repeats
    from apps.lead.models import Enrollment

    return with_repeats(Enrollment._base_manager.filter(batch=batch).values_list('id', flat=True))


def batch_delete_counts(batch):
    """What deleting the batch removes: enrollments, students, payments, certificates and more."""
    from apps.invoices.models import Invoice
    from apps.lead.models import Adjustment, Enrollment, MentorPayment, Payment, Placement
    from apps.student.models import Student

    ids = _batch_enrollment_ids(batch)
    enrollments = Enrollment._base_manager.filter(pk__in=ids)
    student_ids = set(enrollments.exclude(student__isnull=True).values_list('student_id', flat=True))
    kept_students = set(
        Enrollment._base_manager.filter(student_id__in=student_ids).exclude(pk__in=ids)
        .values_list('student_id', flat=True)
    )
    passing = Enrollment._base_manager.filter(
        Q(current_batch=batch) | Q(placements__course_batch=batch) | Q(placements__from_batch=batch),
    ).exclude(pk__in=ids).distinct()
    return {
        'enrollments': len(ids),
        'students': len(student_ids - kept_students),
        'students_kept': len(student_ids & kept_students),
        'payments': Payment._base_manager.filter(enrollment_id__in=ids).count(),
        'invoices': Invoice._base_manager.filter(enrollment_id__in=ids).count(),
        'money_entries': Adjustment._base_manager.filter(enrollment_id__in=ids).count(),
        'certificates': Certificate._base_manager.filter(Q(enrollment_id__in=ids) | Q(course_batch=batch)).count(),
        'placements': Placement._base_manager.filter(
            Q(enrollment_id__in=ids) | Q(course_batch=batch),
        ).count(),
        'costs': BatchCost._base_manager.filter(course_batch=batch).count(),
        'mentor_payments': MentorPayment._base_manager.filter(course_batch=batch).count(),
        # Students whose money is on another batch: they stay, only their seat here goes.
        'moved_through_kept': passing.count(),
    }


@transaction.atomic
def delete_batch(batch, *, user=None):
    """Delete the batch and everything of it (see the module). Returns what was removed."""
    from apps.global_config.models import EmailLog
    from apps.lead.hard_delete import delete_enrollments, delete_students_without_enrollments, unconvert_leads
    from apps.lead.models import Enrollment, MentorPayment, Placement

    batch = CourseBatch._base_manager.select_for_update().get(pk=batch.pk)
    counts = batch_delete_counts(batch)
    ids = _batch_enrollment_ids(batch)

    # Others that only passed through: free the seat here, drop seat history here.
    others = Enrollment._base_manager.exclude(pk__in=ids)
    others.filter(current_batch=batch).update(current_batch=None, shift=None)
    Placement._base_manager.filter(course_batch=batch).exclude(enrollment_id__in=ids).delete()
    Placement._base_manager.filter(from_batch=batch).exclude(enrollment_id__in=ids).update(from_batch=None)

    lead_ids, student_ids = delete_enrollments(ids)
    delete_students_without_enrollments(student_ids)

    # The batch itself: certificates given here (also to students whose money
    # is elsewhere), costs, mentor payments, close rows; shifts go with it.
    certificates = Certificate._base_manager.filter(course_batch=batch)
    EmailLog._base_manager.filter(certificate__in=certificates).update(certificate=None)
    certificates.delete()
    BatchCost._base_manager.filter(course_batch=batch).delete()
    MentorPayment._base_manager.filter(course_batch=batch).delete()
    BatchClosing._base_manager.filter(course_batch=batch).delete()
    CourseBatch._base_manager.filter(pk=batch.pk).delete()

    unconvert_leads(lead_ids, user)
    return counts
