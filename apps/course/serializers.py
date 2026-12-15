from decimal import Decimal

from django.utils import timezone
from rest_framework import serializers

from apps.course.models import Certificate, Batch, BatchClosing, BatchCost, BatchShift, Course, CourseBatch, CourseCategory


class CourseSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    category_names = serializers.SerializerMethodField()

    class Meta:
        model = Course
        exclude = ['branch']
        read_only_fields = ['created_at', 'updated_at', 'created_by']

    def get_category_names(self, obj):
        return [c.name for c in obj.categories.all()]


class CourseCategorySerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)

    class Meta:
        model = CourseCategory
        exclude = ['branch']
        read_only_fields = ['created_at', 'updated_at', 'created_by']


class BatchSerializer(serializers.ModelSerializer):
    """A shift. Start and end are times of day; the end is after the start."""

    MIN_MINUTES = 15

    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    start_time = serializers.TimeField(format='%H:%M')
    end_time = serializers.TimeField(format='%H:%M')
    duration_minutes = serializers.IntegerField(read_only=True)

    class Meta:
        model = Batch
        exclude = ['branch']
        read_only_fields = ['created_at', 'updated_at', 'created_by']

    def validate(self, attrs):
        instance = self.instance
        start = attrs.get('start_time', getattr(instance, 'start_time', None))
        end = attrs.get('end_time', getattr(instance, 'end_time', None))
        if start is not None and end is not None:
            if end <= start:
                raise serializers.ValidationError({'end_time': 'The end time must be after the start time.'})
            minutes = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
            if minutes < self.MIN_MINUTES:
                raise serializers.ValidationError(
                    {'end_time': f'A shift must be at least {self.MIN_MINUTES} minutes.'}
                )

        name = (attrs.get('name') or getattr(instance, 'name', '') or '').strip()
        if 'name' in attrs:
            attrs['name'] = name
            if not name:
                raise serializers.ValidationError({'name': 'Enter a name.'})
        # Checked when the name is new or changes: older shifts may share a name.
        renamed = instance is None or name.lower() != (instance.name or '').lower()
        same = Batch.objects.filter(name__iexact=name)
        if instance is not None:
            same = same.exclude(pk=instance.pk)
        if name and renamed and same.exists():
            raise serializers.ValidationError({'name': f'A shift named {name} already exists.'})
        return attrs


class BatchShiftSerializer(serializers.ModelSerializer):
    """One shift of a batch, with how many students sit in it."""
    name = serializers.CharField(source='shift.name', read_only=True)
    start_time = serializers.TimeField(source='shift.start_time', read_only=True, default=None, format='%H:%M')
    end_time = serializers.TimeField(source='shift.end_time', read_only=True, default=None, format='%H:%M')
    completed_by_name = serializers.CharField(source='completed_by.name', read_only=True, default=None)
    students = serializers.SerializerMethodField()
    studying = serializers.SerializerMethodField()

    class Meta:
        model = BatchShift
        fields = [
            'id', 'shift', 'name', 'start_time', 'end_time', 'completed_at', 'completed_by_name',
            'students', 'studying',
        ]
        read_only_fields = fields

    def get_students(self, obj):
        from apps.lead.models import Enrollment

        return obj.enrollments.filter(current_batch=obj.course_batch_id, status__in=Enrollment.SEAT_STATUSES).count()

    def get_studying(self, obj):
        """Students that completing the shift marks completed."""
        from apps.course.closing import STUDYING

        return obj.enrollments.filter(current_batch=obj.course_batch_id, status__in=STUDYING).count()


class CertificateSerializer(serializers.ModelSerializer):
    shift_name = serializers.CharField(source='batch_shift.shift.name', read_only=True, default=None)
    issued_by_name = serializers.CharField(source='issued_by.name', read_only=True, default=None)
    cancelled_by_name = serializers.CharField(source='cancelled_by.name', read_only=True, default=None)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    student_id = serializers.CharField(source='enrollment.student.student_id', read_only=True, default=None)
    verify_link = serializers.SerializerMethodField()
    # Dated after the day it was given (early_reason says why).
    issued_early = serializers.BooleanField(read_only=True)

    class Meta:
        model = Certificate
        fields = [
            'id', 'number', 'enrollment', 'lead', 'student_id', 'course_batch', 'batch_shift', 'shift_name',
            'student_name', 'course_name', 'batch_name', 'start_date', 'completed_on',
            'issued_at', 'issued_by_name', 'cancelled_at', 'cancelled_by_name', 'cancel_reason', 'verify_link',
            'email_sent_at', 'email_attempts', 'issued_early', 'early_reason', 'left_early_noticed_at',
        ]
        read_only_fields = fields

    def get_verify_link(self, obj):
        from apps.course.certificates import verify_link

        return verify_link(obj.number)


class CourseBatchSerializer(serializers.ModelSerializer):
    course_name = serializers.CharField(source='course.name', read_only=True)
    batch_name = serializers.CharField(source='batch.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    mode_display = serializers.CharField(source='mode_name', read_only=True)
    # The batch number when there is one, else the generated ID.
    code = serializers.CharField(read_only=True)
    batch_start_time = serializers.TimeField(
        source='batch.start_time', read_only=True, default=None, format='%H:%M',
    )
    batch_end_time = serializers.TimeField(
        source='batch.end_time', read_only=True, default=None, format='%H:%M',
    )
    capacity = serializers.IntegerField(
        min_value=1,
        error_messages={
            'required': 'Enter the number of seats.',
            'null': 'Enter the number of seats.',
            'invalid': 'Enter the number of seats.',
            'min_value': 'A batch needs at least 1 seat.',
        },
    )
    seats_taken = serializers.SerializerMethodField()
    seats_left = serializers.SerializerMethodField()
    waiting_count = serializers.SerializerMethodField()
    shifts = BatchShiftSerializer(many=True, read_only=True)
    # The batch's shifts (time slots), in order. Left out: the single `batch` shift.
    shift_ids = serializers.PrimaryKeyRelatedField(
        queryset=Batch.objects.all(), many=True, write_only=True, required=False,
    )

    class Meta:
        model = CourseBatch
        exclude = ['branch']
        read_only_fields = ['coursebatch_id', 'created_at', 'updated_at', 'created_by']

    # The list view annotates these counts in one query; a single batch
    # (create, update) counts them here.
    def get_seats_taken(self, obj):
        taken = getattr(obj, 'seats_taken', None)
        return obj.count_seats_taken() if taken is None else taken

    def get_seats_left(self, obj):
        if obj.capacity is None:
            return None
        return max(obj.capacity - self.get_seats_taken(obj), 0)

    def get_waiting_count(self, obj):
        """Pending enrollments that chose this batch: they take a seat on confirm."""
        waiting = getattr(obj, 'waiting_count', None)
        if waiting is None:
            waiting = obj.enrollments.filter(status='pending').count()
        return waiting

    def validate_capacity(self, value):
        if self.instance is not None:
            taken = self.instance.count_seats_taken()
            if value < taken:
                raise serializers.ValidationError(
                    f'{taken} students sit in this batch now, so it needs at least {taken} seats.'
                )
        return value

    def validate_status(self, value):
        closed = CourseBatch.Status.CLOSED
        was_closed = self.instance is not None and self.instance.status == closed
        if value == closed and not was_closed:
            raise serializers.ValidationError('Use Close batch, with a reason.')
        if was_closed and value != closed:
            raise serializers.ValidationError('Use Reopen batch, with a reason.')
        return value

    def validate_shift_ids(self, value):
        seen = []
        for shift in value:
            if shift not in seen:
                seen.append(shift)
        if not seen:
            raise serializers.ValidationError('Pick at least one shift.')
        return seen

    def validate_learning_mode(self, value):
        unchanged = self.instance is not None and self.instance.learning_mode_id == (value.pk if value else None)
        if value is not None and not value.is_active and not unchanged:
            raise serializers.ValidationError('This learning mode is switched off. Pick another.')
        return value

    def validate(self, attrs):
        attrs = super().validate(attrs)
        number = (attrs.get('batch_number') or '').strip()
        if 'batch_number' in attrs:
            attrs['batch_number'] = number
        course = attrs.get('course') or (self.instance.course if self.instance else None)
        if number and course is not None:
            taken = CourseBatch._base_manager.filter(course=course, batch_number__iexact=number)
            if self.instance is not None:
                taken = taken.exclude(pk=self.instance.pk)
            if taken.exists():
                raise serializers.ValidationError({'batch_number': 'Another batch of this course has this number.'})
        if 'shift_ids' in attrs:
            attrs['batch'] = attrs['shift_ids'][0]
        elif 'batch' in attrs:
            attrs['shift_ids'] = [attrs['batch']] if attrs['batch'] is not None else []
        if self.instance is not None and 'shift_ids' in attrs:
            kept = {s.pk for s in attrs['shift_ids']}
            for row in self.instance.shifts.select_related('shift'):
                if row.shift_id in kept:
                    continue
                if row.completed_at is not None or row.enrollments.exists():
                    raise serializers.ValidationError({'shift_ids': (
                        f'Students are in the {row.shift.name} shift, so it stays. '
                        'Move them to another shift first.'
                    )})
        return attrs

    def _save_shifts(self, batch, shifts):
        if shifts is None:
            return
        keep = {s.pk for s in shifts}
        batch.shifts.exclude(shift_id__in=keep).delete()
        have = set(batch.shifts.values_list('shift_id', flat=True))
        BatchShift.objects.bulk_create(
            [BatchShift(course_batch=batch, shift=s) for s in shifts if s.pk not in have]
        )

    def create(self, validated_data):
        shifts = validated_data.pop('shift_ids', None)
        batch = super().create(validated_data)
        self._save_shifts(batch, shifts)
        return batch

    def update(self, instance, validated_data):
        shifts = validated_data.pop('shift_ids', None)
        batch = super().update(instance, validated_data)
        self._save_shifts(batch, shifts)
        return batch

    def validate_course(self, value):
        batch = self.instance
        if batch is not None and value != batch.course and (
            batch.enrollments.exists() or batch.placements.exists()
        ):
            raise serializers.ValidationError(
                'Students are enrolled in this batch, so its course cannot change.'
            )
        return value


class BatchCostSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    voided_by_name = serializers.CharField(source='voided_by.name', read_only=True, default=None)

    class Meta:
        model = BatchCost
        fields = [
            'id', 'course_batch', 'kind', 'kind_display', 'amount', 'spent_on', 'note',
            'created_by', 'created_by_name', 'created_at',
            'voided_at', 'voided_by', 'voided_by_name', 'void_reason',
        ]
        read_only_fields = fields


class AddCostSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=BatchCost.Kind.choices)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0.01'))
    spent_on = serializers.DateField(required=False)
    note = serializers.CharField(required=False, allow_blank=True, default='')

    def validate(self, attrs):
        attrs.setdefault('spent_on', timezone.localdate())
        return attrs


class CloseSerializer(serializers.Serializer):
    reason = serializers.CharField()
    close_anyway = serializers.BooleanField(required=False, default=False)


class RegisterMarkSerializer(serializers.Serializer):
    student = serializers.IntegerField(min_value=1)
    status = serializers.ChoiceField(choices=['present', 'absent'])


class RegisterSerializer(serializers.Serializer):
    date = serializers.DateField()
    marks = RegisterMarkSerializer(many=True, allow_empty=False)


class BatchClosingSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)

    class Meta:
        model = BatchClosing
        fields = [
            'id', 'kind', 'kind_display', 'reason',
            'students', 'fees', 'collected', 'owed', 'costs', 'profit', 'checklist',
            'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = fields
