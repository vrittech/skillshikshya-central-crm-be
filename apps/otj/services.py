"""OTJ actions: members in, partner payments, and giving members a course (and a course batch).

Views only check the request and call these. Refusals raise ActionRefused
(400 with {"detail": "..."}), the same as the enrollment actions.
"""
from decimal import Decimal

from django.db import transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.lead.models import Enrollment, JoinType, Lead
from apps.lead.services import ActionRefused
from apps.otj.models import OtjBatch, OtjEvent, OtjMember, OtjPayment, OtjPaymentLine

ZERO = Decimal('0')
MONEY = DecimalField(max_digits=14, decimal_places=2)

# Statuses of an enrollment that no longer counts: the member has no course.
GONE = (Enrollment.Status.CANCELLED, Enrollment.Status.DROPPED_OUT, Enrollment.Status.TRANSFERRED)
# Members with a live OTJ enrollment: given a course, with or without a course batch.
HAS_COURSE = Q(enrollment__isnull=False) & ~Q(enrollment__status__in=GONE)


# ---------------------------------------------------------------- money


def _paid_subquery(member_ref):
    rows = (
        OtjPaymentLine.objects.filter(member=member_ref, payment__voided_at__isnull=True)
        .order_by().values('member').annotate(total=Sum('amount')).values('total')[:1]
    )
    return Coalesce(Subquery(rows, output_field=MONEY), Value(ZERO), output_field=MONEY)


def with_paid(members):
    """Members with `paid`: what the partner paid for each (voided payments left out)."""
    return members.annotate(paid=_paid_subquery(OuterRef('pk')))


def member_paid(member):
    return OtjPaymentLine.objects.filter(
        member=member, payment__voided_at__isnull=True,
    ).aggregate(total=Sum('amount'))['total'] or ZERO


def totals(members):
    """{'members', 'fee', 'paid', 'due'} of a queryset of members."""
    rows = list(with_paid(members).values('fee', 'paid'))
    fee = sum((r['fee'] for r in rows), ZERO)
    paid = sum((r['paid'] for r in rows), ZERO)
    return {'members': len(rows), 'fee': fee, 'paid': paid, 'due': fee - paid}


def totals_json(t):
    return {'members': t['members'], 'fee': str(t['fee']), 'paid': str(t['paid']), 'due': str(t['due'])}


def collected(start=None, end=None):
    """Partner money received in the period (voided payments left out): OTJ revenue."""
    payments = OtjPayment.objects.filter(voided_at__isnull=True)
    if start:
        payments = payments.filter(payment_date__gte=start)
    if end:
        payments = payments.filter(payment_date__lte=end)
    return payments.aggregate(total=Sum('amount'))['total'] or ZERO


# ---------------------------------------------------------------- members


def _open(batch):
    if batch.status == OtjBatch.Status.CLOSED:
        raise ActionRefused(f'{batch.name} is closed. Open it again to add students.')
    if batch.status == OtjBatch.Status.COMPLETED:
        raise ActionRefused(f'{batch.name} is completed. Open it again to add students.')
    if not batch.partner.is_active:
        raise ActionRefused(f'{batch.partner.name} is switched off. Switch it on to add students.')


def _find_or_make_lead(*, full_name, phone, email, course, user):
    """The lead with this phone, else a new OTJ lead. Returns (lead, made)."""
    from apps.lead.phones import phone_matches

    lead = phone_matches(phone).first() if phone else None
    if lead is not None:
        return lead, False
    lead = Lead(
        full_name=full_name, phone=phone or None, email=email or None, primary_course=course,
        join_type=JoinType.OTJ, created_by=user,
    )
    lead._changed_by = user
    lead.save()
    return lead, True


def _mark_otj(lead):
    """A lead that is not a student yet becomes an OTJ lead."""
    if lead.join_type != JoinType.OTJ and not lead.is_converted:
        lead.join_type = JoinType.OTJ
        lead.save(update_fields=['join_type', 'lead_score'])


@transaction.atomic
def add_member(batch, *, user, lead=None, full_name='', phone='', email='', course=None, fee=None, notes=''):
    """Put a lead in an OTJ batch: the lead given, the one with this phone, or a new one."""
    batch = OtjBatch.objects.select_for_update(of=('self',)).select_related('partner').get(pk=batch.pk)
    _open(batch)
    made = False
    if lead is None:
        full_name, phone = (full_name or '').strip(), (phone or '').strip()
        if not full_name or not phone:
            raise ActionRefused('Give a name and a phone number.')
        lead, made = _find_or_make_lead(full_name=full_name, phone=phone, email=(email or '').strip(),
                                        course=course, user=user)
    if OtjMember.objects.filter(otj_batch=batch, lead=lead).exists():
        raise ActionRefused(f'{lead.display_name} is already in {batch.name}.')
    _mark_otj(lead)
    member = OtjMember.objects.create(
        otj_batch=batch, lead=lead, fee=batch.fee_per_student if fee is None else fee,
        notes=notes or '', created_by=user,
    )
    OtjEvent.record(member, OtjEvent.Kind.ADDED, user=user, after={'Fee': str(member.fee)})
    member.lead_was_made = made
    return member


@transaction.atomic
def add_many(batch, rows, *, user, fee=None, course=None):
    """Add many people at once: rows of {full_name, phone, email}. All or nothing.

    A row whose phone matches a lead uses that lead. A row with no name or
    phone, a phone twice in the list, or someone already in the batch refuses
    the whole list, with the row numbers (from 1) in the message.
    """
    batch = OtjBatch.objects.select_for_update(of=('self',)).select_related('partner').get(pk=batch.pk)
    _open(batch)
    if not rows:
        raise ActionRefused('Add at least one student.')
    from apps.lead.phones import phone_key

    problems, seen = [], {}
    for number, row in enumerate(rows, start=1):
        name, phone = (row.get('full_name') or '').strip(), (row.get('phone') or '').strip()
        if not name or not phone:
            problems.append(f'row {number}: give a name and a phone number')
            continue
        key = phone_key(phone)
        if key in seen:
            problems.append(f'row {number}: the same phone as row {seen[key]}')
        seen[key] = number
    if problems:
        raise ActionRefused('Fix these and try again: ' + '; '.join(problems) + '.')
    members = []
    for number, row in enumerate(rows, start=1):
        lead, made = _find_or_make_lead(
            full_name=row['full_name'].strip(), phone=row['phone'].strip(),
            email=(row.get('email') or '').strip(), course=course, user=user,
        )
        if OtjMember.objects.filter(otj_batch=batch, lead=lead).exists():
            raise ActionRefused(f'Row {number}: {lead.display_name} is already in {batch.name}.')
        _mark_otj(lead)
        member = OtjMember.objects.create(
            otj_batch=batch, lead=lead, fee=batch.fee_per_student if fee is None else fee, created_by=user,
        )
        OtjEvent.record(member, OtjEvent.Kind.ADDED, user=user, detail='Added in bulk', after={'Fee': str(member.fee)})
        member.lead_was_made = made
        members.append(member)
    return members


def _live(enrollment):
    return enrollment is not None and enrollment.status not in GONE


@transaction.atomic
def change_fee(member, fee, *, user):
    member = OtjMember.objects.select_for_update(of=('self',)).get(pk=member.pk)
    paid = member_paid(member)
    if fee < paid:
        raise ActionRefused(f'The partner already paid {paid} for this student. The fee can’t be less.')
    before = member.fee
    member.fee = fee
    member.save(update_fields=['fee'])
    if before != fee:
        OtjEvent.record(member, OtjEvent.Kind.FEE, user=user, before={'Fee': str(before)}, after={'Fee': str(fee)})
    return member


@transaction.atomic
def remove_member(member, *, user):
    """Take someone out of an OTJ batch. Not once the partner paid for them or they have a course."""
    member = OtjMember.objects.select_for_update(of=('self',)).select_related('enrollment').get(pk=member.pk)
    if OtjPaymentLine.objects.filter(member=member).exists():
        raise ActionRefused('The partner has payments for this student, so they stay. Void the payments first.')
    if _live(member.enrollment):
        raise ActionRefused('This student has a course. Take them out of it first (Not assigned).')
    lead = member.lead
    OtjEvent.record(member, OtjEvent.Kind.REMOVED, user=user)
    member.delete()
    if not lead.is_converted and not OtjMember.objects.filter(lead=lead).exists():
        lead.join_type = JoinType.NORMAL
        lead.save(update_fields=['join_type', 'lead_score'])


# ---------------------------------------------------------------- course batches


def link_enrollment(enrollment):
    """After an OTJ enrollment is confirmed: the member it belongs to points at it.

    Made by Change course: the member of the old enrollment. Otherwise the
    lead's newest member that has no live enrollment.
    """
    members = OtjMember.objects.filter(lead_id=enrollment.lead_id).select_related('enrollment')
    member = None
    if enrollment.changed_from_id:
        member = members.filter(enrollment_id=enrollment.changed_from_id).first()
    if member is None:
        member = next((m for m in members.order_by('-created_at', '-id') if not _live(m.enrollment)), None)
    if member is not None and member.enrollment_id != enrollment.pk:
        member.enrollment = enrollment
        member.save(update_fields=['enrollment'])


def already_there(member, course, course_batch=None):
    """The member already has this course (and sits in this batch, when one is asked for)."""
    e = member.enrollment
    if not _live(e) or e.status == Enrollment.Status.PENDING or e.course_id != course.pk:
        return False
    return course_batch is None or e.current_batch_id == course_batch.pk


@transaction.atomic
def assign(member, course, course_batch=None, *, user, shift=None, reason=''):
    """Give an OTJ member a course, and a course batch when one is given (see _seat).

    Adds a row to the lead's history.
    """
    was = OtjMember.objects.select_related('enrollment__current_batch', 'enrollment__course').get(pk=member.pk)
    before = {}
    if _live(was.enrollment):
        before = {'Course': was.enrollment.course.name,
                  'Batch': was.enrollment.current_batch.name if was.enrollment.current_batch_id else ''}
    enrollment = _seat(member, course, course_batch, user=user, shift=shift, reason=reason)
    member = OtjMember.objects.select_related('otj_batch__partner', 'lead').get(pk=member.pk)
    OtjEvent.record(
        member, OtjEvent.Kind.ASSIGNED, user=user, detail=(reason or '').strip(),
        before=before, after={'Course': course.name, 'Batch': course_batch.name if course_batch else ''},
    )
    return enrollment


def _seat(member, course, course_batch=None, *, user, shift=None, reason=''):
    """Give an OTJ member a course, and seat them in course_batch when one is given.

    - In no course yet: an OTJ enrollment (fee 0) is made and confirmed, in
      the batch or with no seat yet. The lead becomes a student.
    - Already in this course: with a batch, the student moves to it (or
      joins it, or resumes into it when paused). Without one, refused.
    - In another course: Change course. The partner keeps paying; nothing
      moves between courses.
    """
    from apps.lead import services

    member = OtjMember.objects.select_for_update(of=('self',)).select_related('enrollment', 'lead').get(pk=member.pk)
    reason = (reason or '').strip()
    enrollment = member.enrollment if _live(member.enrollment) else None
    if enrollment is not None and enrollment.status == Enrollment.Status.PENDING:
        # Never confirmed: replaced by the one made below.
        services.cancel_enrollment(enrollment, reason='Placed from the OTJ page.', user=user)
        enrollment = None
    if enrollment is not None and enrollment.course_id == course.pk:
        if course_batch is None:
            raise ActionRefused(f'{member.lead.display_name} already takes {course.name}.')
        if enrollment.current_batch_id == course_batch.pk:
            raise ActionRefused(f'{member.lead.display_name} already sits in {course_batch.name}.')
        state = services.seat_state(enrollment)
        if state == 'seated':
            return services.move_batch(
                enrollment, course_batch, reason=reason or 'Moved from the OTJ page.', user=user, shift=shift,
            )
        if state == 'paused':
            return services.resume_enrollment(
                enrollment, course_batch, reason=reason or 'Back from the OTJ page.', user=user, shift=shift,
            )
        return services.join_batch(enrollment, course_batch, reason=reason, user=user, shift=shift)
    if enrollment is not None and enrollment.status in Enrollment.SEAT_STATUSES:
        return services.change_course(
            enrollment, course=course, batch=course_batch, shift=shift, join_type=JoinType.OTJ,
            reason=reason or 'Course changed from the OTJ page.', user=user,
        )
    lead = member.lead
    if not (lead.full_name or '').strip():
        raise ActionRefused("Add the student's full name first.")
    new = Enrollment.objects.create(
        lead=lead, course=course, batch=course_batch,
        shift=shift if course_batch is not None and shift is not None and shift.course_batch_id == course_batch.pk
        else None,
        join_type=JoinType.OTJ, enrollment_date=timezone.localdate(), status=Enrollment.Status.PENDING,
        listed_fee=0, agreed_amount=0, created_by=user, updated_by=user,
        sold_by=services.default_agent(lead, user),
        remarks=f'OTJ: {member.otj_batch.partner.name} · {member.otj_batch.name}',
    )
    member.enrollment = new
    member.save(update_fields=['enrollment'])
    return services.confirm_enrollment(new, user=user)


@transaction.atomic
def unassign(member, *, user, reason):
    """Take an OTJ member out of their course (and batch): their OTJ enrollment is cancelled (no money is on it)."""
    from apps.lead import services

    member = OtjMember.objects.select_for_update(of=('self',)).select_related('enrollment').get(pk=member.pk)
    if not _live(member.enrollment):
        raise ActionRefused('This student has no course.')
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason.')
    left = member.enrollment
    services.cancel_enrollment(left, reason=reason, user=user)
    member.enrollment = None
    member.save(update_fields=['enrollment'])
    OtjEvent.record(
        member, OtjEvent.Kind.UNASSIGNED, user=user, detail=reason,
        before={'Course': left.course.name, 'Batch': left.batch.name if left.batch_id else ''},
    )
    return member


# ---------------------------------------------------------------- bulk (ticked rows of one OTJ batch)


def _ticked(batch, ids):
    """The members of this OTJ batch with these ids, in the order given."""
    found = {
        m.pk: m for m in OtjMember.objects.filter(otj_batch=batch, pk__in=ids)
        .select_related('lead', 'enrollment')
    }
    if len(found) != len(ids):
        raise ActionRefused(f'Some of the ticked students are not in {batch.name}. Reload and try again.')
    return [found[i] for i in ids]


def _each(members, act):
    """Run act on every member; a refusal names the student and undoes the lot (callers are atomic)."""
    for member in members:
        try:
            act(member)
        except ActionRefused as e:
            raise ActionRefused(f'{member.lead.display_name}: {e}') from e


@transaction.atomic
def assign_many(batch, ids, course, course_batch=None, *, user, shift=None, reason=''):
    """Give ticked members a course (and batch). All or nothing.

    Members already there are skipped. Returns (assigned, skipped) lists.
    """
    members = _ticked(batch, ids)
    skipped = [m for m in members if already_there(m, course, course_batch)]
    todo = [m for m in members if m not in skipped]
    _each(todo, lambda m: assign(m, course, course_batch, user=user, shift=shift, reason=reason))
    return todo, skipped


@transaction.atomic
def unassign_many(batch, ids, *, user, reason):
    """Take ticked members out of their course. All or nothing; members with no course are skipped."""
    if not (reason or '').strip():
        raise ActionRefused('Give a reason.')
    members = _ticked(batch, ids)
    skipped = [m for m in members if not _live(m.enrollment)]
    todo = [m for m in members if m not in skipped]
    _each(todo, lambda m: unassign(m, user=user, reason=reason))
    return todo, skipped


@transaction.atomic
def remove_many(batch, ids, *, user):
    """Take ticked members out of the OTJ batch. All or nothing."""
    members = _ticked(batch, ids)
    _each(members, lambda m: remove_member(m, user=user))
    return members


# ---------------------------------------------------------------- partner payments


@transaction.atomic
def record_payment(partner, lines, *, user, payment_date=None, account=None, reference='', note=''):
    """One partner payment for one or many members. lines: [{'member', 'amount'}].

    Each member must be of this partner, each amount above 0 and no more than
    what is left on that member (fee - paid). The payment's OTJ batch is set
    when every line is of one batch.
    """
    from apps.lead.emails import npr

    if not lines:
        raise ActionRefused('Add at least one student to pay for.')
    member_ids = [line['member'].pk for line in lines]
    if len(set(member_ids)) != len(member_ids):
        raise ActionRefused('A student is in the list twice.')
    members = {
        m.pk: m for m in with_paid(
            OtjMember.objects.select_for_update(of=('self',)).filter(pk__in=member_ids)
        ).select_related('otj_batch', 'lead')
    }
    problems = []
    for line in lines:
        member = members[line['member'].pk]
        amount = Decimal(line['amount'])
        name = member.lead.display_name
        if member.otj_batch.partner_id != partner.pk:
            problems.append(f'{name} is not a student of {partner.name}')
        elif amount <= 0:
            problems.append(f'{name}: the amount must be more than 0')
        elif amount > member.fee - member.paid:
            problems.append(f'{name}: only {npr(max(member.fee - member.paid, ZERO))} is left to pay')
    if problems:
        raise ActionRefused('; '.join(problems) + '.')
    batch_ids = {members[i].otj_batch_id for i in member_ids}
    payment = OtjPayment.objects.create(
        partner=partner, otj_batch_id=batch_ids.pop() if len(batch_ids) == 1 else None,
        amount=sum((Decimal(line['amount']) for line in lines), ZERO),
        payment_date=payment_date or timezone.localdate(), account=account,
        reference=(reference or '').strip(), note=(note or '').strip(), received_by=user,
    )
    for line in lines:
        OtjPaymentLine.objects.create(payment=payment, member=line['member'], amount=line['amount'])
    return payment


@transaction.atomic
def void_payment(payment, *, reason, user):
    payment = OtjPayment.objects.select_for_update(of=('self',)).get(pk=payment.pk)
    if payment.voided_at is not None:
        raise ActionRefused('This payment is already voided.')
    reason = (reason or '').strip()
    if not reason:
        raise ActionRefused('Give a reason.')
    payment.voided_at = timezone.now()
    payment.voided_by = user
    payment.void_reason = reason
    payment.save(update_fields=['voided_at', 'voided_by', 'void_reason'])
    return payment
