"""OTJ (on the job): partner colleges and companies that send students in bulk.

A partner has OTJ batches (an intake, like "BIT 2026 · 6th sem"). Each batch
has members: leads, marked join_type otj, with the fee the partner pays for
each. The partner pays for many members at once (OtjPayment, split per member
in OtjPaymentLine), never the student.

A member can be given a course, with or without a course batch
(services.assign). That makes an OTJ enrollment with a fee of 0, so batch
money leaves OTJ out; OTJ money counts in revenue from OtjPayment
(apps.leadreport revenue, "otj_collected").

Once an OTJ batch is completed, its members show on the leads' Ledger.
"""
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from apps.workspace.scoping import WorkspaceManager, workspace_field


class ByPartner(WorkspaceManager):
    workspace_path = 'partner__workspace'


class ByOtjBatch(WorkspaceManager):
    workspace_path = 'otj_batch__partner__workspace'


class ByOtjPayment(WorkspaceManager):
    workspace_path = 'payment__partner__workspace'


class Partner(models.Model):
    """A college or company that sends OTJ students and pays for them."""

    workspace = workspace_field()
    objects = WorkspaceManager()

    class Kind(models.TextChoices):
        COLLEGE = 'college', 'College'
        COMPANY = 'company', 'Company'
        OTHER = 'other', 'Other'

    name = models.CharField(max_length=255)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.COLLEGE)
    address = models.TextField(blank=True, default='')
    phone = models.CharField(max_length=50, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    contact_person = models.CharField(max_length=255, blank=True, default='')
    contact_phone = models.CharField(max_length=50, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    # Switched off: kept with its batches and money, not offered for new batches.
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'otj_partners'
        ordering = ['name', 'id']

    def __str__(self):
        return self.name


class OtjBatch(models.Model):
    """One intake of a partner. Not a course batch: its members are put in course batches."""

    objects = ByPartner()

    class Status(models.TextChoices):
        UPCOMING = 'upcoming', 'Upcoming'
        RUNNING = 'running', 'Running'
        # Takes no new members. Payments can still be recorded.
        CLOSED = 'closed', 'Closed'
        # The program is over: takes no new members, and its members show on
        # the leads' Ledger (apps.lead.ledger). Payments can still be recorded.
        COMPLETED = 'completed', 'Completed'

    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='batches')
    name = models.CharField(max_length=255)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    # What the partner pays for each member, unless a member has their own fee.
    fee_per_student = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    notes = models.TextField(blank=True, default='')
    # When it was marked completed; cleared when it is opened again.
    completed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'otj_batches'
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(check=models.Q(fee_per_student__gte=0), name='otj_batch_fee_not_negative'),
        ]

    def __str__(self):
        return f'{self.partner.name} · {self.name}'

    def save(self, *args, **kwargs):
        from django.utils import timezone

        if self.status == self.Status.COMPLETED:
            self.completed_at = self.completed_at or timezone.now()
        else:
            self.completed_at = None
        update_fields = kwargs.get('update_fields')
        if update_fields is not None and 'status' in update_fields:
            kwargs['update_fields'] = {*update_fields, 'completed_at'}
        super().save(*args, **kwargs)


class OtjMember(models.Model):
    """A lead in an OTJ batch, with the fee the partner pays for them."""

    objects = ByOtjBatch()

    otj_batch = models.ForeignKey(OtjBatch, on_delete=models.PROTECT, related_name='members')
    lead = models.ForeignKey('lead.Lead', on_delete=models.PROTECT, related_name='otj_memberships')
    fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # The OTJ enrollment that seats them in a course batch (services.assign),
    # or the one made when the lead was converted as OTJ. Empty: not placed.
    enrollment = models.ForeignKey(
        'lead.Enrollment', on_delete=models.SET_NULL, null=True, blank=True, related_name='otj_members',
    )
    notes = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'otj_members'
        ordering = ['lead__full_name', 'id']
        constraints = [
            models.UniqueConstraint(fields=['otj_batch', 'lead'], name='otj_member_once_per_batch'),
            models.CheckConstraint(check=models.Q(fee__gte=0), name='otj_member_fee_not_negative'),
        ]

    def __str__(self):
        return f'{self.lead_id} in {self.otj_batch_id}'


class OtjPayment(models.Model):
    """Money a partner paid, for one or many members (its lines).

    Rows are only ever added. A wrong payment is voided with a reason and a
    new one recorded; it is never edited or deleted.
    """

    objects = ByPartner()

    VOID_FIELDS = {'voided_at', 'voided_by', 'void_reason'}

    partner = models.ForeignKey(Partner, on_delete=models.PROTECT, related_name='payments')
    # The OTJ batch it was for, when all its lines are of one batch.
    otj_batch = models.ForeignKey(
        OtjBatch, on_delete=models.PROTECT, null=True, blank=True, related_name='payments',
    )
    # The sum of the lines.
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_date = models.DateField()
    account = models.ForeignKey(
        'lead.PaymentAccount', on_delete=models.PROTECT, null=True, blank=True, related_name='otj_payments',
    )
    reference = models.CharField(max_length=255, blank=True, default='')
    note = models.TextField(blank=True, default='')
    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='otj_payments_received',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    void_reason = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'otj_payments'
        ordering = ['-payment_date', '-id']
        constraints = [
            models.CheckConstraint(check=models.Q(amount__gt=0), name='otj_payment_amount_positive'),
            models.CheckConstraint(
                check=models.Q(voided_at__isnull=True) | ~models.Q(void_reason=''),
                name='otj_payment_void_reason_required',
            ),
        ]

    def __str__(self):
        return f'{self.amount} from {self.partner_id} on {self.payment_date}'

    @property
    def is_voided(self):
        return self.voided_at is not None

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if self.pk is not None and not (update_fields and set(update_fields) <= self.VOID_FIELDS):
            raise ValidationError('Partner payments cannot be changed. Void it with a reason and record a new one.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Partner payments cannot be deleted. Void it with a reason.')


class OtjPaymentLine(models.Model):
    """The part of a partner payment that pays for one member."""

    objects = ByOtjPayment()

    payment = models.ForeignKey(OtjPayment, on_delete=models.PROTECT, related_name='lines')
    member = models.ForeignKey(OtjMember, on_delete=models.PROTECT, related_name='payment_lines')
    amount = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        db_table = 'otj_payment_lines'
        ordering = ['id']
        constraints = [
            models.CheckConstraint(check=models.Q(amount__gt=0), name='otj_payment_line_amount_positive'),
        ]

    def __str__(self):
        return f'{self.amount} for member {self.member_id}'


class ByLeadOfEvent(WorkspaceManager):
    workspace_path = 'lead__workspace'


class OtjEvent(models.Model):
    """One row per OTJ change of a lead, for the lead's history (apps.lead.timeline).

    The partner and OTJ batch names are kept as they were, so the row still
    reads right after a member is removed or a batch renamed. Rows are only
    ever added. Partner payments show from OtjPaymentLine, not from here.
    """

    objects = ByLeadOfEvent()

    class Kind(models.TextChoices):
        ADDED = 'added', 'Added to OTJ batch'
        REMOVED = 'removed', 'Removed from OTJ batch'
        FEE = 'fee', 'OTJ fee changed'
        ASSIGNED = 'assigned', 'Given a course'
        UNASSIGNED = 'unassigned', 'Taken out of the course'

    lead = models.ForeignKey('lead.Lead', on_delete=models.CASCADE, related_name='otj_events')
    kind = models.CharField(max_length=12, choices=Kind.choices)
    partner_name = models.CharField(max_length=255)
    otj_batch_name = models.CharField(max_length=255)
    # Extra words: the course batch, the reason, "Added in bulk".
    detail = models.TextField(blank=True, default='')
    before = models.JSONField(default=dict, blank=True)
    after = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'otj_events'
        ordering = ['-created_at', '-id']

    def __str__(self):
        return f'{self.get_kind_display()} · lead {self.lead_id}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('OTJ history rows cannot be changed.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('OTJ history rows cannot be deleted.')

    @classmethod
    def record(cls, member, kind, *, user, detail='', before=None, after=None, lead=None):
        batch = member.otj_batch
        return cls.objects.create(
            lead=lead or member.lead, kind=kind, partner_name=batch.partner.name, otj_batch_name=batch.name,
            detail=detail, before=before or {}, after=after or {}, created_by=user,
        )
