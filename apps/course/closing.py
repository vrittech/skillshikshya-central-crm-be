"""Closing a batch properly: the close checklist and completing its students.

Closing marks every student sitting in the batch (confirmed or active)
completed, each with a history row. Paused students and students who moved
to another batch are not in it, so closing leaves them alone. Reopening puts
the students that close completed back as they were.

Before a batch closes, the checklist looks at:

- students: who closing will mark completed, and anyone still pending for
  the batch (pending is open: cancel them or move them first).
- teams: no student in the batch still holds a Teams licence.
- owing: who still owes money on the batch. For information only; it never
  stops the close.

A batch with open items closes only with close_anyway, and what was open is
saved on the close row (BatchClosing.checklist).
"""
from datetime import datetime

from apps.course.money import batch_owing
from apps.lead.services import ActionRefused

# Students still studying. Closing the batch marks them completed.
STUDYING = ('confirmed', 'active')


def nepal_today():
    from apps.lead.filters import NEPAL

    return datetime.now(NEPAL).date()


def _name(e):
    return e.student.full_name if e.student_id else e.lead.full_name


def _person(e):
    return {
        'enrollment': e.id,
        'lead': e.lead_id,
        'name': _name(e),
        'student_id': e.student.student_id if e.student_id else None,
    }


def seated(batch):
    """Enrollments sitting in the batch now, with the day each sat in it (seat_on)."""
    from apps.lead.models import Enrollment
    from apps.lead.services import with_seat

    return with_seat(
        Enrollment.objects.filter(current_batch=batch, status__in=Enrollment.SEAT_STATUSES)
    ).select_related('lead', 'student').order_by('lead__full_name', 'id')


# ---------------------------------------------------------------- checklist


def _students(batch, rows):
    """(who closing marks completed, who is still pending for the batch)."""
    from apps.lead.models import Enrollment

    labels = dict(Enrollment.Status.choices)

    def person(e):
        return {**_person(e), 'status': e.status, 'status_display': labels[e.status]}

    pending = Enrollment.objects.filter(
        batch=batch, status=Enrollment.Status.PENDING,
    ).select_related('lead', 'student').order_by('lead__full_name', 'id')
    return [person(e) for e in rows if e.status in STUDYING], [person(e) for e in pending]


def _teams(rows):
    from apps.lead import teams

    licences = teams.open_licences().filter(
        enrollment__in=[e.id for e in rows],
    ).select_related('enrollment__lead', 'enrollment__student', 'enrollment__current_batch')
    out = []
    for licence in licences.order_by('enrollment__lead__full_name', 'id'):
        state, why = teams.licence_state(licence)
        out.append({
            **_person(licence.enrollment),
            'licence': licence.id,
            'account': licence.account,
            'state': state,
            'state_display': teams.STATE_LABELS[state],
            'reason': why,
        })
    return out


def _owing(batch):
    rows = batch_owing(batch.pk)
    return {
        'count': len(rows),
        'total': str(sum((owed for _, owed in rows), 0)),
        'people': [{**_person(e), 'owed': str(owed)} for e, owed in rows],
    }


def close_check(batch):
    """What is still open before the batch can close. JSON-ready."""
    rows = list(seated(batch))
    completing, pending = _students(batch, rows)
    licences = _teams(rows)
    return {
        'batch': batch.pk,
        'status': batch.status,
        'ready': not pending and not licences,
        'completing': completing,
        'pending': pending,
        'teams': licences,
        'owing': _owing(batch),
    }


def check_record(check, *, close_anyway):
    """The part of the checklist kept on the close row: who was still open."""
    def names(rows):
        return [r['name'] for r in rows]

    return {
        'ready': check['ready'],
        'closed_anyway': close_anyway and not check['ready'],
        'pending': names(check['pending']),
        'teams': names(check['teams']),
        'owing_count': check['owing']['count'],
        'owing_total': check['owing']['total'],
    }


class CloseBlocked(ActionRefused):
    default_detail = 'This batch still has open items. Tick close anyway to close it.'

    def __init__(self, check):
        super().__init__()
        self.check = check


# ---------------------------------------------------------------- students


def complete_seated(batch, *, reason, user, shift=None):
    """Mark students sitting in the batch (or in one shift of it) completed,
    each with a history row.

    Called inside the caller's transaction. Returns who was completed and
    their status before, to keep on the close row or the shift.
    """
    from apps.lead.models import Enrollment, EnrollmentHistory

    studying = Enrollment.objects.select_for_update().filter(
        current_batch=batch, status__in=STUDYING,
    ).order_by('id')
    if shift is not None:
        studying = studying.filter(shift=shift)
    done = []
    for e in studying:
        before = e.status
        e.status = Enrollment.Status.COMPLETED
        e.updated_by = user
        e.save(update_fields=['status', 'updated_by', 'updated_at'])
        EnrollmentHistory.record(
            enrollment=e,
            action=EnrollmentHistory.Action.COMPLETE,
            reason=reason,
            performed_by=user,
            before={'status': before},
            after={'status': Enrollment.Status.COMPLETED},
        )
        done.append({'enrollment': e.id, 'before': before})
    return done


def undo_completed(batch, completed, *, reason, user):
    """Put the students a close completed back to their status before it.

    Only those still completed and still sitting in the batch. Returns their ids.
    """
    from apps.lead.models import Enrollment, EnrollmentHistory

    before = {row['enrollment']: row['before'] for row in completed}
    back = Enrollment.objects.select_for_update().filter(
        pk__in=list(before), current_batch=batch, status=Enrollment.Status.COMPLETED,
    ).order_by('id')
    done = []
    for e in back:
        e.status = before[e.id]
        e.updated_by = user
        e.save(update_fields=['status', 'updated_by', 'updated_at'])
        EnrollmentHistory.record(
            enrollment=e,
            action=EnrollmentHistory.Action.UNDO_COMPLETE,
            reason=reason,
            performed_by=user,
            before={'status': Enrollment.Status.COMPLETED},
            after={'status': e.status},
        )
        done.append(e.id)
    return done
