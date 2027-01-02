"""Enrollment and money actions that must leave a reason trail.

Each action changes the data and writes an EnrollmentHistory row inside one
transaction, so a change can never be saved without its reason. Views only
check the request and call these functions.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import DecimalField, Exists, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from rest_framework.exceptions import APIException

from apps.course.models import CourseBatch
from apps.lead.models import (
    Adjustment, Enrollment, EnrollmentHistory, Expense, Installment, JoinType, Lead, Payment, PaymentPlan,
    Placement,
)


class ActionRefused(APIException):
    """400 with a plain {"detail": "..."} body, for actions that can't run now."""

    status_code = 400
    default_detail = 'This action is not allowed.'
    default_code = 'action_refused'


def _lock(instance):
    """Re-read the row with a lock, so two people can't act on it at once."""
    return type(instance).objects.select_for_update().get(pk=instance.pk)


# ---------------------------------------------------------------- seats

# Enrollments that no longer hold a place anywhere.
ENDED_STATUSES = (
    Enrollment.Status.CANCELLED, Enrollment.Status.DROPPED_OUT, Enrollment.Status.TRANSFERRED,
)


def same_batch_refusal(lead_id, batch, *, exclude=None):
    """Why this lead can't have one more enrollment in the batch, or None.

    One person has one place in a batch: another open enrollment (not
    cancelled, dropped out or transferred) that waits for the batch, counts
    its money there or sits in it blocks a second one.
    """
    others = Enrollment.objects.filter(
        Q(batch=batch) | Q(current_batch=batch), lead_id=lead_id,
    ).exclude(status__in=ENDED_STATUSES)
    if exclude is not None:
        others = others.exclude(pk=exclude.pk)
    if others.exists():
        return f'This person already has an enrollment in {batch.name}.'
    return None


def pick_shift(batch, shift=None):
    """The shift of `batch` a student sits in: the one asked for, else the
    batch's only open shift. None for a batch with no shift set.
    """
    if shift is not None:
        if shift.course_batch_id != batch.pk:
            raise ActionRefused(f'{shift.shift.name} is not a shift of {batch.name}.')
        if shift.completed_at is not None:
            raise ActionRefused(f'The {shift.shift.name} shift of {batch.name} is completed. Pick another shift.')
        return shift
    shifts = list(batch.shifts.select_related('shift'))
    if not shifts:
        return None
    open_shifts = [s for s in shifts if s.completed_at is None]
    if not open_shifts:
        raise ActionRefused(f'Every shift of {batch.name} is completed.')
    if len(open_shifts) > 1:
        raise ActionRefused(f'{batch.name} has more than one shift. Pick the shift.')
    return open_shifts[0]


def _shift_name(shift):
    return shift.shift.name if shift is not None else None


def _take_seat(enrollment, batch, *, kind, reason, user, on=None, from_batch=None, shift=None):
    """Seat the (locked) enrollment in a batch and add a seat history row.

    The batch row is locked while its seats are counted, so two people can't
    take its last seat at the same time. The first batch an enrollment joins
    becomes its money batch, if it has none yet.
    """
    batch = CourseBatch.objects.select_for_update().get(pk=batch.pk)
    if batch.course_id != enrollment.course_id:
        raise ActionRefused(
            f'{batch.name} is a batch of another course. To switch course, cancel this '
            'enrollment with a reason and add a new one.'
        )
    refusal = batch.seat_refusal(exclude=enrollment) or same_batch_refusal(
        enrollment.lead_id, batch, exclude=enrollment,
    )
    if refusal:
        raise ActionRefused(refusal)
    shift = pick_shift(batch, shift)
    Placement.objects.create(
        enrollment=enrollment,
        course_batch=batch,
        from_batch=from_batch,
        kind=kind,
        started_on=on or timezone.localdate(),
        reason=reason,
        created_by=user,
    )
    enrollment.current_batch = batch
    enrollment.shift = shift
    fields = ['current_batch', 'shift', 'updated_at']
    if enrollment.batch_id is None:
        enrollment.batch = batch
        fields.append('batch')
    enrollment.save(update_fields=fields)
    return batch


def _free_seat(enrollment, *, kind, reason, user, on=None):
    """Take the (locked) enrollment out of its batch and add a seat history row."""
    left = enrollment.current_batch
    Placement.objects.create(
        enrollment=enrollment,
        course_batch=None,
        from_batch=left,
        kind=kind,
        started_on=on or timezone.localdate(),
        reason=reason,
        created_by=user,
    )
    enrollment.current_batch = None
    enrollment.shift = None
    enrollment.save(update_fields=['current_batch', 'shift', 'updated_at'])
    return left


def _last_placement(enrollment):
    return enrollment.placements.order_by('-created_at', '-id').first()


def seat_state(enrollment):
    """'seated' (in a batch now), 'paused', or 'none' (never placed, or left)."""
    if enrollment.current_batch_id:
        return 'seated'
    last = _last_placement(enrollment)
    return 'paused' if last is not None and last.kind == Placement.Kind.PAUSE else 'none'


def _must_be_able_to_sit(enrollment):
    if enrollment.status == Enrollment.Status.PENDING:
        raise ActionRefused('Confirm the enrollment first. A pending enrollment has no seat.')
    if enrollment.status not in Enrollment.SEAT_STATUSES:
        raise ActionRefused(
            f'This enrollment is {enrollment.get_status_display().lower()}, '
            'so it cannot sit in a batch.'
        )


def _code(batch):
    return batch.code if batch is not None else None


def _pause_teams_licence(enrollment, *, reason, user):
    from apps.lead.teams import pause_for_enrollment

    pause_for_enrollment(enrollment, reason=reason, user=user)


def _resume_teams_licence(enrollment, *, reason, user):
    from apps.lead.teams import resume_for_enrollment

    resume_for_enrollment(enrollment, reason=reason, user=user)


@transaction.atomic
def join_batch(enrollment, batch, *, user, reason='', on=None, shift=None):
    """Seat a confirmed enrollment that sits nowhere (confirmed without a batch, or reinstated)."""
    enrollment = _lock(enrollment)
    _must_be_able_to_sit(enrollment)
    state = seat_state(enrollment)
    if state == 'seated':
        raise ActionRefused(
            f'This student already sits in {enrollment.current_batch.name}. '
            'Use Move to change the batch.'
        )
    if state == 'paused':
        raise ActionRefused('This student is paused. Use Resume to bring them back.')
    reason = (reason or '').strip() or 'Joined the batch.'
    batch = _take_seat(enrollment, batch, kind=Placement.Kind.JOIN, reason=reason, user=user, on=on, shift=shift)
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.JOIN_BATCH,
        reason=reason,
        performed_by=user,
        before={'batch': None},
        after={'batch': _code(batch)},
    )
    return enrollment


@transaction.atomic
def move_batch(enrollment, batch, *, reason, user, on=None, shift=None):
    """Move a seated student to another batch of the same course.

    The money stays on the money batch (enrollment.batch). Only the seat moves.
    """
    enrollment = _lock(enrollment)
    _must_be_able_to_sit(enrollment)
    old = enrollment.current_batch
    if old is None:
        raise ActionRefused(
            'This student is not in a batch now. Use Join batch, or Resume if they are paused.'
        )
    if old.pk == batch.pk:
        raise ActionRefused(f'This student already sits in {old.name}.')
    batch = _take_seat(
        enrollment, batch, kind=Placement.Kind.MOVE, reason=reason, user=user, on=on,
        from_batch=old, shift=shift,
    )
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.SWITCH_BATCH,
        reason=reason,
        performed_by=user,
        before={'batch': _code(old)},
        after={'batch': _code(batch)},
    )
    return enrollment


@transaction.atomic
def change_shift(enrollment, shift, *, reason, user):
    """Move a seated student to another shift of the same batch."""
    enrollment = _lock(enrollment)
    _must_be_able_to_sit(enrollment)
    if enrollment.current_batch_id is None:
        raise ActionRefused('This student is not in a batch now.')
    if enrollment.shift_id == shift.pk:
        raise ActionRefused(f'This student is already in the {shift.shift.name} shift.')
    old = enrollment.shift
    enrollment.shift = pick_shift(enrollment.current_batch, shift)
    enrollment.save(update_fields=['shift', 'updated_at'])
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CHANGE_SHIFT,
        reason=reason,
        performed_by=user,
        before={'shift': _shift_name(old)},
        after={'shift': _shift_name(enrollment.shift)},
    )
    return enrollment


@transaction.atomic
def pause_enrollment(enrollment, *, reason, user, on=None):
    """Take a seated student out of their batch for now. The seat is freed; a
    Teams licence is paused, not freed."""
    enrollment = _lock(enrollment)
    _must_be_able_to_sit(enrollment)
    if enrollment.current_batch_id is None:
        raise ActionRefused('This student is not in a batch now, so there is nothing to pause.')
    left = _free_seat(enrollment, kind=Placement.Kind.PAUSE, reason=reason, user=user, on=on)
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.PAUSE,
        reason=reason,
        performed_by=user,
        before={'batch': _code(left)},
        after={'batch': None},
    )
    _pause_teams_licence(enrollment, reason=f'Paused: {reason}', user=user)
    return enrollment


@transaction.atomic
def resume_enrollment(enrollment, batch, *, reason, user, on=None, shift=None):
    """Bring a paused student back, into the batch they left or another of the same course."""
    enrollment = _lock(enrollment)
    _must_be_able_to_sit(enrollment)
    last = _last_placement(enrollment)
    if enrollment.current_batch_id or last is None or last.kind != Placement.Kind.PAUSE:
        raise ActionRefused('Only a paused student can resume.')
    batch = _take_seat(
        enrollment, batch, kind=Placement.Kind.RESUME, reason=reason, user=user, on=on,
        from_batch=last.from_batch, shift=shift,
    )
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.RESUME,
        reason=reason,
        performed_by=user,
        # The batch they paused from is on the seat history row (from_batch).
        before={'batch': None},
        after={'batch': _code(batch)},
    )
    _resume_teams_licence(enrollment, reason=f'Resumed: {reason}', user=user)
    return enrollment


def latest_placement(field):
    """The newest seat-history value of each enrollment, for .annotate()."""
    return Subquery(
        Placement.objects.filter(enrollment=OuterRef('pk'))
        .order_by('-created_at', '-id').values(field)[:1]
    )


def with_seat(queryset):
    """Adds seat_kind, seat_on and seat_from_name from each enrollment's newest seat-history row."""
    return queryset.annotate(
        seat_kind=latest_placement('kind'),
        seat_on=latest_placement('started_on'),
        seat_from_name=latest_placement('from_batch__name'),
    )


def with_payment_sums(queryset):
    """Adds what Enrollment.total_paid and pending_total read, so a list has no query per row.

    Only for reads: the sums don't follow a payment made after the row was loaded.
    Subqueries, not joins, so a filter that joins other rows can't count a payment twice.
    """
    def total(status):
        payments = Payment._base_manager.filter(enrollment=OuterRef('pk'), status=status)
        return Coalesce(
            Subquery(payments.order_by().values('enrollment').annotate(total=Sum('amount')).values('total')),
            Decimal('0'), output_field=DecimalField(max_digits=12, decimal_places=2),
        )

    return queryset.annotate(
        successful_sum=total(Payment.Status.SUCCESSFUL), pending_sum=total(Payment.Status.PENDING),
    )


SEAT_STATES = ('seated', 'paused', 'none')


def filter_seat(queryset, state):
    """Keep 'seated', 'paused' or 'none' enrollments. The queryset must come from with_seat()."""
    if state == 'seated':
        return queryset.filter(current_batch__isnull=False)
    queryset = queryset.filter(current_batch__isnull=True)
    if state == 'paused':
        return queryset.filter(seat_kind=Placement.Kind.PAUSE)
    return queryset.filter(Q(seat_kind__isnull=True) | ~Q(seat_kind=Placement.Kind.PAUSE))


def annotated_seat_state(enrollment):
    """seat_state() for an enrollment from with_seat(), with no extra query."""
    if enrollment.current_batch_id:
        return 'seated'
    return 'paused' if enrollment.seat_kind == Placement.Kind.PAUSE else 'none'


def batch_students(batch):
    """Who sits in a batch now, who is paused out of it, and who moved out of it.

    Each row says how the student got there. A student whose money batch is
    another batch moved in, so this batch's revenue leaves them out. A student
    who moved out keeps their money on their money batch.

    Each row also has its section on the batch page: 'students' (normal),
    'jrp', 'otj', 'repeat' (a repeat seat, whatever the join type) or
    'refund' (an approved refund case, apps.lead.refunds), and the
    money of the enrollment that holds the fee: the row's own, or for a repeat
    seat the first enrollment's ('money', with 'home_*'). 'changed_course'
    lists who left this money batch through Change course: their payments
    stay counted here.
    """
    enrollments = with_seat(
        Enrollment.objects.filter(status__in=Enrollment.SEAT_STATUSES)
    ).annotate(
        last_from=latest_placement('from_batch'),
    ).select_related(
        'lead', 'student', 'batch', 'current_batch', 'shift__shift', 'repeat_of__batch', 'changed_from__course',
    ).prefetch_related(
        'payments', 'adjustments', 'repeat_of__payments', 'repeat_of__adjustments',
    ).order_by('lead__full_name', 'id')

    seated = list(enrollments.filter(current_batch=batch))
    paused = list(enrollments.filter(
        current_batch__isnull=True, seat_kind=Placement.Kind.PAUSE, last_from=batch.pk,
    ))
    # Moving out: a move to another batch, or a pause here and a resume into another batch.
    moves_out = Placement.objects.filter(
        from_batch=batch, kind__in=(Placement.Kind.MOVE, Placement.Kind.RESUME),
    ).exclude(course_batch=batch)
    last_move_out = moves_out.filter(enrollment=OuterRef('pk')).order_by('-created_at', '-id')
    paused_ids = {e.id for e in paused}
    moved_out = [
        e for e in enrollments.filter(pk__in=moves_out.values('enrollment')).exclude(
            current_batch=batch,
        ).annotate(
            out_on=Subquery(last_move_out.values('started_on')[:1]),
            out_to=Subquery(last_move_out.values('course_batch')[:1]),
            out_how=Subquery(last_move_out.values('kind')[:1]),
        )
        if e.id not in paused_ids
    ]
    names = dict(
        CourseBatch.objects.filter(
            pk__in={e.last_from for e in seated if e.last_from} | {e.out_to for e in moved_out}
        ).values_list('pk', 'name')
    )
    kinds = dict(Placement.Kind.choices)

    from apps.lead.refunds import approved_enrollment_ids, batch_rows

    refunded_ids = approved_enrollment_ids([e.id for e in seated + paused])

    def section(e):
        # One section each: a refunded student is a refund, then a repeat seat
        # is a repeat whatever the join type.
        if e.id in refunded_ids:
            return 'refund'
        if e.is_repeat:
            return 'repeat'
        return {JoinType.JRP: 'jrp', JoinType.OTJ: 'otj'}.get(e.join_type, 'students')

    def money_row(e):
        home = e.repeat_of if e.repeat_of_id else e
        return {
            'join_type': e.join_type,
            'section': section(e),
            'is_repeat': e.is_repeat,
            'repeat_of': e.repeat_of_id,
            'ledger_repeat': e.ledger_repeat,
            'home_enrollment': home.pk,
            'home_batch': home.batch_id,
            'home_batch_name': home.batch.name if home.batch_id else None,
            'money': money_json(money_of(home)),
            # Credit from Change course: the course it was paid on.
            'credit_from_course': (
                home.changed_from.course.name if home.changed_from_id and home.changed_from else None
            ),
        }

    def row(e, *, paused_row=False):
        how = e.seat_kind
        from_id = None if paused_row else e.last_from
        return {
            **money_row(e),
            'enrollment': e.id,
            'lead': e.lead_id,
            'name': e.student.full_name if e.student_id else e.lead.display_name,
            'phone': e.lead.phone,
            'student_id': e.student.student_id if e.student_id else None,
            'status': e.status,
            'since': e.seat_on,
            'how': how,
            'how_display': kinds.get(how, ''),
            'from_batch': from_id,
            'from_batch_name': names.get(from_id),
            'money_batch': e.batch_id,
            'money_batch_name': e.batch.name if e.batch_id else None,
            'moved_in': e.batch_id is not None and e.batch_id != batch.pk,
            'shift': e.shift_id if e.current_batch_id == batch.pk else None,
            'shift_name': e.shift.shift.name if e.shift_id and e.current_batch_id == batch.pk else None,
        }

    def moved_out_row(e):
        return {
            **row(e),
            'since': e.out_on,
            'how': e.out_how,
            'how_display': kinds[e.out_how],
            'from_batch': batch.pk,
            'from_batch_name': batch.name,
            'moved_in': False,
            'to_batch': e.out_to,
            'to_batch_name': names.get(e.out_to),
            # Where they are now: the batch they moved to, a later batch, paused or gone.
            'seat_state': annotated_seat_state(e),
            'now_batch': e.current_batch_id,
            'now_batch_name': e.current_batch.name if e.current_batch_id else None,
        }

    changed = Enrollment.objects.filter(
        batch=batch, status=Enrollment.Status.TRANSFERRED, changed_to__isnull=False,
    ).select_related('lead', 'student', 'course').prefetch_related(
        'payments', 'adjustments', 'changed_to__course', 'changed_to__current_batch',
    ).distinct().order_by('lead__full_name', 'id')

    def changed_row(e):
        to = max(e.changed_to.all(), key=lambda n: n.pk)
        return {
            'enrollment': e.id,
            'lead': e.lead_id,
            'name': e.student.full_name if e.student_id else e.lead.display_name,
            'phone': e.lead.phone,
            'student_id': e.student.student_id if e.student_id else None,
            'join_type': e.join_type,
            'money': money_json(money_of(e)),
            'to_enrollment': to.pk,
            'to_course': to.course.name,
            'to_batch': to.current_batch_id,
            'to_batch_name': to.current_batch.name if to.current_batch_id else None,
            'changed_on': to.enrollment_date,
        }

    return {
        'sections': SECTION_ORDER,
        'seated': [row(e) for e in seated],
        'paused': [row(e, paused_row=True) for e in paused],
        'moved_out': [moved_out_row(e) for e in moved_out],
        'changed_course': [changed_row(e) for e in changed],
        'jrp_waiting': jrp_waiting(batch),
        # Refund cases of this batch (requirement 22): approved, and still open.
        **batch_rows(batch),
    }


# The batch sheet's sections of seated students, in the order the page shows
# them (requirement 26). Each seated row has exactly one `section`.
SECTION_ORDER = ['students', 'jrp', 'repeat', 'otj', 'refund']


def jrp_waiting(batch):
    """JRP leads who picked this batch at Add student and are not enrolled in its
    course yet: they show under JRP students as "Not enrolled yet"."""
    live = Enrollment.objects.filter(
        lead=OuterRef('pk'), course_id=batch.course_id,
    ).exclude(status=Enrollment.Status.CANCELLED)
    leads = Lead.objects.filter(
        preferred_batch=batch, join_type=JoinType.JRP, is_deleted=False,
    ).exclude(Exists(live)).select_related('assigned_counselor').order_by('full_name', 'id')
    return [
        {
            'lead': lead.pk,
            'name': lead.display_name,
            'phone': lead.phone,
            'counselor': lead.assigned_counselor_id,
            'counselor_name': lead.assigned_counselor.name if lead.assigned_counselor_id else None,
            'added_at': lead.created_at,
        }
        for lead in leads
    ]


@transaction.atomic
def cancel_enrollment(enrollment, *, reason, user, void_payments=False):
    """Cancel an enrollment, with a reason.

    With void_payments its payments are voided (with their receipts) and its
    fee invoice cancelled in the same step: for an enrollment made by mistake.
    Without, the money stays, to keep or refund. When no live enrollment is
    left, the lead is no longer counted as converted.
    """
    enrollment = _lock(enrollment)
    if enrollment.status == Enrollment.Status.CANCELLED:
        raise ActionRefused('This enrollment is already cancelled.')
    old_status = enrollment.status
    enrollment.status = Enrollment.Status.CANCELLED
    enrollment.updated_by = user
    enrollment.save(update_fields=['status', 'updated_by', 'updated_at'])
    if enrollment.current_batch_id:
        _free_seat(enrollment, kind=Placement.Kind.LEAVE, reason=reason, user=user)
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CANCEL,
        reason=reason,
        performed_by=user,
        before={'status': old_status},
        after={'status': enrollment.status},
    )
    if void_payments:
        _void_money(enrollment, reason=f'Enrollment cancelled: {reason}', user=user)
    unconvert_if_nothing_live(enrollment.lead, user)
    # The Teams licence stays with the student and shows "Action required".
    return enrollment


def _void_money(enrollment, *, reason, user):
    """Void the enrollment's payments (newest first, receipts with them) and cancel its other invoices."""
    from apps.invoices.models import Invoice
    from apps.invoices.services import cancel_invoice

    payments = Payment._base_manager.filter(
        enrollment=enrollment, status__in=[Payment.Status.PENDING, Payment.Status.SUCCESSFUL],
    ).order_by('-payment_date', '-id')
    for payment in payments:
        void_payment(payment, reason=reason, user=user)
    for invoice in Invoice.objects.filter(enrollment=enrollment, status=Invoice.Status.ACTIVE):
        cancel_invoice(invoice, reason=reason, user=user)


# Enrollments that do not make the lead a student.
NOT_LIVE = (Enrollment.Status.PENDING, Enrollment.Status.CANCELLED)


def unconvert_if_nothing_live(lead, user=None):
    """With every enrollment cancelled (or still pending), the lead is a lead again, not converted."""
    lead = Lead._base_manager.get(pk=lead.pk)
    if not lead.is_converted:
        return
    if Enrollment._base_manager.filter(lead=lead).exclude(status__in=NOT_LIVE).exists():
        return
    lead.is_converted = False
    lead.converted_at = None
    lead.save(update_fields=['is_converted', 'converted_at', 'lead_score'])


@transaction.atomic
def reinstate_enrollment(enrollment, *, reason, user):
    """Undo a cancel: the enrollment goes back to the status it had before."""
    enrollment = _lock(enrollment)
    if enrollment.status != Enrollment.Status.CANCELLED:
        raise ActionRefused('Only a cancelled enrollment can be reinstated.')
    last_cancel = enrollment.history.filter(
        action=EnrollmentHistory.Action.CANCEL,
    ).order_by('-created_at', '-id').first()
    restored = (last_cancel.before.get('status') if last_cancel else None) or (
        Enrollment.Status.ACTIVE
    )
    enrollment.status = restored
    enrollment.updated_by = user
    enrollment.save(update_fields=['status', 'updated_by', 'updated_at'])
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.REINSTATE,
        reason=reason,
        performed_by=user,
        before={'status': Enrollment.Status.CANCELLED},
        after={'status': restored},
    )
    # Back to a live enrollment: the lead is converted again.
    if restored not in NOT_LIVE and enrollment.student_id:
        mark_converted(Lead._base_manager.get(pk=enrollment.lead_id), user)
    return enrollment


# Statuses Change status can set. Confirm, Cancel and Reinstate have their own actions.
STATUS_CHOICES = (
    Enrollment.Status.CONFIRMED, Enrollment.Status.ACTIVE, Enrollment.Status.COMPLETED,
    Enrollment.Status.DROPPED_OUT, Enrollment.Status.TRANSFERRED,
)
LEAVING_STATUSES = (Enrollment.Status.DROPPED_OUT, Enrollment.Status.TRANSFERRED)


@transaction.atomic
def change_status(enrollment, status, *, reason, user):
    """Set a confirmed enrollment's status, with a reason.

    Dropping out or transferring frees the seat. Coming back from those
    leaves the student without a seat until Join batch.
    """
    enrollment = _lock(enrollment)
    old_status = enrollment.status
    if old_status == Enrollment.Status.PENDING:
        raise ActionRefused('Confirm the enrollment first.')
    if old_status == Enrollment.Status.CANCELLED:
        raise ActionRefused('This enrollment is cancelled. Use Reinstate to reopen it.')
    if status not in STATUS_CHOICES:
        raise ActionRefused('Pick another status.')
    if status == old_status:
        raise ActionRefused(f'This enrollment is already {enrollment.get_status_display().lower()}.')
    enrollment.status = status
    enrollment.updated_by = user
    enrollment.save(update_fields=['status', 'updated_by', 'updated_at'])
    if status in LEAVING_STATUSES and enrollment.current_batch_id:
        _free_seat(enrollment, kind=Placement.Kind.LEAVE, reason=reason, user=user)
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CHANGE_STATUS,
        reason=reason,
        performed_by=user,
        before={'status': old_status},
        after={'status': status},
    )
    return enrollment


def mark_converted(lead, user=None):
    """Note when the lead became a student (only the first time). It gets the Enrolled action,
    and its open follow-ups are cancelled (not its payment follow-ups), so nobody is
    reminded to call someone who has already joined."""
    from apps.lead import actions, next_batch
    from apps.lead.followup_cancel import cancel_for_new_student

    if lead.is_converted:
        return
    lead.is_converted = True
    lead.converted_at = timezone.now()
    lead.save(update_fields=['is_converted', 'converted_at', 'lead_score'])
    actions.on_converted(lead, user=user)
    next_batch.joined(lead, user=user)
    cancel_for_new_student(lead, user=user)


def hand_added_student(lead):
    """The one student with no lead who has this lead's phone or email, if there is exactly one."""
    from apps.lead.phones import with_phone
    from apps.student.models import Student

    loose = Student.objects.filter(lead__isnull=True)
    ids = set(with_phone(loose, lead.phone, lead.secondary_phone).values_list('id', flat=True))
    if (lead.email or '').strip():
        ids |= set(loose.filter(email__iexact=lead.email.strip()).values_list('id', flat=True))
    return loose.get(pk=ids.pop()) if len(ids) == 1 else None


def _link_student(student, lead, *, enrollment, user):
    """Make a hand-added student the lead's: fill in what it lacks from the lead."""
    student.lead = lead
    for field in ('phone', 'secondary_phone', 'email', 'address'):
        if not getattr(student, field) and getattr(lead, field):
            setattr(student, field, getattr(lead, field))
    student.source = student.source or lead.source
    student.assigned_counselor = student.assigned_counselor or lead.assigned_counselor
    linked = (
        f'Linked to lead {lead.reference_number} when the {enrollment.course.name} '
        f'enrollment was confirmed.'
    )
    student.notes = f'{student.notes}\n\n{linked}'.strip() if student.notes else linked
    student.updated_by = user
    student.save()


def student_for_lead(lead, *, enrollment, user):
    """The lead's student, made from the lead's details the first time.

    A student added by hand with the lead's phone or email (and no lead) is
    used instead of making a second one. Also marks the lead converted.
    Returns (student, created).
    """
    from apps.student.models import Student

    student = Student.objects.filter(lead=lead).order_by('id').first()
    if student is None:
        # Added by hand on the Students page before the enrollment was confirmed:
        # the same person, so it becomes the lead's student instead of a second one.
        student = hand_added_student(lead)
        if student is not None:
            _link_student(student, lead, enrollment=enrollment, user=user)
    created = student is None
    if created:
        student = Student.objects.create(
            full_name=lead.full_name,
            phone=lead.phone or '',
            secondary_phone=lead.secondary_phone,
            email=lead.email,
            address=lead.address,
            source=lead.source,
            assigned_counselor=lead.assigned_counselor,
            lead=lead,
            enrolled_at=enrollment.enrollment_date,
            notes=(
                f'Became a student when the {enrollment.course.name} enrollment was '
                f'confirmed (lead {lead.reference_number}).'
            ),
            created_by=user,
        )
    mark_converted(lead, user)
    return student, created


def lead_for_student(student, *, user):
    """The student's lead. A student added by hand gets one made from their details.

    An enrollment hangs off a lead, so a hand-added student needs one to join
    a batch. The lead is linked to the student straight away; the caller's
    transaction undoes both when the enrollment is refused. No assignment
    email: the counselor already has the student.
    """
    from apps.student.models import Student

    student = Student.objects.select_for_update().get(pk=student.pk)
    if student.lead_id:
        return Lead._base_manager.get(pk=student.lead_id)
    lead = Lead(
        full_name=student.full_name,
        phone=student.phone or None,
        secondary_phone=student.secondary_phone,
        email=student.email,
        address=student.address,
        source=student.source,
        branch=student.branch,
        assigned_counselor=student.assigned_counselor,
        created_by=user,
    )
    lead._skip_assign_notice = True
    lead.save()
    if not lead.assignment_seen:
        Lead._base_manager.filter(pk=lead.pk).update(assignment_seen=True)
    made = f'Lead {lead.reference_number} made when the student was put in a batch.'
    student.lead = lead
    student.notes = f'{student.notes}\n\n{made}'.strip() if student.notes else made
    student.updated_by = user
    student.save(update_fields=['lead', 'notes', 'updated_by', 'updated_at'])
    return lead


def issue_fee_invoice(enrollment, *, user, email=True):
    """Make the course-fee invoice for an enrollment, unless it has an active one.

    With email=True the invoice is emailed on its own. Confirm passes False and
    sends it with the confirmation email instead.
    """
    from apps.invoices.services import create_invoice
    from apps.lead.emails import invoice_again

    # A repeat seat has no fee of its own, and an OTJ fee is billed to the
    # partner (apps.otj), so neither gets a fee invoice.
    if enrollment.is_repeat or enrollment.join_type == JoinType.OTJ:
        return None
    if enrollment.invoices.filter(type='enrollment', status='active').exists():
        return None
    invoice = create_invoice(
        enrollment=enrollment,
        invoice_type='enrollment',
        amount=enrollment.agreed_amount,
        created_by=user,
    )
    if email:
        invoice_again(invoice, user=user)
    return invoice


@transaction.atomic
def reissue_fee_invoice(enrollment, *, user):
    """Make a new fee invoice after the old one was cancelled."""
    enrollment = _lock(enrollment)
    if enrollment.status not in Enrollment.SEAT_STATUSES:
        raise ActionRefused('A fee invoice is made only for a confirmed enrollment.')
    invoice = issue_fee_invoice(enrollment, user=user)
    if invoice is None:
        raise ActionRefused('This enrollment already has an active fee invoice.')
    return invoice


def net_paid(enrollment):
    """Successful payments less refunds."""
    return Decimal(enrollment.total_paid) - enrollment.refunds_total


def _npr(amount):
    from apps.lead.emails import npr

    return npr(amount)


def has_money(lead):
    """The lead has a confirmed enrollment, or payments that count (pending or successful)."""
    enrollments = Enrollment._base_manager.filter(lead=lead)
    return (
        enrollments.exclude(status__in=[Enrollment.Status.PENDING, Enrollment.Status.CANCELLED]).exists()
        or Payment._base_manager.filter(
            enrollment__lead=lead, status__in=[Payment.Status.PENDING, Payment.Status.SUCCESSFUL],
        ).exists()
    )


def payment_refusal(enrollment, amount, *, pending_too=True, leave_out=None):
    """Why a payment of `amount` can't be taken, or None.

    A payment can't be more than what is left to pay, so a typo (100000 for
    10000) is caught before a receipt goes to the student. With pending_too,
    payments still pending count as on their way; leave_out is a pending
    payment being confirmed now.
    """
    if enrollment.ledger_repeat:
        return 'This is a repeat seat of someone who enrolled before the CRM: it takes no payments.'
    if enrollment.repeat_of_id:
        home = enrollment.repeat_of
        return (
            f'This is a repeat seat. Payments go on the first enrollment'
            f'{f" ({home.batch.name})" if home.batch_id else ""}.'
        )
    if enrollment.join_type == JoinType.OTJ:
        return "This is an OTJ student: the partner pays. Record it on the partner's OTJ batch."
    left = Decimal(enrollment.remaining_amount)
    if pending_too:
        left -= enrollment.pending_total
        if leave_out is not None and leave_out.status == Payment.Status.PENDING:
            left += leave_out.amount
    if left <= 0:
        return 'Nothing is left to pay on this enrollment.'
    if Decimal(amount) > left:
        return f'This is more than what is left to pay ({_npr(left)}). Check the amount.'
    return None


def payment_date_refusal(value):
    """Why a payment can't be dated `value` (a datetime or a date), or None.

    A payment can be dated at most one day ahead, so a typo such as 2062 for
    2026 is caught instead of hiding the payment from today's figures.
    """
    from datetime import date, datetime, timedelta
    from zoneinfo import ZoneInfo

    if value is None:
        return None
    now = timezone.now()
    if isinstance(value, datetime):
        too_late = value > now + timedelta(days=1)
    elif isinstance(value, date):
        too_late = value > now.astimezone(ZoneInfo('Asia/Kathmandu')).date() + timedelta(days=1)
    else:
        return None
    if too_late:
        return 'The payment date is in the future. Check the date.'
    return None


def default_agent(lead, user):
    """Who a new sale is credited to: the lead's counselor, else the user making it."""
    counselor = lead.assigned_counselor
    if counselor is not None and counselor.is_active:
        return counselor
    return user


@transaction.atomic
def change_agent(enrollment, *, agent, reason, user):
    """Credit the sale to another agent, with a reason in the history."""
    enrollment = _lock(enrollment)
    if agent.pk == enrollment.sold_by_id:
        raise ActionRefused(f'{agent.name} is already the counselor of this enrollment.')
    before = enrollment.sold_by
    enrollment.sold_by = agent
    enrollment.updated_by = user
    enrollment.save(update_fields=['sold_by', 'updated_by', 'updated_at'])
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CHANGE_AGENT,
        reason=reason,
        performed_by=user,
        before={'agent': before.name if before else None, 'agent_id': before.pk if before else None},
        after={'agent': agent.name, 'agent_id': agent.pk},
    )
    return enrollment


@transaction.atomic
def confirm_enrollment(enrollment, *, user, due_dates=None, first_payment=None, agent=None, require_payment=True):
    """Confirm a pending enrollment: the moment a lead becomes a student.

    In one step: the enrollment is confirmed, the lead's student is found or
    made, the enrollment is linked to it, the lead is marked converted, a
    history row is written and the fee invoice is made.

    Something must be paid first (unless discounts leave nothing of the
    agreed amount to pay); the rest can be paid later or in parts.
    first_payment ({'amount', 'payment_method', 'payment_date',
    'transaction_reference', 'notes'}) records that payment in the same step,
    so a refused confirm keeps no payment either.

    due_dates is a list of {'due_on', 'amount'} that adds up to the agreed
    amount, or to what is left after the payments and discounts so far (the
    first payment included). In the second case the part already covered is
    added as a first due date, so the plan still adds up to the agreed amount.
    Without due_dates, the whole amount is due on the confirm day.
    """
    enrollment = _lock(enrollment)
    if enrollment.status != Enrollment.Status.PENDING:
        raise ActionRefused('Only a pending enrollment can be confirmed.')
    if not enrollment.student_id and not (enrollment.lead.full_name or '').strip():
        raise ActionRefused("Add the lead's full name before confirming.")
    payment = None
    if first_payment:
        refusal = payment_refusal(enrollment, first_payment['amount'])
        if refusal:
            raise ActionRefused(refusal)
        payment = Payment.objects.create(
            enrollment=enrollment, status=Payment.Status.SUCCESSFUL, received_by=user,
            payment_date=first_payment.get('payment_date') or timezone.now(),
            amount=first_payment['amount'],
            account=first_payment.get('account'),
            payment_method=first_payment.get('payment_method') or None,
            transaction_reference=first_payment.get('transaction_reference') or None,
            notes=first_payment.get('notes') or None,
        )
    # Credit from an earlier course (Change course) counts as paid here.
    to_pay = enrollment.agreed_amount - enrollment.discounts_total
    # Change course passes require_payment=False: the student is already one.
    if require_payment and to_pay > 0 and net_paid(enrollment) + enrollment.credits_total <= 0:
        raise ActionRefused('Record a payment first. An enrollment is confirmed once something is paid.')
    if due_dates:
        due_dates = _confirm_parts(enrollment, due_dates)
    elif enrollment.agreed_amount > 0:
        due_dates = [{'due_on': timezone.localdate(), 'amount': enrollment.agreed_amount}]
    lead = Lead._base_manager.select_for_update().get(pk=enrollment.lead_id)

    # Confirm takes a seat in the chosen batch. A full or closed batch stops
    # the confirm, and the whole step is undone.
    if enrollment.batch_id:
        chosen = enrollment.shift if enrollment.shift_id and enrollment.shift.course_batch_id == enrollment.batch_id else None
        _take_seat(
            enrollment, enrollment.batch,
            kind=Placement.Kind.JOIN,
            reason='Joined when the enrollment was confirmed.',
            user=user,
            shift=chosen,
        )

    if enrollment.student_id:
        student, created = enrollment.student, False
        mark_converted(lead, user)
    else:
        student, created = student_for_lead(lead, enrollment=enrollment, user=user)

    enrollment.student = student
    enrollment.status = Enrollment.Status.CONFIRMED
    enrollment.updated_by = user
    # The sale: its day, and the agent it counts for (picked at confirm, else
    # the one set on the enrollment, else the lead's counselor).
    enrollment.confirmed_at = timezone.now()
    if agent is not None:
        enrollment.sold_by = agent
    elif enrollment.sold_by_id is None:
        enrollment.sold_by = default_agent(lead, user)
    enrollment.save(update_fields=[
        'student', 'status', 'updated_by', 'updated_at', 'confirmed_at', 'sold_by',
    ])
    from apps.lead.enquiries import win_for_enrollment

    win_for_enrollment(enrollment, user=user)
    if due_dates:
        _make_plan(
            enrollment, due_dates, reason='Set when the enrollment was confirmed.', user=user,
        )
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CONFIRM,
        reason=(
            'Enrollment confirmed. The lead is now a student.' if created
            else 'Enrollment confirmed.'
        ),
        performed_by=user,
        before={'status': Enrollment.Status.PENDING},
        after={
            'status': enrollment.status,
            'student': student.student_id,
            'batch': enrollment.current_batch.code if enrollment.current_batch else None,
            'due_dates': _parts_json(due_dates or []),
            'agent': enrollment.sold_by.name if enrollment.sold_by_id else None,
            'agent_id': enrollment.sold_by_id,
        },
    )
    from apps.lead.emails import enrollment_confirmed

    invoice = issue_fee_invoice(enrollment, user=user, email=False)
    if invoice is not None:
        enrollment_confirmed(enrollment, invoice, user=user)
    if payment is not None:
        issue_receipt(payment, user=user)
    if enrollment.join_type == JoinType.OTJ:
        from apps.otj.services import link_enrollment

        link_enrollment(enrollment)
    return enrollment


def _has_active_receipt(payment):
    return payment.invoices.filter(status='active').exists()


def _make_receipt(payment, *, user):
    from apps.invoices.services import create_invoice

    return create_invoice(
        enrollment=payment.enrollment,
        invoice_type='payment',
        amount=payment.amount,
        payment=payment,
        created_by=user,
    )


def issue_receipt(payment, *, user):
    """Make the receipt for a successful payment, once, and email it to the student."""
    from apps.lead.emails import payment_received

    if payment.status != Payment.Status.SUCCESSFUL or _has_active_receipt(payment):
        return None
    invoice = _make_receipt(payment, user=user)
    payment_received(payment, invoice, user=user)
    return invoice


@transaction.atomic
def reissue_receipt(payment, *, user):
    """Make a new receipt after the old one was cancelled, and email it."""
    from apps.lead.emails import invoice_again

    payment = _lock(payment)
    if payment.status != Payment.Status.SUCCESSFUL:
        raise ActionRefused('A receipt is made only for a successful payment.')
    if _has_active_receipt(payment):
        raise ActionRefused('This payment already has an active receipt.')
    invoice = _make_receipt(payment, user=user)
    invoice_again(invoice, user=user)
    return invoice


@transaction.atomic
def confirm_payment(payment, *, user):
    """Pending -> successful (the money arrived). Issues the receipt."""
    payment = _lock(payment)
    if payment.status != Payment.Status.PENDING:
        raise ActionRefused('Only a pending payment can be confirmed.')
    refusal = payment_refusal(_lock(payment.enrollment), payment.amount, leave_out=payment)
    if refusal:
        raise ActionRefused(refusal)
    payment.status = Payment.Status.SUCCESSFUL
    payment.save(update_fields=['status'])
    issue_receipt(payment, user=user)
    return payment


@transaction.atomic
def void_payment(payment, *, reason, user):
    """A wrong payment is voided, never edited or deleted. Record a new one if needed."""
    payment = _lock(payment)
    if payment.status not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
        raise ActionRefused(
            f'A {payment.get_status_display().lower()} payment can\'t be voided.'
        )
    if payment.status == Payment.Status.SUCCESSFUL:
        # Refunds can't be more than what was paid, the same as for a new refund.
        enrollment = _lock(payment.enrollment)
        if payment.amount > enrollment.total_paid - enrollment.refunds_total:
            raise ActionRefused(
                f"This payment can't be voided: the refunds ({_npr(enrollment.refunds_total)}) "
                'would be more than what was paid.'
            )
    old_status = payment.status
    payment.status = Payment.Status.VOIDED
    payment.void_reason = reason
    payment.voided_by = user
    payment.voided_at = timezone.now()
    payment.save(update_fields=['status', 'void_reason', 'voided_by', 'voided_at'])
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.VOID_PAYMENT,
        reason=reason,
        performed_by=user,
        before={'payment': payment.id, 'amount': str(payment.amount), 'status': old_status},
        after={'payment': payment.id, 'amount': str(payment.amount), 'status': payment.status},
    )
    # Its receipt no longer stands for real money, so it is cancelled too.
    from apps.invoices.services import cancel_invoice

    for receipt in payment.invoices.filter(status='active'):
        cancel_invoice(receipt, reason=f'Payment voided: {reason}', user=user)
    from apps.lead.payment_corrections import outdate_waiting

    outdate_waiting(payment)
    return payment


def change_payment_account(payment, *, account, reason, user):
    """Move a payment to another account. The amount and status stay; the change is logged.

    Only for remove_payment_account. Changing one payment's account takes two
    people (apps.lead.payment_corrections).
    """
    payment = _lock(payment)
    if payment.account_id == account.pk:
        raise ActionRefused('The payment is already in this account.')
    before = payment.account_name
    payment.account = account
    payment.save(update_fields=['account'])
    EnrollmentHistory.record(
        enrollment=payment.enrollment,
        action=EnrollmentHistory.Action.CHANGE_ACCOUNT,
        reason=f'{before or "No account"} → {account.name}: {reason}',
        performed_by=user,
        before={'payment': payment.id, 'amount': str(payment.amount), 'account': before},
        after={'payment': payment.id, 'amount': str(payment.amount), 'account': account.name},
    )
    return payment


def remove_payment_account(account, *, move_to, user):
    """Move every payment of an account to another one (each logged), then delete it."""
    if move_to.pk == account.pk:
        raise ActionRefused('Pick another account.')
    reason = f'Account "{account.name}" removed'
    moved = 0
    for payment in Payment.objects.filter(account=account).order_by('pk'):
        change_payment_account(payment, account=move_to, reason=reason, user=user)
        moved += 1
    # B2B: money received for trainings.
    moved += account.training_payments.update(account=move_to)
    # B2B: expenses paid from it.
    moved += Expense._base_manager.filter(account=account).update(account=move_to)
    account.delete()
    return moved


# The most a money field (12 digits, 2 of them decimals) holds, such as the balance.
MAX_AMOUNT = Decimal('9999999999.99')


@transaction.atomic
def add_adjustment(enrollment, *, kind, amount, reason, user):
    """Add an extra charge, discount, write-off or refund, with a history row.

    A refund can't be more than what was paid and not yet refunded. A write-off
    can't be more than what is due. A discount can't be more than the fee
    (after earlier discounts and write-offs); when the student already paid,
    it may leave a credit we owe them, to be refunded. An extra charge can't
    take what is due above MAX_AMOUNT.
    """
    enrollment = _lock(enrollment)
    if kind not in Adjustment.BY_HAND:
        raise ActionRefused('This kind of money entry is made only by Change course.')
    if enrollment.ledger_repeat:
        raise ActionRefused('This is a repeat seat of someone who enrolled before the CRM: it takes no money entries.')
    if enrollment.repeat_of_id:
        raise ActionRefused('This is a repeat seat. Money entries go on the first enrollment.')
    balance_before = enrollment.remaining_amount
    if kind == Adjustment.Kind.EXTRA_CHARGE and balance_before + amount > MAX_AMOUNT:
        raise ActionRefused(
            f"An extra charge can't take what is due above {_npr(MAX_AMOUNT)}. Check the amount."
        )
    if kind == Adjustment.Kind.DISCOUNT:
        t = enrollment.adjustment_totals()
        fee = (
            enrollment.agreed_amount + t[Adjustment.Kind.EXTRA_CHARGE]
            - t[Adjustment.Kind.DISCOUNT] - t[Adjustment.Kind.WRITE_OFF]
            - t[Adjustment.Kind.MOVED_OUT] - t[Adjustment.Kind.CREDIT]
        )
        if amount > fee:
            raise ActionRefused(
                f"A discount can't be more than the fee ({_npr(max(fee, 0))} "
                'after earlier discounts and write-offs).'
            )
    if kind == Adjustment.Kind.REFUND:
        refundable = enrollment.total_paid - enrollment.refunds_total
        if amount > refundable:
            raise ActionRefused(
                f'Only {refundable} can be refunded: that is what was paid '
                f'and not refunded yet.'
            )
    if kind == Adjustment.Kind.WRITE_OFF and amount > balance_before:
        raise ActionRefused(
            f'Only {max(balance_before, 0)} is due, so no more than that can be written off.'
        )
    adjustment = Adjustment.objects.create(
        enrollment=enrollment,
        kind=kind,
        amount=amount,
        reason=reason,
        created_by=user,
    )
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=kind,  # the four kinds share their names with history actions
        reason=reason,
        performed_by=user,
        before={'amount': str(amount), 'balance': str(balance_before)},
        after={'amount': str(amount), 'balance': str(enrollment.remaining_amount)},
    )
    return adjustment


# ---------------------------------------------------------------- due dates


def current_plan(enrollment):
    """The newest payment plan, or None. Uses the prefetch cache when the view loaded it."""
    plans = list(enrollment.payment_plans.all())  # newest first
    return plans[0] if plans else None


def _clean_parts(enrollment, parts):
    """Due dates must add up to the agreed amount. Returns them oldest first."""
    if not parts:
        raise ActionRefused('Add at least one due date.')
    total = sum((Decimal(p['amount']) for p in parts), Decimal('0'))
    if total != enrollment.agreed_amount:
        raise ActionRefused(
            f'The due dates add up to {total}, but the total is '
            f'{enrollment.agreed_amount}.'
        )
    return sorted(parts, key=lambda p: p['due_on'])


def _confirm_parts(enrollment, parts):
    """Due dates at confirm: for the agreed amount, or only for what is left to pay.

    What is already covered (payments less refunds, discounts and write-offs)
    becomes the first part, due on the confirm day or the earliest date
    given, so it shows as paid and the plan adds up to the agreed amount.
    """
    if not parts:
        raise ActionRefused('Add at least one due date.')
    total = sum((Decimal(p['amount']) for p in parts), Decimal('0'))
    if total == enrollment.agreed_amount:
        return _clean_parts(enrollment, parts)
    totals = enrollment.adjustment_totals()
    covered = (
        net_paid(enrollment)
        + totals[Adjustment.Kind.DISCOUNT]
        + totals[Adjustment.Kind.WRITE_OFF]
        + totals[Adjustment.Kind.CREDIT]
    )
    covered = min(max(covered, Decimal('0')), enrollment.agreed_amount)
    left = enrollment.agreed_amount - covered
    if covered <= 0 or total != left:
        raise ActionRefused(
            f'The due dates add up to {total}, but {left} is left to pay '
            f'of the total {enrollment.agreed_amount}.'
        )
    parts = sorted(parts, key=lambda p: p['due_on'])
    first_day = min(timezone.localdate(), parts[0]['due_on'])
    return [{'due_on': first_day, 'amount': covered}, *parts]


def _parts_json(parts):
    """Due dates as plain values for a history row."""
    def get(part, key):
        return part[key] if isinstance(part, dict) else getattr(part, key)

    return [
        {'due_on': get(p, 'due_on').isoformat(), 'amount': str(get(p, 'amount'))}
        for p in parts
    ]


def _make_plan(enrollment, parts, *, reason, user):
    plan = PaymentPlan.objects.create(
        enrollment=enrollment, reason=reason, created_by=user,
    )
    for part in parts:
        Installment.objects.create(plan=plan, due_on=part['due_on'], amount=part['amount'])
    return plan


@transaction.atomic
def set_due_dates(enrollment, parts, *, reason, user):
    """Change the due dates, with a reason. The old plan is kept; the new one counts."""
    enrollment = _lock(enrollment)
    if enrollment.status not in Enrollment.SEAT_STATUSES:
        raise ActionRefused('Due dates can be set only on a confirmed enrollment.')
    parts = _clean_parts(enrollment, parts)
    old = current_plan(enrollment)
    _make_plan(enrollment, parts, reason=reason, user=user)
    EnrollmentHistory.record(
        enrollment=enrollment,
        action=EnrollmentHistory.Action.CHANGE_DUE_DATES,
        reason=reason,
        performed_by=user,
        before={'due_dates': _parts_json(old.installments.all()) if old else []},
        after={'due_dates': _parts_json(parts)},
    )
    return enrollment


def due_rows(enrollment, *, today=None, paid=None):
    """What the student has to pay, oldest due date first, and how much of each is paid.

    The rows are the parts of the newest payment plan, plus each extra charge,
    due on the day it was added. With no plan, the agreed amount is one row
    with no due date. Payments (less refunds), discounts and write-offs fill
    the oldest row first.

    Each row: kind ('part' or 'extra_charge'), due_on, amount, paid, left,
    status ('paid', 'part_paid', 'due' or 'late') and days_late. Pass paid
    when the caller has already summed the successful payments.
    """
    today = today or timezone.localdate()
    totals = enrollment.adjustment_totals()
    plan = current_plan(enrollment)

    rows = []
    if plan:
        rows += [
            {'kind': 'part', 'due_on': part.due_on, 'amount': part.amount}
            for part in plan.installments.all()
        ]
    elif enrollment.agreed_amount > 0:
        rows.append({'kind': 'part', 'due_on': None, 'amount': enrollment.agreed_amount})
    rows += [
        {'kind': 'extra_charge', 'due_on': timezone.localdate(a.created_at), 'amount': a.amount}
        for a in enrollment.adjustments.all()
        if a.kind == Adjustment.Kind.EXTRA_CHARGE
    ]
    # Oldest first; a row with no due date goes last.
    rows.sort(key=lambda r: (r['due_on'] is None, r['due_on'] or today))

    paid = enrollment.total_paid if paid is None else paid
    credit = max(
        Decimal(paid)
        - totals[Adjustment.Kind.REFUND]
        + totals[Adjustment.Kind.DISCOUNT]
        + totals[Adjustment.Kind.WRITE_OFF]
        + totals[Adjustment.Kind.MOVED_OUT]
        + totals[Adjustment.Kind.CREDIT],
        Decimal('0'),
    )
    for row in rows:
        filled = min(row['amount'], credit)
        credit -= filled
        left = row['amount'] - filled
        late = left > 0 and row['due_on'] is not None and row['due_on'] < today
        if left <= 0:
            status = 'paid'
        elif late:
            status = 'late'
        elif filled > 0:
            status = 'part_paid'
        else:
            status = 'due'
        row.update(
            paid=filled,
            left=left,
            status=status,
            days_late=(today - row['due_on']).days if late else 0,
        )
    return rows


# ---------------------------------------------------------------- money of one enrollment


def money_of(enrollment):
    """fee, paid, credit and due of one enrollment. Uses the prefetch when the view loaded it.

    fee: what it charges (agreed + extra charges - discounts - write-offs -
    the part dropped by Change course). paid: successful payments less
    refunds. credit: paid on an earlier course (Change course). due: fee -
    credit - paid; below 0 means we owe the student.
    """
    kinds = Adjustment.Kind
    t = enrollment.adjustment_totals()
    paid = sum(
        (p.amount for p in enrollment.payments.all() if p.status == Payment.Status.SUCCESSFUL), Decimal('0'),
    ) - t[kinds.REFUND]
    fee = (
        enrollment.agreed_amount + t[kinds.EXTRA_CHARGE]
        - t[kinds.DISCOUNT] - t[kinds.WRITE_OFF] - t[kinds.MOVED_OUT]
    )
    credit = t[kinds.CREDIT]
    return {'fee': fee, 'paid': paid, 'credit': credit, 'due': fee - credit - paid}


def money_json(money):
    return {key: str(value) for key, value in money.items()}


# ---------------------------------------------------------------- repeat seats


@transaction.atomic
def add_repeat(enrollment, batch, *, user, reason='', on=None, shift=None):
    """Seat the student again in another batch of the same course, with no new fee.

    Makes a repeat enrollment (repeat_of = the paid one) that is confirmed at
    once, takes a seat in `batch` and has a fee of 0: no invoice, no payments.
    The money, paid or due, stays on the first enrollment. Asked on a repeat
    seat, the repeat is of that seat's first enrollment.
    """
    home = _lock(enrollment)
    if home.repeat_of_id:
        home = _lock(home.repeat_of)
    if home.status not in Enrollment.SEAT_STATUSES:
        raise ActionRefused('Only a confirmed, active or completed enrollment can be repeated.')
    if batch.course_id != home.course_id:
        raise ActionRefused(
            f'{batch.name} is a batch of another course. A repeat is in a batch of '
            f'{home.course.name}. To take another course, use Change course.'
        )
    reason = (reason or '').strip() or f'Repeats {home.course.name} in {batch.name}.'
    now = timezone.now()
    repeat = Enrollment.objects.create(
        lead=home.lead, student=home.student, course=home.course, join_type=home.join_type,
        repeat_of=home, enrollment_date=timezone.localdate(), status=Enrollment.Status.CONFIRMED,
        listed_fee=0, agreed_amount=0, branch=home.branch, created_by=user, updated_by=user,
        sold_by=home.sold_by, confirmed_at=now, remarks=reason,
    )
    batch = _take_seat(repeat, batch, kind=Placement.Kind.JOIN, reason=reason, user=user, on=on, shift=shift)
    EnrollmentHistory.record(
        enrollment=repeat, action=EnrollmentHistory.Action.REPEAT, reason=reason, performed_by=user,
        before={}, after={'batch': _code(batch), 'repeat_of': home.pk},
    )
    EnrollmentHistory.record(
        enrollment=home, action=EnrollmentHistory.Action.REPEAT, reason=reason, performed_by=user,
        before={}, after={'batch': _code(batch), 'repeat': repeat.pk},
    )
    return repeat


def ledger_enrolled(lead):
    """True when the old sheet (Ledger) says this person enrolled: a sheet row's
    enrollment status is "Enrolled"."""
    from apps.lead.models import LeadSheetRow

    return LeadSheetRow._base_manager.filter(lead=lead, enrollment_status__iexact='enrolled').exists()


@transaction.atomic
def add_ledger_repeat(lead, batch, *, user, reason='', on=None, shift=None):
    """Seat someone who enrolled before the CRM (Ledger: the sheet says Enrolled)
    in a batch again, as a repeat: a confirmed enrollment marked ledger_repeat,
    with a fee of 0, so no invoice and no payments. The lead becomes a student
    (made from the lead the first time), like a confirmed enrollment.
    """
    from apps.lead.models import Lead

    lead = Lead._base_manager.select_for_update(of=('self',)).get(pk=lead.pk)
    if lead.is_deleted:
        raise ActionRefused('This lead is in the recycle bin.')
    if not ledger_enrolled(lead):
        raise ActionRefused('Only someone the old sheet shows as Enrolled can repeat from Ledger.')
    course = batch.course
    if live_enrollments_of_course(lead.pk, course.pk).exists():
        raise ActionRefused(
            f'They already have a {course.name} enrollment. Use Repeat on that enrollment instead.'
        )
    reason = (reason or '').strip() or f'Repeats {course.name} in {batch.name} (enrolled before the CRM).'
    repeat = Enrollment.objects.create(
        lead=lead, course=course, ledger_repeat=True, enrollment_date=timezone.localdate(),
        status=Enrollment.Status.CONFIRMED, listed_fee=0, agreed_amount=0, branch=lead.branch,
        created_by=user, updated_by=user, confirmed_at=timezone.now(), remarks=reason,
    )
    student, _created = student_for_lead(lead, enrollment=repeat, user=user)
    Enrollment.objects.filter(pk=repeat.pk).update(student=student)
    repeat.student = student
    batch = _take_seat(repeat, batch, kind=Placement.Kind.JOIN, reason=reason, user=user, on=on, shift=shift)
    EnrollmentHistory.record(
        enrollment=repeat, action=EnrollmentHistory.Action.REPEAT, reason=reason, performed_by=user,
        before={}, after={'batch': _code(batch), 'ledger': True},
    )
    return repeat


def live_enrollments_of_course(lead_id, course_id, *, exclude=None):
    """The lead's first (not repeat) enrollments of the course that are pending or live."""
    rows = Enrollment.objects.filter(
        lead_id=lead_id, course_id=course_id, repeat_of__isnull=True,
    ).exclude(status__in=ENDED_STATUSES)
    if exclude is not None:
        rows = rows.exclude(pk=exclude.pk)
    return rows


# ---------------------------------------------------------------- change course


def course_change_figures(enrollment, course, join_type, standard_discount=0, additional_discount=0):
    """What Change course would do with the money. Refuses a price that can't be.

    paid: what counts as paid on the old enrollment (payments less refunds,
    plus its own credit from an earlier change). listed / net: the new
    course's price for join_type, and less the discounts. credit: the part of
    paid that counts toward the new course (no more than the new fee, nor than
    the old fee). left_to_pay: net - credit. moved_out: the part of the old
    fee dropped, so the old course closes at what moved. extra_on_old: paid
    beyond the credit; it stays on the old course, to refund.
    """
    from apps.lead.emails import npr

    standard_discount = Decimal(standard_discount or 0)
    additional_discount = Decimal(additional_discount or 0)
    old = money_of(enrollment)
    paid = old['paid'] + old['credit']
    listed = course.price_for(join_type)
    if listed is None:
        if join_type == JoinType.JRP:
            raise ActionRefused(f'{course.name} has no JRP price. Set its JRP amount on the course first.')
        raise ActionRefused(f'{course.name} has no price. Set its full amount on the course first.')
    if standard_discount < 0 or additional_discount < 0:
        raise ActionRefused("A discount can't be below 0.")
    if standard_discount + additional_discount > listed:
        raise ActionRefused(f'The discounts add up to more than the listed fee ({npr(listed)}).')
    net = listed - standard_discount - additional_discount
    credit = max(min(paid, net, old['fee']), Decimal('0'))
    return {
        'old_fee': old['fee'],
        'paid': paid,
        'listed': listed,
        'standard_discount': standard_discount,
        'additional_discount': additional_discount,
        'net': net,
        'credit': credit,
        'left_to_pay': net - credit,
        'moved_out': max(old['fee'] - credit, Decimal('0')),
        'extra_on_old': max(paid - credit, Decimal('0')),
    }


@transaction.atomic
def change_course(
    enrollment, *, course, reason, user, batch=None, shift=None, join_type=None,
    standard_discount=0, additional_discount=0, due_dates=None,
):
    """Move a student to another course. What they paid stays on the old course
    and counts toward the new one.

    The old enrollment becomes transferred: it leaves its seat (its repeat
    seats are cancelled), and a moved_out money entry drops the part of its
    fee that wasn't paid, so it closes at what was paid. Its payments stay
    where they are and keep counting for its batch.

    The new enrollment (changed_from = the old one) has the new course's
    price for join_type (normal or JRP; an OTJ student stays OTJ with a fee
    of 0), less the discounts, and a credit money entry for what was paid,
    up to its fee. It is confirmed at once, without a new payment, and takes
    a seat in `batch` when one is given. Paid beyond the new fee stays on the
    old course as money we owe the student.
    """
    old = _lock(enrollment)
    if old.is_repeat:
        raise ActionRefused(
            'This is a repeat seat. Cancel it, or change the course on the first enrollment.'
        )
    if old.status not in Enrollment.SEAT_STATUSES:
        raise ActionRefused('Only a confirmed, active or completed enrollment can change course.')
    if course.pk == old.course_id:
        raise ActionRefused('They already take this course. To change the batch, use Move.')
    if old.join_type == JoinType.OTJ:
        join_type = JoinType.OTJ
    elif join_type == JoinType.OTJ:
        raise ActionRefused('Only an OTJ student joins as OTJ. Pick Normal or JRP.')
    join_type = join_type or old.join_type
    if batch is not None and batch.course_id != course.pk:
        raise ActionRefused(f'{batch.name} is a batch of another course. Pick a batch of {course.name}.')
    if live_enrollments_of_course(old.lead_id, course.pk, exclude=old).exists():
        raise ActionRefused(f'This student already has an enrollment in {course.name}.')
    figures = course_change_figures(old, course, join_type, standard_discount, additional_discount)
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason.')

    old_status, old_batch = old.status, old.current_batch or old.batch
    for repeat in old.repeats.filter(status__in=Enrollment.SEAT_STATUSES):
        cancel_enrollment(repeat, reason=f'Course changed to {course.name}: {reason}', user=user)
    if old.current_batch_id:
        _free_seat(old, kind=Placement.Kind.LEAVE, reason=f'Changed course to {course.name}: {reason}', user=user)
    old.status = Enrollment.Status.TRANSFERRED
    old.updated_by = user
    old.save(update_fields=['status', 'updated_by', 'updated_at'])

    new = Enrollment.objects.create(
        lead=old.lead, student=old.student, course=course, batch=batch,
        shift=shift if shift is not None and batch is not None and shift.course_batch_id == batch.pk else None,
        join_type=join_type, changed_from=old, enrollment_date=timezone.localdate(),
        status=Enrollment.Status.PENDING, listed_fee=figures['listed'],
        standard_discount=figures['standard_discount'], additional_discount=figures['additional_discount'],
        agreed_amount=figures['net'], branch=old.branch, created_by=user, updated_by=user,
        sold_by=old.sold_by, remarks=f'Changed from {old.course.name}: {reason}',
    )
    if figures['moved_out'] > 0:
        Adjustment.objects.create(
            enrollment=old, kind=Adjustment.Kind.MOVED_OUT, amount=figures['moved_out'],
            reason=f'Moved to {course.name}. The part not paid is dropped. {reason}',
            linked_enrollment=new, created_by=user,
        )
    if figures['credit'] > 0:
        Adjustment.objects.create(
            enrollment=new, kind=Adjustment.Kind.CREDIT, amount=figures['credit'],
            reason=f'Paid on {old.course.name}.', linked_enrollment=old, created_by=user,
        )
    money = {key: str(figures[key]) for key in ('paid', 'credit', 'moved_out', 'extra_on_old', 'left_to_pay')}
    EnrollmentHistory.record(
        enrollment=old, action=EnrollmentHistory.Action.CHANGE_COURSE, reason=reason, performed_by=user,
        before={'status': old_status, 'course': old.course.name, 'batch': _code(old_batch)},
        after={'status': old.status, 'course': course.name, 'enrollment': new.pk, **money},
    )
    new = confirm_enrollment(new, user=user, due_dates=due_dates, require_payment=False)
    EnrollmentHistory.record(
        enrollment=new, action=EnrollmentHistory.Action.CHANGE_COURSE, reason=reason, performed_by=user,
        before={'course': old.course.name, 'enrollment': old.pk},
        after={'course': course.name, 'batch': _code(new.current_batch), 'join_type': join_type, **money},
    )
    return new
