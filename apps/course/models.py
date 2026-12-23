from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.utils import timezone
from apps.workspace.scoping import ByCourse, ByCourseBatch, WorkspaceManager, workspace_field


def _generate_course_prefix(course_name):
    words = (course_name or '').upper().replace('/', ' ').split()
    prefix = ''.join(w[0] for w in words if w)[:3]
    return prefix or 'CRS'


class Course(models.Model):
    workspace = workspace_field()
    objects = WorkspaceManager()

    class CourseType(models.TextChoices):
        COURSE = 'course', 'Course'
        MASTER_CLASS = 'master_class', 'Master Class'
        JOB_READY_PROGRAM = 'job_ready_program', 'Job Ready Program'

    course_type = models.CharField(
        max_length=20, choices=CourseType.choices,
        null=True, blank=True, verbose_name='Course Type',
    )
    name = models.CharField(max_length=255)
    full_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        verbose_name='Full Amount',
    )
    # The price for a JRP (Job Ready Program) student, often a few times the
    # full amount. Empty: the course takes no JRP students. See price_for.
    jrp_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True, default=None,
        verbose_name='JRP Amount',
    )
    one_time_payment_discount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        verbose_name='One Time Payment Discount',
    )
    syllabus = models.URLField(max_length=500, null=True, blank=True)
    # Coding courses' Teams email adds the VS Code install guide.
    is_coding = models.BooleanField(default=False)
    remarks = models.TextField(null=True, blank=True)
    # The sentence after "This certificate recognizes the successful completion
    # of the <course>." on its completion certificates. **text** is bold.
    certificate_text = models.TextField(blank=True, default='', verbose_name='Certificate text')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='courses',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='courses_created',
    )
    categories = models.ManyToManyField(
        'CourseCategory', related_name='courses', blank=True,
    )

    class Meta:
        db_table = 'courses'
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    def price_for(self, join_type):
        """The listed fee for someone joining as normal, jrp or otj.

        None when the course has no price for it (no full amount, or no JRP
        price). OTJ is 0: the partner pays in bulk (apps.otj).
        """
        if join_type == 'otj':
            return Decimal('0')
        if join_type == 'jrp':
            return self.jrp_amount
        return self.full_amount


class CourseCategory(models.Model):
    workspace = workspace_field()
    objects = WorkspaceManager()

    name = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='course_categories',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='course_categories_created',
    )

    class Meta:
        db_table = 'course_categories'
        ordering = ['name']

    def __str__(self):
        return self.name


class Batch(models.Model):
    """A shift (Morning, Day, Evening) that course batches run in.

    start_time and end_time are a time of day, on the same day. Older shifts
    may have only the time written in description.
    """

    workspace = workspace_field()
    objects = WorkspaceManager()

    name = models.CharField(max_length=100)
    description = models.TextField(null=True, blank=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='batches',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='batches_created',
    )

    class Meta:
        db_table = 'batches'
        ordering = ['name']
        verbose_name = 'shift'
        verbose_name_plural = 'shifts'

    def __str__(self):
        return self.name

    @property
    def duration_minutes(self):
        if self.start_time is None or self.end_time is None:
            return None
        return (self.end_time.hour * 60 + self.end_time.minute) - (
            self.start_time.hour * 60 + self.start_time.minute
        )


class CourseBatch(models.Model):
    objects = ByCourse()

    class Mode(models.TextChoices):
        PHYSICAL = 'physical', 'Physical'
        ONLINE = 'online', 'Online'

    class Status(models.TextChoices):
        # Upcoming and running batches take students. A closed batch takes no
        # one new; its figures freeze at close (step 5).
        UPCOMING = 'upcoming', 'Upcoming'
        RUNNING = 'running', 'Running'
        CLOSED = 'closed', 'Closed'

    name = models.CharField(max_length=255)
    coursebatch_id = models.CharField(max_length=50, unique=True, editable=False)
    # The number the team gives the batch (unique within its course). Shown in
    # place of the generated coursebatch_id when set; see `code`.
    batch_number = models.CharField(max_length=50, blank=True, default='')
    course = models.ForeignKey(
        Course, on_delete=models.CASCADE, related_name='course_batches',
    )
    batch = models.ForeignKey(
        Batch, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='course_batches',
    )
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    # Required for every new batch. Older batches made before seats were
    # required may still have none: they take no student until seats are set.
    capacity = models.PositiveIntegerField(
        null=True, validators=[MinValueValidator(1)], help_text='Number of seats.',
    )
    # The mode from Settings › Learning modes. `mode` follows it (online or
    # physical) for the code that only tells those two apart.
    learning_mode = models.ForeignKey(
        'lead.LearningMode', on_delete=models.SET_NULL, null=True, blank=True, related_name='course_batches',
    )
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.PHYSICAL)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.UPCOMING)
    trainer = models.CharField(max_length=255, null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='course_batches',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='course_batches_created',
    )

    class Meta:
        db_table = 'course_batches'
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        if not self.coursebatch_id:
            prefix = _generate_course_prefix(self.course.name if self.course else '')
            year = timezone.now().year
            last = CourseBatch._base_manager.filter(
                coursebatch_id__startswith=f'{prefix}-{year}-'
            ).order_by('coursebatch_id').last()
            if last:
                seq = int(last.coursebatch_id.rsplit('-', 1)[-1]) + 1
            else:
                seq = 1
            self.coursebatch_id = f'{prefix}-{year}-{seq:03d}'
        self.batch_number = (self.batch_number or '').strip()
        if self.learning_mode_id:
            online = self.learning_mode.name.strip().lower() == 'online'
            self.mode = self.Mode.ONLINE if online else self.Mode.PHYSICAL
        super().save(*args, **kwargs)

    def __str__(self):
        return self.code or self.name

    @property
    def code(self):
        """What the batch is called by: its batch number, else the generated ID."""
        return self.batch_number or self.coursebatch_id

    @property
    def mode_name(self):
        """Its learning mode's name, else the old Physical/Online."""
        return self.learning_mode.name if self.learning_mode_id else self.get_mode_display()

    def count_seats_taken(self, exclude=None):
        """Students sitting in this batch now. Paused, left and cancelled ones don't count."""
        from apps.lead.models import Enrollment

        seated = self.seated_enrollments.filter(status__in=Enrollment.SEAT_STATUSES)
        if exclude is not None:
            seated = seated.exclude(pk=exclude.pk)
        return seated.count()

    def seat_refusal(self, exclude=None):
        """Why a student can't sit in this batch now, or None when they can.

        The seat count is the limit: a closed batch, a batch with no seats set
        and a full batch take no one.
        """
        if self.status == self.Status.CLOSED:
            return f'{self.name} is closed. Pick an upcoming or running batch.'
        if self.capacity is None:
            return f'{self.name} has no seats set. Edit the batch and set its seats first.'
        taken = self.count_seats_taken(exclude=exclude)
        if taken >= self.capacity:
            return (
                f'{self.name} is full ({taken} of {self.capacity} seats). '
                'Pick another batch or add seats to it.'
            )
        return None


class BatchCost(models.Model):
    """A cost of running a batch: trainer, venue, licences or other.

    Rows are only ever added. A wrong cost is voided with a reason
    (services.void_cost) and a new one added; it is never edited or deleted.
    """

    objects = ByCourseBatch()

    class Kind(models.TextChoices):
        TRAINER = 'trainer', 'Trainer'
        VENUE = 'venue', 'Venue'
        LICENCES = 'licences', 'Licences'
        OTHER = 'other', 'Other'

    # The only fields a void may set, once.
    VOID_FIELDS = {'voided_at', 'voided_by', 'void_reason'}

    course_batch = models.ForeignKey(
        CourseBatch, on_delete=models.PROTECT, related_name='costs',
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    spent_on = models.DateField()
    note = models.TextField(blank=True, default='')
    branch = models.ForeignKey(
        'branch.Branch', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='batch_costs',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='batch_costs_added',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name='batch_costs_voided',
    )
    void_reason = models.TextField(null=True, blank=True)

    class Meta:
        db_table = 'course_batch_costs'
        ordering = ['-spent_on', '-id']
        constraints = [
            models.CheckConstraint(
                check=models.Q(amount__gt=0), name='batch_cost_amount_positive',
            ),
            models.CheckConstraint(
                check=models.Q(voided_at__isnull=True) | (
                    models.Q(void_reason__isnull=False) & ~models.Q(void_reason='')
                ),
                name='batch_cost_void_reason_required',
            ),
        ]

    def __str__(self):
        return f'{self.get_kind_display()} {self.amount} on {self.course_batch_id}'

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if self.pk is not None and not (update_fields and set(update_fields) <= self.VOID_FIELDS):
            raise ValidationError('Costs cannot be changed. Void it with a reason and add a new one.')
        self.note = (self.note or '').strip()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Costs cannot be deleted. Void it with a reason.')


class BatchShift(models.Model):
    """A shift (time slot) a batch runs in. A batch has one or more; each
    student of the batch sits in one of them (Enrollment.shift).

    CourseBatch.batch is the batch's first shift, kept for the places that
    show one class time. Completing a shift completes its students and gives
    them a certificate (apps.course.completion).
    """

    objects = ByCourseBatch()

    course_batch = models.ForeignKey(CourseBatch, on_delete=models.CASCADE, related_name='shifts')
    shift = models.ForeignKey(Batch, on_delete=models.PROTECT, related_name='batch_shifts')
    completed_at = models.DateTimeField(null=True, blank=True)
    completed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    # Who completing the shift marked completed, with their status before:
    # [{"enrollment": 1, "before": "active"}]. Reopening puts them back.
    completed = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'course_batch_shifts'
        ordering = ['shift__start_time', 'id']
        unique_together = [('course_batch', 'shift')]

    def __str__(self):
        return f'{self.course_batch.name} · {self.shift.name}'

    @property
    def is_completed(self):
        return self.completed_at is not None


def shift_of(enrollment, batch):
    """The shift (time slot) the student has class in, in `batch`: their own
    shift there, else the batch's first shift."""
    row = getattr(enrollment, 'shift', None)
    if row is not None and row.course_batch_id == batch.pk:
        return row.shift
    return batch.batch


class BatchClosing(models.Model):
    """One row each time a batch is closed or reopened, with the reason.

    A close row keeps the batch's figures as they were that day (see
    apps.course.money). The newest close row of a closed batch holds its
    figures at close. Rows are only ever added.
    """

    objects = ByCourseBatch()

    class Kind(models.TextChoices):
        CLOSE = 'close', 'Closed'
        REOPEN = 'reopen', 'Reopened'

    course_batch = models.ForeignKey(
        CourseBatch, on_delete=models.PROTECT, related_name='closings',
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    reason = models.TextField()
    # The figures at close. Empty on reopen rows.
    students = models.PositiveIntegerField(null=True, blank=True)
    fees = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    collected = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    owed = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    costs = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    profit = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    # What the close checklist still had open at close (apps.course.closing.check_record).
    checklist = models.JSONField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='batch_closings',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'course_batch_closings'
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                check=~models.Q(reason=''), name='batch_closing_reason_required',
            ),
            models.CheckConstraint(
                check=models.Q(kind='reopen') | models.Q(
                    students__isnull=False, fees__isnull=False, collected__isnull=False,
                    owed__isnull=False, costs__isnull=False, profit__isnull=False,
                ),
                name='batch_close_keeps_figures',
            ),
        ]

    def __str__(self):
        return f'{self.get_kind_display()} {self.course_batch_id}'

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValidationError('Close and reopen rows cannot be changed.')
        self.reason = (self.reason or '').strip()
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Close and reopen rows cannot be deleted.')


class Certificate(models.Model):
    """A completion certificate, given when the student's shift or batch is completed.

    The names and dates are kept as they were on the day it was given, so the
    PDF and the public verify page read the same later. Reopening the shift or
    batch cancels it; it is never deleted. See apps.course.certificates.
    """

    objects = ByCourseBatch()

    number = models.CharField(max_length=20, unique=True)
    enrollment = models.ForeignKey(
        'lead.Enrollment', on_delete=models.PROTECT, related_name='certificates',
    )
    course_batch = models.ForeignKey(CourseBatch, on_delete=models.PROTECT, related_name='certificates')
    batch_shift = models.ForeignKey(
        BatchShift, on_delete=models.SET_NULL, null=True, blank=True, related_name='certificates',
    )
    student_name = models.CharField(max_length=255)
    course_name = models.CharField(max_length=255)
    batch_name = models.CharField(max_length=255)
    start_date = models.DateField(null=True, blank=True)
    completed_on = models.DateField()
    issued_at = models.DateTimeField(auto_now_add=True)
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    cancel_reason = models.TextField(blank=True)
    # Saved only, or emailed too: when it was last emailed and how many times.
    email_sent_at = models.DateTimeField(null=True, blank=True)
    email_attempts = models.PositiveIntegerField(default=0)
    # Issued early (completed_on after the day it was given): why, and when the
    # student was found to have left the batch before that date (warned once).
    early_reason = models.CharField(max_length=255, blank=True, default='')
    left_early_noticed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'course_certificates'
        ordering = ['-issued_at', '-id']
        permissions = [('issue_early', 'Can issue certificates early')]
        constraints = [
            models.UniqueConstraint(
                fields=['enrollment', 'course_batch'], condition=models.Q(cancelled_at__isnull=True),
                name='one_live_certificate_per_enrollment_batch',
            ),
        ]

    def __str__(self):
        return f'{self.number} · {self.student_name}'

    @property
    def is_cancelled(self):
        return self.cancelled_at is not None

    @property
    def issued_early(self):
        """Dated after the day it was given."""
        given = timezone.localtime(self.issued_at).date() if self.issued_at else None
        return bool(given and self.completed_on and self.completed_on > given)
