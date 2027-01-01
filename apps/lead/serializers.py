from decimal import Decimal

from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from apps.account.models import User
from apps.workspace.models import Workspace
from apps.callminutes.utils import format_duration, parse_duration_to_seconds
from apps.course.models import BatchShift, Course, CourseBatch
from apps.lead.followup_remarks import RemarksMixin
from apps.lead.followup_complete import NEXT_CHOICES
from apps.lead.origin import lead_origin
from apps.lead.services import STATUS_CHOICES
from apps.lead.models import (
    LearningMode, Institution, Province, City, LeadSource, Campaign, LeadStatus, LeadPriority,
    LeadTag, Lead, LeadCourseInterest, Enrollment, Payment, EnrollmentHistory,
    Adjustment, Placement, ReminderLog, TeamsAccount, TeamsLicence, EnquiryStageChange,
    LeadCall, LeadActivity, FollowUp, LeadDocument, Notification, VoiceNote, PaymentAccount,
    EmailTemplate, LeadAction, LeadSheetRow, Sector, LeadContact, JoinType, PaymentChangeRequest,
)


def check_assignee(user, field):
    """A lead, follow-up or sale goes to an active user."""
    if user is None:
        return
    if not user.is_active:
        raise ValidationError({field: [f'{user.name} is not an active user.']})


class PrimaryCourseField(serializers.Field):
    """Nested {id, name, price} on read; accepts an int pk or {id} on write."""

    def to_representation(self, value):
        if value is None:
            return None
        return {
            'id': value.id,
            'name': value.name,
            'price': str(value.full_amount) if value.full_amount is not None else None,
        }

    def to_internal_value(self, data):
        course_id = data.get('id') if isinstance(data, dict) else data
        try:
            course = Course.objects.get(pk=course_id)
        except (Course.DoesNotExist, TypeError, ValueError):
            raise ValidationError(f'Invalid pk "{course_id}" - course does not exist.')
        return course


class LeadSourceSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadSource
        exclude = ['branch']


class CampaignSerializer(serializers.ModelSerializer):
    class Meta:
        model = Campaign
        exclude = ['branch']


class LeadStatusSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadStatus
        exclude = ['branch']


class LeadPrioritySerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadPriority
        exclude = ['branch']


class LeadActionSerializer(serializers.ModelSerializer):
    """An action in Settings › Actions; `leads` is how many leads have it now."""
    leads = serializers.IntegerField(source='leads_count', read_only=True, default=0)

    class Meta:
        model = LeadAction
        fields = ['id', 'name', 'kind', 'show_on_leads', 'position', 'leads']

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        taken = LeadAction.objects.filter(name__iexact=value)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError('There is already an action with this name.')
        return value

    def validate_kind(self, value):
        if self.instance is not None and value != self.instance.kind:
            raise serializers.ValidationError("An action's effect can't be changed. Add a new action.")
        if value and LeadAction.objects.filter(kind=value).exclude(pk=getattr(self.instance, 'pk', None)).exists():
            raise serializers.ValidationError('Another action already does this.')
        return value


class LeadTagSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadTag
        exclude = ['branch']


class SectorSerializer(serializers.ModelSerializer):
    """A sector in Settings › Sectors; `lead_count` is how many organizations have it now."""
    lead_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Sector
        fields = ['id', 'name', 'position', 'is_active', 'lead_count']

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        taken = Sector.objects.filter(name__iexact=value)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise serializers.ValidationError('There is already a sector with this name.')
        return value


class LeadContactSerializer(serializers.ModelSerializer):
    """A person at an organization (a B2B lead)."""
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)

    class Meta:
        model = LeadContact
        fields = [
            'id', 'lead', 'name', 'designation', 'phone', 'email', 'no_email', 'notes', 'position',
            'created_at', 'created_by_name',
        ]
        read_only_fields = ['lead', 'created_at']
        extra_kwargs = {'position': {'required': False}}

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        return value


class LearningModeSerializer(serializers.ModelSerializer):
    class Meta:
        model = LearningMode
        exclude = ['branch']


class InstitutionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Institution
        exclude = ['branch']


class ProvinceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Province
        exclude = ['branch']


class CitySerializer(serializers.ModelSerializer):
    province_name = serializers.CharField(source='province.name', read_only=True)

    class Meta:
        model = City
        exclude = ['branch']


class LeadCourseInterestSerializer(serializers.ModelSerializer):
    """An enquiry. The stage changes only through the stage and lose actions."""

    course_name = serializers.SerializerMethodField()
    stage_display = serializers.CharField(source='get_stage_display', read_only=True)
    counselor_name = serializers.CharField(source='counselor.name', read_only=True, default=None)
    source_name = serializers.CharField(source='source.name', read_only=True, default=None)
    lost_reason_display = serializers.CharField(
        source='get_lost_reason_display', read_only=True, default=None,
    )
    lost_at_stage_display = serializers.CharField(
        source='get_lost_at_stage_display', read_only=True, default=None,
    )
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)

    class Meta:
        model = LeadCourseInterest
        exclude = ['branch']
        read_only_fields = [
            'lead', 'created_at', 'updated_at', 'course_name', 'stage', 'stage_changed_at',
            'lost_reason', 'lost_note', 'lost_at_stage', 'enrollment', 'created_by',
        ]

    def get_course_name(self, obj):
        return obj.course.name if obj.course else obj.course_name

    def validate_course(self, value):
        enquiry = self.instance
        if enquiry is not None and value != enquiry.course and enquiry.stage != 'new':
            raise serializers.ValidationError(
                'The course of an enquiry that has moved past New cannot change. '
                'Mark it lost and add a new enquiry.'
            )
        return value


class EnquiryStageChangeSerializer(serializers.ModelSerializer):
    from_stage_display = serializers.CharField(source='get_from_stage_display', read_only=True)
    to_stage_display = serializers.CharField(source='get_to_stage_display', read_only=True)
    changed_by_name = serializers.CharField(source='changed_by.name', read_only=True, default=None)

    class Meta:
        model = EnquiryStageChange
        fields = [
            'id', 'from_stage', 'from_stage_display', 'to_stage', 'to_stage_display',
            'note', 'changed_by', 'changed_by_name', 'created_at',
        ]
        read_only_fields = fields


class EnquiryStageSerializer(serializers.Serializer):
    stage = serializers.ChoiceField(choices=LeadCourseInterest.Stage.choices)
    note = serializers.CharField(required=False, allow_blank=True, default='')


class EnquiryLostSerializer(serializers.Serializer):
    reason = serializers.ChoiceField(choices=LeadCourseInterest.LostReason.choices)
    note = serializers.CharField(required=False, allow_blank=True, default='')


class PlacementSerializer(serializers.ModelSerializer):
    """One row of an enrollment's seat history."""

    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    course_batch_name = serializers.CharField(source='course_batch.name', read_only=True)
    from_batch_name = serializers.CharField(source='from_batch.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)

    class Meta:
        model = Placement
        fields = [
            'id', 'kind', 'kind_display', 'course_batch', 'course_batch_name',
            'from_batch', 'from_batch_name', 'started_on', 'reason',
            'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = fields


class SeatActionSerializer(serializers.Serializer):
    """Body of Join batch, Move, Pause and Resume.

    Join, Move and Resume need a batch. Move, Pause and Resume need a reason.
    started_on is the day the change takes effect (today if left out).
    """

    batch = serializers.PrimaryKeyRelatedField(queryset=CourseBatch.objects.all())
    # The batch's shift; may be left out when the batch has one open shift.
    shift = serializers.PrimaryKeyRelatedField(queryset=BatchShift.objects.all(), required=False, allow_null=True)
    reason = serializers.CharField()
    started_on = serializers.DateField(required=False)

    def __init__(self, *args, needs_batch=True, needs_reason=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not needs_batch:
            self.fields.pop('batch')
            self.fields.pop('shift')
        if not needs_reason:
            self.fields['reason'] = serializers.CharField(required=False, allow_blank=True)


class DuePartSerializer(serializers.Serializer):
    due_on = serializers.DateField()
    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal('0.01'),
    )


class FirstPaymentSerializer(serializers.Serializer):
    """The payment taken with Confirm, when nothing is paid yet."""

    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    account = serializers.PrimaryKeyRelatedField(
        queryset=PaymentAccount.objects.filter(is_active=True), required=False,
    )
    # Before accounts: still taken from older clients.
    payment_method = serializers.ChoiceField(choices=Payment.Method.choices, required=False)
    payment_date = serializers.DateTimeField(required=False)
    transaction_reference = serializers.CharField(required=False, allow_blank=True, max_length=255)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('Amount must be more than 0.')
        return value

    def validate_payment_date(self, value):
        from apps.lead.services import payment_date_refusal

        refusal = payment_date_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate(self, attrs):
        if not attrs.get('account') and not attrs.get('payment_method'):
            raise serializers.ValidationError({'account': ['Pick an account.']})
        return attrs


class DueDatesSerializer(serializers.Serializer):
    """Body of Change due dates (reason needed) and of Confirm (all optional)."""

    due_dates = DuePartSerializer(many=True, allow_empty=False)
    reason = serializers.CharField()

    def __init__(self, *args, for_confirm=False, **kwargs):
        super().__init__(*args, **kwargs)
        if for_confirm:
            self.fields.pop('reason')
            self.fields['due_dates'] = DuePartSerializer(many=True, required=False)
            self.fields['first_payment'] = FirstPaymentSerializer(required=False)
            self.fields['sold_by'] = serializers.PrimaryKeyRelatedField(
                queryset=User.objects.all(), required=False,
            )


class DueRowSerializer(serializers.Serializer):
    """One row of services.due_rows()."""

    kind = serializers.CharField()
    due_on = serializers.DateField(allow_null=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2)
    paid = serializers.DecimalField(max_digits=12, decimal_places=2)
    left = serializers.DecimalField(max_digits=12, decimal_places=2)
    status = serializers.CharField()
    days_late = serializers.IntegerField()


class EnrollmentSerializer(serializers.ModelSerializer):
    course_name = serializers.CharField(source='course.name', read_only=True)
    course_is_coding = serializers.BooleanField(source='course.is_coding', read_only=True)
    # The student's fee page, for staff to copy and send.
    fee_link = serializers.SerializerMethodField()
    lead_name = serializers.CharField(source='lead.display_name', read_only=True)
    student_name = serializers.CharField(source='student.full_name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    sold_by_name = serializers.CharField(source='sold_by.name', read_only=True, default=None)
    batch_name = serializers.CharField(source='batch.name', read_only=True)
    current_batch_name = serializers.CharField(source='current_batch.name', read_only=True)
    shift_name = serializers.CharField(source='shift.shift.name', read_only=True, default=None)
    seat_state = serializers.SerializerMethodField()
    placements = PlacementSerializer(many=True, read_only=True)
    due_dates = serializers.SerializerMethodField()
    has_fee_invoice = serializers.SerializerMethodField()
    teams_licence = serializers.SerializerMethodField()
    total_paid = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    extra_charges_total = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True,
    )
    discounts_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    write_offs_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    refunds_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    remaining_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    pending_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    is_full_paid = serializers.BooleanField(read_only=True)
    # Change course: paid on the earlier course and counted here, and the
    # part of this course's fee dropped when the student left it.
    credits_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    moved_out_total = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    join_type_display = serializers.CharField(source='get_join_type_display', read_only=True)
    is_repeat = serializers.BooleanField(read_only=True)
    # A repeat seat: the first enrollment, which holds the money.
    repeat_of_batch_name = serializers.CharField(source='repeat_of.batch.name', read_only=True, default=None)
    repeats = serializers.SerializerMethodField()
    changed_from_course_name = serializers.CharField(source='changed_from.course.name', read_only=True, default=None)
    changed_to = serializers.SerializerMethodField()
    # OTJ: the partner and OTJ batch paying for this student.
    otj = serializers.SerializerMethodField()

    PRICE_FIELDS = ('listed_fee', 'standard_discount', 'additional_discount', 'agreed_amount')

    class Meta:
        model = Enrollment
        exclude = ['branch']
        extra_kwargs = {'agreed_amount': {'required': False}}
        read_only_fields = [
            # Made only by Add repeat, Repeat from Ledger and Change course.
            'repeat_of', 'ledger_repeat', 'changed_from',
            # The student is linked by Confirm enrollment, never by hand, and
            # the seat changes only through the seat actions.
            'lead', 'student', 'current_batch',
            'created_by', 'updated_by', 'created_at', 'updated_at',
            'total_paid', 'remaining_amount','pending_total', 'is_full_paid',
            # The listed fee is the price set on the course. It follows the course.
            'listed_fee',
            # The sale day is set by Confirm enrollment.
            'confirmed_at',
        ]

    def _price_is_open(self):
        """The price can change while the enrollment is pending and nothing is paid."""
        enrollment = self.instance
        return (
            enrollment.status == Enrollment.Status.PENDING
            and not enrollment.payments.filter(status=Payment.Status.SUCCESSFUL).exists()
        )

    def get_fee_link(self, obj):
        """The student's fee page, once the enrollment is confirmed."""
        from apps.lead.fee_page import fee_link

        return fee_link(obj) if obj.pk and obj.status in Enrollment.SEAT_STATUSES else ''

    def get_due_dates(self, obj):
        """Due dates with what is paid on each. Empty while the enrollment is pending."""
        from apps.lead.services import due_rows

        if obj.status not in Enrollment.SEAT_STATUSES:
            return []
        return DueRowSerializer(due_rows(obj), many=True).data

    def get_teams_licence(self, obj):
        """The Teams licence the student holds now, or None. Uses the prefetch."""
        licence = next((t for t in obj.teams_licences.all() if t.is_open), None)
        if licence is None:
            return None
        from apps.lead.teams import STATE_LABELS, licence_state

        state, reason = licence_state(licence)
        return {
            'id': licence.id, 'teams_account': licence.teams_account_id, 'account': licence.account,
            'assigned_at': licence.assigned_at, 'paused_at': licence.paused_at,
            'details_sent_at': licence.details_sent_at, 'details_sent_to': licence.details_sent_to,
            'state': state, 'state_label': STATE_LABELS[state], 'reason': reason,
            'is_coding': licence.is_coding, 'has_password': bool(licence.password_encrypted),
        }

    def get_has_fee_invoice(self, obj):
        """True when the enrollment has an active course-fee invoice."""
        return any(
            i.type == 'enrollment' and i.status == 'active' for i in obj.invoices.all()
        )

    def get_repeats(self, obj):
        """Repeat seats of this enrollment that are live: [{id, batch, batch_name, status}]."""
        if not obj.pk:
            return []
        return [
            {'id': r.id, 'batch': r.current_batch_id or r.batch_id,
             'batch_name': (r.current_batch or r.batch).name if (r.current_batch_id or r.batch_id) else None,
             'status': r.status}
            for r in obj.repeats.select_related('batch', 'current_batch').exclude(status='cancelled')
        ]

    def get_changed_to(self, obj):
        """The enrollment Change course made from this one: {id, course_name}, or None."""
        if not obj.pk:
            return None
        new = obj.changed_to.select_related('course').order_by('-id').first()
        return {'id': new.id, 'course': new.course_id, 'course_name': new.course.name} if new else None

    def get_otj(self, obj):
        if obj.join_type != JoinType.OTJ or not obj.pk:
            return None
        member = obj.otj_members.select_related('otj_batch__partner').first()
        if member is None:
            return None
        return {
            'member': member.id, 'otj_batch': member.otj_batch_id, 'otj_batch_name': member.otj_batch.name,
            'partner': member.otj_batch.partner_id, 'partner_name': member.otj_batch.partner.name,
        }

    def get_seat_state(self, obj):
        """'seated', 'paused' or 'none'. Uses the prefetched seat history."""
        if obj.current_batch_id:
            return 'seated'
        rows = list(obj.placements.all())  # newest first
        return 'paused' if rows and rows[0].kind == Placement.Kind.PAUSE else 'none'

    def _changed(self, attrs, field):
        return field in attrs and attrs[field] != getattr(self.instance, field)

    def _join_type_of_lead(self, attrs):
        """A new enrollment with no join type takes the lead's (Normal, JRP or OTJ)."""
        if self.instance is not None or 'join_type' in attrs:
            return
        view = self.context.get('view')
        lead_pk = getattr(view, 'kwargs', {}).get('lead_pk') if view is not None else None
        join_type = Lead._base_manager.filter(pk=lead_pk).values_list('join_type', flat=True).first()
        attrs['join_type'] = join_type or JoinType.NORMAL

    def _preferred_batch_of_lead(self, attrs):
        """A new enrollment with no batch takes the batch a JRP lead picked at Add
        student (Lead.preferred_batch), when it is of this course and has a seat."""
        if self.instance is not None or attrs.get('batch') is not None or 'course' not in attrs:
            return
        view = self.context.get('view')
        lead_pk = getattr(view, 'kwargs', {}).get('lead_pk') if view is not None else None
        lead = Lead._base_manager.filter(pk=lead_pk).select_related('preferred_batch').first()
        batch = lead.preferred_batch if lead is not None else None
        if batch is not None and batch.course_id == attrs['course'].id and batch.seat_refusal() is None:
            attrs['batch'] = batch

    def _listed_fee_from_course(self, attrs):
        """A new enrollment, or a new course or join type, takes the course's price for the join type.

        Normal: the full amount. JRP: the JRP amount. OTJ: 0, with no
        discounts, because the partner pays (apps.otj).
        """
        if self.instance is not None and not (self._changed(attrs, 'course') or self._changed(attrs, 'join_type')):
            return
        course = attrs.get('course', getattr(self.instance, 'course', None))
        join_type = attrs.get('join_type', getattr(self.instance, 'join_type', JoinType.NORMAL))
        if course is None:
            return
        if self.instance is not None and not self._price_is_open():
            field = 'course' if self._changed(attrs, 'course') else 'join_type'
            raise serializers.ValidationError({field: (
                'Something is paid on this enrollment, so its course and price are fixed. '
                'Cancel it with a reason and add a new one.'
            )})
        price = course.price_for(join_type)
        if price is None:
            if join_type == JoinType.JRP:
                raise serializers.ValidationError(
                    {'join_type': 'This course has no JRP price. Set its JRP amount on the course first.'}
                )
            raise serializers.ValidationError(
                {'course': 'This course has no price. Set its full amount on the course first.'}
            )
        attrs['listed_fee'] = price
        if join_type == JoinType.OTJ:
            attrs['standard_discount'] = attrs['additional_discount'] = attrs['agreed_amount'] = Decimal('0')
        elif self.instance is None and 'agreed_amount' not in attrs:
            # Left out: the listed fee less the discounts.
            attrs['agreed_amount'] = (
                price - Decimal(attrs.get('standard_discount') or 0) - Decimal(attrs.get('additional_discount') or 0)
            )

    def _check_price(self, attrs):
        """Discounts and the agreed amount stay within the listed fee.

        Catches a typo (100000 for 10000) before an invoice is made. Anything
        above the listed fee is an extra charge, added later with a reason.
        """
        if self.instance is not None and not any(f in attrs for f in (*self.PRICE_FIELDS, 'course')):
            return
        from apps.lead.emails import npr

        def value(field):
            if field in attrs:
                return Decimal(attrs[field] if attrs[field] is not None else 0)
            return Decimal(getattr(self.instance, field, 0) or 0)

        listed = value('listed_fee')
        standard, additional = value('standard_discount'), value('additional_discount')
        agreed = value('agreed_amount')
        errors = {}
        for field, amount in (('standard_discount', standard), ('additional_discount', additional)):
            if amount < 0:
                errors[field] = "A discount can't be below 0."
        if not errors and standard + additional > listed:
            errors['additional_discount' if additional else 'standard_discount'] = (
                f'The discounts add up to more than the listed fee ({npr(listed)}).'
            )
        top = listed - standard - additional
        if agreed < 0:
            errors['agreed_amount'] = "The total can't be below 0."
        elif not errors and agreed > top:
            errors['agreed_amount'] = (
                f"The total can't be more than {npr(top)} "
                f'(the listed fee{" less discounts" if top != listed else ""}). '
                'Add an extra charge for anything more.'
            )
        if errors:
            raise serializers.ValidationError(errors)

    def validate(self, attrs):
        # Once confirmed or paid, the price is fixed. Later changes are money
        # entries with a reason.
        if self.instance is not None and not self._price_is_open():
            errors = {
                field: 'The price is fixed once the enrollment is confirmed or paid. '
                       'Add an extra charge or a discount with a reason instead.'
                for field in self.PRICE_FIELDS
                if self._changed(attrs, field)
            }
            if errors:
                raise serializers.ValidationError(errors)

        # Once confirmed, the course and the money batch are fixed too.
        if self.instance is not None and self.instance.status != Enrollment.Status.PENDING:
            errors = {}
            if self._changed(attrs, 'course'):
                errors['course'] = (
                    'The course is fixed once the enrollment is confirmed. To switch '
                    'course, cancel this enrollment with a reason and add a new one.'
                )
            if self._changed(attrs, 'batch'):
                errors['batch'] = (
                    'The batch is fixed once the enrollment is confirmed, because its '
                    'money counts there. Use Move to change where the student sits.'
                )
            if self._changed(attrs, 'sold_by'):
                errors['sold_by'] = 'Use Change counselor and give a reason.'
            if self._changed(attrs, 'join_type'):
                errors['join_type'] = (
                    'Normal, JRP or OTJ is fixed once the enrollment is confirmed. Use Change course.'
                )
            if errors:
                raise serializers.ValidationError(errors)

        self._join_type_of_lead(attrs)
        self._preferred_batch_of_lead(attrs)
        self._listed_fee_from_course(attrs)
        if self.instance is None and 'agreed_amount' not in attrs:
            raise serializers.ValidationError({'agreed_amount': 'This field is required.'})
        self._check_price(attrs)
        self._check_shift(attrs)

        if 'batch' in attrs or 'course' in attrs:
            course = attrs.get('course', getattr(self.instance, 'course', None))
            batch = attrs.get('batch', getattr(self.instance, 'batch', None))
            if batch is not None and course is not None and batch.course_id != course.id:
                raise serializers.ValidationError(
                    {'batch': 'This batch is for another course. Pick a batch of this course.'}
                )
            # The seat count decides: a closed, full or seatless batch can't be
            # picked. The seat itself is taken on confirm, checked again there.
            batch_is_new = self.instance is None or self._changed(attrs, 'batch')
            refusal = batch.seat_refusal() if batch is not None and batch_is_new else None
            if refusal:
                raise serializers.ValidationError({'batch': refusal})
        return attrs

    def _check_shift(self, attrs):
        """The shift is one of the batch's, picked before the student sits.
        A seated student changes shift with Change shift."""
        seated = self.instance is not None and self.instance.current_batch_id is not None
        if seated and self._changed(attrs, 'shift'):
            raise serializers.ValidationError({'shift': 'Use Change shift to move the student to another shift.'})
        if seated:
            return
        batch = attrs.get('batch', getattr(self.instance, 'batch', None))
        shift = attrs.get('shift', getattr(self.instance, 'shift', None))
        if shift is not None and (batch is None or shift.course_batch_id != batch.pk):
            if 'shift' in attrs:
                raise serializers.ValidationError({'shift': 'Pick a shift of the chosen batch.'})
            attrs['shift'] = None  # the batch changed: its old shift no longer fits

    def validate_status(self, value):
        # A status changes only through its action (each needs a reason and
        # writes the history), never through a plain edit.
        current = self.instance.status if self.instance else None
        pending = Enrollment.Status.PENDING
        cancelled = Enrollment.Status.CANCELLED
        if self.instance is None:
            if value != pending:
                raise serializers.ValidationError(
                    'A new enrollment starts as pending. Confirm it to make the lead a student.'
                )
            return value
        if value == current:
            return value
        if value == cancelled:
            raise serializers.ValidationError('To cancel, use Cancel enrollment and give a reason.')
        if current == cancelled:
            raise serializers.ValidationError('To reopen, use Reinstate enrollment and give a reason.')
        if current == pending:
            raise serializers.ValidationError('To confirm, use Confirm enrollment.')
        raise serializers.ValidationError('To change the status, use Change status and give a reason.')


class StatusChangeSerializer(serializers.Serializer):
    """Body of Change status."""

    status = serializers.ChoiceField(choices=[(value.value, value.label) for value in STATUS_CHOICES])
    reason = serializers.CharField()


def active_receipt_number(payment):
    """Number of the payment's active receipt, or None. Reads the prefetched invoices."""
    for invoice in payment.invoices.all():
        if invoice.status == 'active':
            return invoice.invoice_number
    return None


class PaymentChangeFields(serializers.Serializer):
    """What a payment row shows about its corrections (apps.lead.payment_changes).

    Read from the prefetched change_requests, newest first, so a list of
    payments needs no query for each one.
    """
    pending_change = serializers.SerializerMethodField()
    last_correction = serializers.SerializerMethodField()
    my_rejected_change = serializers.SerializerMethodField()

    def _note(self, change):
        from apps.lead.payment_changes import diff

        return {
            'id': change.id, 'diff': diff(change), 'reason': change.reason, 'reject_reason': change.reject_reason,
            'requested_by': change.requested_by_id,
            'requested_by_name': change.requested_by.name if change.requested_by else None,
            'decided_by_name': change.decided_by.name if change.decided_by else None,
            'decided_at': change.decided_at, 'created_at': change.created_at,
        }

    def _latest(self, payment, status):
        found = (change for change in payment.change_requests.all() if change.status == status)
        change = next(found, None)
        return self._note(change) if change else None

    def get_pending_change(self, payment):
        return self._latest(payment, PaymentChangeRequest.Status.PENDING)

    def get_last_correction(self, payment):
        return self._latest(payment, PaymentChangeRequest.Status.APPROVED)

    def get_my_rejected_change(self, payment):
        """The reader's own request, when it is the payment's latest and was rejected."""
        latest = next(iter(payment.change_requests.all()), None)
        if latest is None or latest.status != PaymentChangeRequest.Status.REJECTED:
            return None
        request = self.context.get('request')
        return self._note(latest) if request and latest.requested_by_id == request.user.pk else None


class PaymentSerializer(PaymentChangeFields, serializers.ModelSerializer):
    received_by_name = serializers.CharField(source='received_by.name', read_only=True)
    voided_by_name = serializers.CharField(source='voided_by.name', read_only=True)
    receipt_number = serializers.SerializerMethodField()
    account = serializers.PrimaryKeyRelatedField(
        queryset=PaymentAccount.objects.filter(is_active=True), required=False, allow_null=True,
    )
    account_name = serializers.CharField(read_only=True)
    # Record payment can give more discount at the same time, with a reason:
    # a discount money entry added just before the payment (needs lead.add_adjustment).
    discount = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True, write_only=True,
    )
    discount_reason = serializers.CharField(required=False, allow_blank=True, write_only=True)

    def get_receipt_number(self, payment):
        return active_receipt_number(payment)

    class Meta:
        model = Payment
        exclude = ['branch']
        read_only_fields = [
            'enrollment', 'received_by', 'created_at',
            'void_reason', 'voided_by', 'voided_at',
        ]

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError('Amount must be more than 0.')
        return value

    def validate_payment_date(self, value):
        from apps.lead.services import payment_date_refusal

        refusal = payment_date_refusal(value)
        if refusal:
            raise serializers.ValidationError(refusal)
        return value

    def validate_status(self, value):
        # A new payment is pending or successful. Confirm and Void change it later.
        if value not in (Payment.Status.PENDING, Payment.Status.SUCCESSFUL):
            raise serializers.ValidationError(
                'A new payment must be pending or successful.'
            )
        return value

    def validate_discount(self, value):
        if value is not None and value <= 0:
            raise serializers.ValidationError('A discount must be more than 0.')
        return value

    def validate(self, attrs):
        if not attrs.get('account') and not attrs.get('payment_method'):
            raise serializers.ValidationError({'account': ['Pick an account.']})
        if attrs.get('discount'):
            attrs['discount_reason'] = (attrs.get('discount_reason') or '').strip()
            if not attrs['discount_reason']:
                raise serializers.ValidationError({'discount_reason': ['Say why the discount is given.']})
        else:
            attrs.pop('discount', None)
            attrs.pop('discount_reason', None)
        return attrs


class RequestChangeSerializer(serializers.Serializer):
    """POST …/payments/{id}/request-change/: the fields to correct, and why."""
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, required=False)
    payment_date = serializers.DateTimeField(required=False)
    account = serializers.PrimaryKeyRelatedField(queryset=PaymentAccount.objects.all(), required=False)
    transaction_reference = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=255)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    reason = serializers.CharField()

    # The same rules as a new payment.
    validate_amount = PaymentSerializer.validate_amount
    validate_payment_date = PaymentSerializer.validate_payment_date


class PaymentChangeRequestSerializer(serializers.ModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    requested_by_name = serializers.CharField(source='requested_by.name', read_only=True, default=None)
    decided_by_name = serializers.CharField(source='decided_by.name', read_only=True, default=None)
    diff = serializers.SerializerMethodField()

    class Meta:
        model = PaymentChangeRequest
        fields = [
            'id', 'payment', 'enrollment', 'lead', 'lead_name', 'course_name', 'snapshot', 'changes', 'diff',
            'reason', 'status', 'status_display', 'requested_by', 'requested_by_name',
            'decided_by', 'decided_by_name', 'decided_at', 'reject_reason', 'created_at',
        ]
        read_only_fields = fields

    def get_diff(self, change):
        from apps.lead.payment_changes import diff

        return diff(change)


class PaymentAccountSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentAccount
        fields = ['id', 'name', 'is_active', 'created_at']
        read_only_fields = ['created_at']

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        same = PaymentAccount.objects.filter(name__iexact=value)
        if self.instance:
            same = same.exclude(pk=self.instance.pk)
        if same.exists():
            raise serializers.ValidationError('An account with this name already exists.')
        return value


class EnrollmentHistorySerializer(serializers.ModelSerializer):
    action_display = serializers.CharField(source='get_action_display', read_only=True)
    performed_by_name = serializers.CharField(source='performed_by.name', read_only=True)

    class Meta:
        model = EnrollmentHistory
        fields = [
            'id', 'enrollment', 'action', 'action_display', 'reason',
            'before', 'after', 'performed_by', 'performed_by_name', 'created_at',
        ]
        read_only_fields = fields


class AdjustmentSerializer(serializers.ModelSerializer):
    kind_display = serializers.CharField(source='get_kind_display', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    amount = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal('0.01'),
    )
    reason = serializers.CharField()
    # Staff add only these; credit and moved_out come from Change course.
    kind = serializers.ChoiceField(choices=[(k.value, k.label) for k in Adjustment.BY_HAND])
    linked_course_name = serializers.CharField(source='linked_enrollment.course.name', read_only=True, default=None)

    class Meta:
        model = Adjustment
        fields = [
            'id', 'enrollment', 'kind', 'kind_display', 'amount', 'reason',
            'linked_enrollment', 'linked_course_name',
            'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'enrollment', 'linked_enrollment', 'created_by', 'created_at']


class ReminderLogSerializer(serializers.ModelSerializer):
    step_display = serializers.CharField(source='get_step_display', read_only=True)
    channel_display = serializers.CharField(source='get_channel_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)

    class Meta:
        model = ReminderLog
        fields = [
            'id', 'due_on', 'amount', 'step', 'step_display', 'channel', 'channel_display',
            'sent_to', 'status', 'status_display', 'error', 'followup', 'message', 'created_at',
        ]
        read_only_fields = fields


class ReasonSerializer(serializers.Serializer):
    """Body of every action that needs a reason. Blank or spaces-only is refused."""

    reason = serializers.CharField()


class NextBatchSerializer(serializers.Serializer):
    """Interested in next batch (requirement 21): the batch, or (batch not made yet) the
    start date and optionally the course. A batch with a start date uses its own date."""

    course_batch = serializers.PrimaryKeyRelatedField(
        queryset=CourseBatch.objects.exclude(status=CourseBatch.Status.CLOSED), required=False, allow_null=True,
    )
    start_date = serializers.DateField(required=False, allow_null=True)
    course = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), required=False, allow_null=True)

    def validate(self, attrs):
        from apps.lead.followup_time import NEPAL

        batch = attrs.get('course_batch')
        start = batch.start_date if batch and batch.start_date else attrs.get('start_date')
        if start is None:
            raise ValidationError({'start_date': 'Give the date the batch starts.'})
        if start < timezone.now().astimezone(NEPAL).date():
            raise ValidationError({'start_date': 'That batch has already started. Pick a coming one.'})
        attrs['start_date'] = start
        return attrs


def _check_next_batch(attrs, action, next_=None):
    """next_batch goes only with the Interested in next batch action (or next=next_batch)."""
    if attrs.get('next_batch') and next_ != 'next_batch' and (action is None or action.kind != LeadAction.Kind.NEXT_BATCH):
        raise ValidationError({'next_batch': 'Pick "Interested in next batch" to save a batch.'})


class CompleteFollowUpSerializer(serializers.Serializer):
    """Body of Complete on a follow-up: what happened, and what comes next (apps/lead/followup_complete.py)."""

    next = serializers.ChoiceField(choices=NEXT_CHOICES, default='done')
    notes = serializers.CharField(required=False, allow_blank=True, default='')
    # The lead's new status, if it changes.
    status = serializers.PrimaryKeyRelatedField(
        queryset=LeadStatus.objects.filter(is_active=True), required=False, allow_null=True, default=None,
    )
    # next=follow_up
    scheduled_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    reminder_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    purpose = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)
    # next=dead
    dead_reason = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    # How long they talked: logs a call of that length, like Log call.
    talk_seconds = serializers.IntegerField(min_value=0, max_value=4 * 60 * 60, required=False, default=0)
    # The lead's action (apps/lead/actions.py), e.g. Seems interested.
    action = serializers.PrimaryKeyRelatedField(
        queryset=LeadAction.objects.all(), required=False, allow_null=True, default=None,
    )
    # next=next_batch or a next-batch action: which batch and when it starts (requirement 21).
    next_batch = NextBatchSerializer(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        _check_next_batch(attrs, attrs.get('action'), attrs['next'])
        if attrs['next'] == 'follow_up' and not attrs.get('scheduled_at'):
            raise ValidationError({'scheduled_at': 'Pick when the next follow-up is.'})
        action = attrs.get('action')
        if action and action.kind == LeadAction.Kind.NOT_INTERESTED and attrs['next'] == 'follow_up':
            raise ValidationError({'action': f'A lead marked {action.name} gets no follow-up.'})
        if attrs['next'] == 'dead' and not attrs.get('dead_reason', '').strip():
            raise ValidationError({'dead_reason': 'Give a reason.'})
        return attrs


class MarkDeadSerializer(serializers.Serializer):
    """Body of Mark dead on a lead."""

    reason = serializers.CharField(max_length=255)


class EnquiredAgainSerializer(serializers.Serializer):
    """Body of Enquired again (apps.lead.again): the New lead form, put on the lead it found.

    `updates` holds the lead fields to save (apps.lead.again.FORM_FIELDS),
    checked like an edit of the lead.
    """

    updates = serializers.DictField(required=False, default=dict)
    # Each course is a new enquiry.
    courses = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), many=True, required=False, default=list)
    source = serializers.PrimaryKeyRelatedField(
        queryset=LeadSource.objects.all(), required=False, allow_null=True,
    )
    note = serializers.CharField(required=False, allow_blank=True, default='', max_length=2000)
    bring_back = serializers.BooleanField(required=False, default=False)

    def validate_updates(self, value):
        from apps.lead.again import FORM_FIELDS

        unknown = sorted(set(value) - set(FORM_FIELDS))
        if unknown:
            raise ValidationError(f"These can't be changed here: {', '.join(unknown)}.")
        return value


class TransferSerializer(serializers.Serializer):
    """Body of Transfer: move leads to another workspace (apps.lead.transfer).

    Without `counselor` each lead keeps its counselor when they can open the
    other workspace; null leaves the leads with none. dry_run=true only says
    what would happen, and needs no note. From the student lists, send
    `students` (student ids) instead of, or with, `leads`: each means its lead.
    """

    leads = serializers.ListField(
        child=serializers.IntegerField(min_value=1), max_length=200, required=False, default=list,
    )
    students = serializers.ListField(
        child=serializers.IntegerField(min_value=1), max_length=200, required=False, default=list,
    )
    workspace = serializers.SlugRelatedField(slug_field='slug', queryset=Workspace.objects.all())
    counselor = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(is_active=True), allow_null=True, required=False,
    )
    note = serializers.CharField(max_length=2000, required=False, allow_blank=True, default='')
    dry_run = serializers.BooleanField(default=False)

    def validate(self, data):
        from apps.lead.transfer import can_open
        from apps.workspace.context import current_workspace_id

        from apps.student.models import Student

        user = self.context['request'].user
        if data['students']:
            found = dict(Student.objects.filter(pk__in=data['students']).values_list('pk', 'lead_id'))
            if set(found) != set(data['students']):
                raise ValidationError({'students': ['Some of these students are not here.']})
            if None in found.values():
                raise ValidationError({'students': ['A student without a lead can’t move.']})
            data['leads'] = list(dict.fromkeys(data['leads'] + [found[pk] for pk in data['students']]))
        if not data['leads']:
            raise ValidationError({'leads': ['Pick the leads or students to move.']})
        if len(data['leads']) > 200:
            raise ValidationError({'leads': ['At most 200 at a time.']})
        workspace = data['workspace']
        if not can_open(user, workspace):
            raise ValidationError({'workspace': [f'You cannot open {workspace.name}.']})
        if workspace.pk == current_workspace_id():
            raise ValidationError({'workspace': ['The leads are already in this workspace.']})
        counselor = data.get('counselor')
        if counselor is not None and not can_open(counselor, workspace):
            raise ValidationError({'counselor': [f'{counselor.name} cannot open {workspace.name}.']})
        data['note'] = data['note'].strip()
        if not data['dry_run'] and not data['note']:
            raise ValidationError({'note': ['Write why they move.']})
        return data


class ChangeAccountSerializer(serializers.Serializer):
    """Body of Change account on a payment: the new account and why."""

    account = serializers.PrimaryKeyRelatedField(queryset=PaymentAccount.objects.filter(is_active=True))
    reason = serializers.CharField()


class MovePaymentsSerializer(serializers.Serializer):
    """Body of deleting an account that has payments: where they go."""

    move_to = serializers.PrimaryKeyRelatedField(queryset=PaymentAccount.objects.filter(is_active=True))


class AgentChangeSerializer(serializers.Serializer):
    """Body of Change agent."""

    sold_by = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    reason = serializers.CharField()


class LeadMinSerializer(serializers.ModelSerializer):
    class Meta:
        model = Lead
        fields = ['id', 'reference_number', 'full_name', 'username', 'phone', 'status', 'priority', 'lead_score']


class LeadTagMiniSerializer(serializers.ModelSerializer):
    class Meta:
        model = LeadTag
        fields = ['id', 'name', 'color']


class LeadListSerializer(serializers.ModelSerializer):
    status_name = serializers.CharField(source='status.name', read_only=True)
    priority_name = serializers.CharField(source='priority.name', read_only=True)
    priority_color = serializers.CharField(source='priority.color', read_only=True)
    status_color = serializers.CharField(source='status.color', read_only=True)
    source_name = serializers.CharField(source='source.name', read_only=True)
    # The tags with their names, for the pills ("Transferred from B2C").
    tag_list = LeadTagMiniSerializer(source='tags', many=True, read_only=True)
    campaign_name = serializers.CharField(source='campaign.name', read_only=True)
    assigned_counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True)
    primary_course = PrimaryCourseField(required=False, allow_null=True)
    province_name = serializers.CharField(source='province.name', read_only=True)
    city_name = serializers.CharField(source='city.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    updated_by_name = serializers.CharField(source='updated_by.name', read_only=True)
    dead_by_name = serializers.CharField(source='dead_by.name', read_only=True, default=None)
    parked_by_name = serializers.CharField(source='parked_by.name', read_only=True, default=None)
    action_name = serializers.CharField(source='action.name', read_only=True, default=None)
    action_kind = serializers.CharField(source='action.kind', read_only=True, default=None)
    sector_name = serializers.CharField(source='sector.name', read_only=True, default=None)
    # walk_in, counseling, social, website or other (apps/lead/origin.py).
    origin = serializers.SerializerMethodField()
    join_type_display = serializers.CharField(source='get_join_type_display', read_only=True)
    # OTJ: [{member, otj_batch, otj_batch_name, partner, partner_name, fee}].
    otj = serializers.SerializerMethodField()
    # B2B: the people at the organization (prefetched in position order) and
    # when it was last emailed from the CRM (annotated on the lead list).
    contacts_count = serializers.SerializerMethodField()
    first_contact = serializers.SerializerMethodField()
    last_emailed_at = serializers.SerializerMethodField()
    # B2B: how many visits and trainings (cancelled left out), and the newest visit's date.
    visits_count = serializers.SerializerMethodField()
    last_visit_at = serializers.SerializerMethodField()
    trainings_count = serializers.SerializerMethodField()
    # The newest call and how many there are (annotated on the lead list).
    last_call_at = serializers.SerializerMethodField()
    last_call_outcome = serializers.SerializerMethodField()
    calls_count = serializers.SerializerMethodField()
    # The newest change other than a call: when, what (an activity type,
    # status, counselor, dead, edit, stu_edit, contact, visit, training, tr_payment,
    # follow_up, follow_up_done, enquiry or enquiry_stage) and, for a status, counselor or dead change, the new value.
    last_activity_at = serializers.SerializerMethodField()
    last_activity_type = serializers.SerializerMethodField()
    last_activity_detail = serializers.SerializerMethodField()
    # Interested in next batch (requirement 21): the batch, start date and its follow-up, or null.
    next_batch = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        exclude = ['branch']

    def get_next_batch(self, obj):
        from apps.lead import next_batch

        return next_batch.as_json(next_batch.active_for(obj))

    def get_otj(self, obj):
        """OTJ leads: the partner and OTJ batch(es) they belong to, newest first. Uses the prefetch."""
        rows = sorted(obj.otj_memberships.all(), key=lambda m: m.created_at, reverse=True)
        return [
            {'member': m.id, 'otj_batch': m.otj_batch_id, 'otj_batch_name': m.otj_batch.name,
             'partner': m.otj_batch.partner_id, 'partner_name': m.otj_batch.partner.name, 'fee': str(m.fee)}
            for m in rows
        ]

    @staticmethod
    def _last_other(obj):
        """(when, what, detail) of the newest change other than a call, from the list annotations."""
        change_field = getattr(obj, 'last_change_field', None)
        change_to = getattr(obj, 'last_change_to', None) or None
        if change_field == 'counselor' and change_to is None:
            change_to = 'Unassigned'
        if change_field in ('edit', 'stu_edit', 'contact', 'visit', 'training', 'tr_payment'):
            change_to = None
        found = [
            (at, what, detail) for at, what, detail in (
                (getattr(obj, 'other_activity_at', None), getattr(obj, 'other_activity_type', None), None),
                (getattr(obj, 'last_change_at', None), change_field, change_to),
                (getattr(obj, 'followup_added_at', None), 'follow_up', None),
                (getattr(obj, 'followup_done_at', None), 'follow_up_done', None),
                (getattr(obj, 'enquiry_added_at', None), 'enquiry', None),
                (getattr(obj, 'enquiry_stage_at', None), 'enquiry_stage', None),
            ) if at and what
        ]
        return max(found, key=lambda item: item[0]) if found else (None, None, None)

    def get_last_activity_at(self, obj):
        value = self._last_other(obj)[0]
        return serializers.DateTimeField().to_representation(value) if value else None

    def get_last_activity_type(self, obj):
        return self._last_other(obj)[1]

    def get_last_activity_detail(self, obj):
        return self._last_other(obj)[2]

    def get_origin(self, obj):
        return lead_origin(obj)

    def get_last_call_at(self, obj):
        value = getattr(obj, 'last_call_at', None)
        return serializers.DateTimeField().to_representation(value) if value else None

    def get_last_call_outcome(self, obj):
        return getattr(obj, 'last_call_outcome', None)

    def get_calls_count(self, obj):
        return getattr(obj, 'calls_count', 0)

    def get_contacts_count(self, obj):
        return len(obj.contacts.all())

    def get_first_contact(self, obj):
        contact = next(iter(obj.contacts.all()), None)
        if contact is None:
            return None
        return {
            'id': contact.pk, 'name': contact.name, 'designation': contact.designation,
            'phone': contact.phone, 'email': contact.email,
        }

    def get_last_emailed_at(self, obj):
        value = getattr(obj, 'last_emailed_at', None)
        return serializers.DateTimeField().to_representation(value) if value else None

    def get_visits_count(self, obj):
        return getattr(obj, 'visits_count', 0)

    def get_last_visit_at(self, obj):
        value = getattr(obj, 'last_visit_at', None)
        return value.isoformat() if value else None

    def get_trainings_count(self, obj):
        return getattr(obj, 'trainings_count', 0)


class LeadSheetRowSerializer(serializers.ModelSerializer):
    edited_by_name = serializers.CharField(source='edited_by.name', read_only=True, default=None)

    class Meta:
        model = LeadSheetRow
        fields = [
            'id', 'sheet', 'submitted_at', 'course_name', 'call_status', 'highlight',
            'enrollment_status', 'columns', 'imported_at', 'edited_by', 'edited_by_name', 'edited_at', 'edits',
        ]


class EditSheetRowSerializer(serializers.Serializer):
    """PATCH leads/{lead}/sheet-rows/{row}/: only the fields that change (Ledger › Edit)."""
    course_name = serializers.CharField(max_length=255, required=False, allow_blank=True)
    call_status = serializers.CharField(max_length=100, required=False, allow_blank=True)
    enrollment_status = serializers.CharField(max_length=50, required=False, allow_blank=True)
    remarks = serializers.CharField(required=False, allow_blank=True)

    def validate_enrollment_status(self, value):
        from apps.lead.ledger import ENROLLMENT_STATUSES

        value = value.strip()
        for status in ENROLLMENT_STATUSES:
            if value.lower() == status.lower():
                return status
        raise serializers.ValidationError('Pick Enrolled, Not Enrolled, or leave it empty.')


class LedgerLeadSerializer(serializers.ModelSerializer):
    """A lead on Ledger, with its newest sheet row (sheet_rows prefetched newest first).

    A completed OTJ student has ledger_source "otj", no sheet row, and otj
    (partner and OTJ batch). ledger_date is the sheet date or when the OTJ
    batch was completed (annotated by apps.lead.ledger.ledger_leads).
    """
    primary_course_name = serializers.CharField(source='primary_course.name', read_only=True, default=None)
    assigned_counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True, default=None)
    sheet = serializers.SerializerMethodField()
    sheet_rows_count = serializers.SerializerMethodField()
    ledger_date = serializers.DateTimeField(read_only=True, default=None)
    ledger_source = serializers.SerializerMethodField()
    otj = serializers.SerializerMethodField()
    is_student = serializers.BooleanField(source='is_converted', read_only=True)
    # The sheet says Enrolled: they can repeat a batch with no payment (POST leads/{id}/ledger-repeat/).
    can_repeat = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        fields = [
            'id', 'reference_number', 'full_name', 'phone', 'secondary_phone', 'email', 'address',
            'primary_course', 'primary_course_name', 'assigned_counselor', 'assigned_counselor_name',
            'heard_from', 'custom_data', 'created_at', 'ledger_at', 'ledger_date', 'ledger_source', 'otj',
            'is_student', 'sheet', 'sheet_rows_count', 'can_repeat',
        ]

    def get_can_repeat(self, obj):
        return any(row.enrollment_status.strip().lower() == 'enrolled' for row in obj.sheet_rows.all())

    def get_ledger_source(self, obj):
        from apps.lead.ledger import on_ledger

        return 'sheet' if on_ledger(obj) else 'otj'

    def get_otj(self, obj):
        from apps.lead.ledger import completed_otj

        return completed_otj(obj)

    def get_sheet(self, obj):
        rows = list(obj.sheet_rows.all())
        return LeadSheetRowSerializer(rows[0]).data if rows else None

    def get_sheet_rows_count(self, obj):
        return len(obj.sheet_rows.all())


class LeadImportSerializer(serializers.Serializer):
    """An import file, what to do with duplicates, and the defaults for blanks."""

    file = serializers.FileField()
    duplicates = serializers.ChoiceField(choices=['skip', 'import'], default='skip')
    default_source = serializers.PrimaryKeyRelatedField(
        queryset=LeadSource.objects.all(), required=False, allow_null=True)
    default_campaign = serializers.PrimaryKeyRelatedField(
        queryset=Campaign.objects.all(), required=False, allow_null=True)
    default_status = serializers.PrimaryKeyRelatedField(
        queryset=LeadStatus.objects.all(), required=False, allow_null=True)
    default_priority = serializers.PrimaryKeyRelatedField(
        queryset=LeadPriority.objects.all(), required=False, allow_null=True)
    default_course = serializers.PrimaryKeyRelatedField(
        queryset=Course.objects.all(), required=False, allow_null=True)
    default_counselor = serializers.PrimaryKeyRelatedField(
        queryset=User.objects.filter(is_active=True), required=False, allow_null=True)

    def defaults(self):
        d = self.validated_data
        keys = ('source', 'campaign', 'status', 'priority', 'course', 'counselor')
        return {k: d[f'default_{k}'] for k in keys if d.get(f'default_{k}') is not None}


ONE_OF_NAME_USERNAME_PHONE = 'Add a name, username or phone number.'


class LeadSerializer(serializers.ModelSerializer):
    status_name = serializers.CharField(source='status.name', read_only=True)
    priority_name = serializers.CharField(source='priority.name', read_only=True)
    priority_color = serializers.CharField(source='priority.color', read_only=True)
    status_color = serializers.CharField(source='status.color', read_only=True)
    source_name = serializers.CharField(source='source.name', read_only=True)
    # The tags with their names, for the pills ("Transferred from B2C").
    tag_list = LeadTagMiniSerializer(source='tags', many=True, read_only=True)
    campaign_name = serializers.CharField(source='campaign.name', read_only=True)
    assigned_counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True)
    primary_course = PrimaryCourseField(required=False, allow_null=True)
    province_name = serializers.CharField(source='province.name', read_only=True)
    city_name = serializers.CharField(source='city.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    updated_by_name = serializers.CharField(source='updated_by.name', read_only=True)
    dead_by_name = serializers.CharField(source='dead_by.name', read_only=True, default=None)
    parked_by_name = serializers.CharField(source='parked_by.name', read_only=True, default=None)
    action_name = serializers.CharField(source='action.name', read_only=True, default=None)
    action_kind = serializers.CharField(source='action.kind', read_only=True, default=None)
    sector_name = serializers.CharField(source='sector.name', read_only=True, default=None)
    origin = serializers.SerializerMethodField()
    on_ledger = serializers.SerializerMethodField()
    sheet_rows_count = serializers.SerializerMethodField()

    call_count = serializers.SerializerMethodField()
    next_followup = serializers.SerializerMethodField()
    enrollment_summary = serializers.SerializerMethodField()
    join_type_display = serializers.CharField(source='get_join_type_display', read_only=True)
    preferred_batch_name = serializers.CharField(source='preferred_batch.name', read_only=True, default=None)
    otj = serializers.SerializerMethodField()
    # Interested in next batch (requirement 21): the batch, start date and its follow-up, or null.
    next_batch = serializers.SerializerMethodField()

    def get_next_batch(self, obj):
        from apps.lead import next_batch

        return next_batch.as_json(next_batch.active_for(obj)) if obj.pk else None

    class Meta:
        model = Lead
        exclude = ['branch']
        read_only_fields = [
            'reference_number', 'created_at', 'updated_at', 'created_by', 'updated_by',
            'is_converted', 'converted_at', 'is_deleted', 'deleted_at', 'deleted_by',
            'lead_score',
        ]

    def get_origin(self, obj):
        return lead_origin(obj)

    def get_otj(self, obj):
        """OTJ leads: the partner and OTJ batch(es) they belong to, newest first. Uses the prefetch."""
        rows = sorted(obj.otj_memberships.all(), key=lambda m: m.created_at, reverse=True)
        return [
            {'member': m.id, 'otj_batch': m.otj_batch_id, 'otj_batch_name': m.otj_batch.name,
             'partner': m.otj_batch.partner_id, 'partner_name': m.otj_batch.partner.name, 'fee': str(m.fee)}
            for m in rows
        ]

    def get_on_ledger(self, obj):
        from apps.lead.ledger import on_ledger

        return on_ledger(obj)

    def get_sheet_rows_count(self, obj):
        return obj.sheet_rows.count()

    def validate_expected_revenue(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Expected revenue can't be below 0.")
        return value

    def validate(self, attrs):
        lead = self.instance
        # Name and phone are optional, but a lead needs one of name, username and phone.
        for key in ('full_name', 'username', 'phone'):
            if isinstance(attrs.get(key), str):
                attrs[key] = attrs[key].strip()
        if not any(
            attrs[key] if key in attrs else getattr(lead, key, None)
            for key in ('full_name', 'username', 'phone')
        ):
            raise ValidationError(ONE_OF_NAME_USERNAME_PHONE)

        # A new counselor is checked; an unchanged one is kept.
        counselor = attrs.get('assigned_counselor', getattr(lead, 'assigned_counselor', None))
        if lead is None or counselor != lead.assigned_counselor:
            check_assignee(counselor, 'assigned_counselor')
        self._check_preferred_batch(attrs)
        return attrs

    def _check_preferred_batch(self, attrs):
        """Requirement 26: a JRP lead's batch, a batch of their course that isn't closed.
        A batch picked here is refused when it doesn't fit; one kept from before is
        cleared when the lead stops being JRP or changes course."""
        lead = self.instance
        picked = 'preferred_batch' in attrs
        batch = attrs['preferred_batch'] if picked else getattr(lead, 'preferred_batch', None)
        if batch is None:
            return
        join_type = attrs.get('join_type', getattr(lead, 'join_type', JoinType.NORMAL))
        course = attrs['primary_course'] if 'primary_course' in attrs else getattr(lead, 'primary_course', None)
        if join_type != JoinType.JRP:
            problem = 'Only a JRP student picks a batch here. Set Joins as to JRP.'
        elif course is None:
            problem = 'Pick the course first.'
        elif batch.course_id != course.id:
            problem = 'This batch is for another course. Pick a batch of the chosen course.'
        elif picked and batch.status == CourseBatch.Status.CLOSED and batch != getattr(lead, 'preferred_batch', None):
            problem = 'This batch is closed. Pick an upcoming or running batch.'
        else:
            return
        if picked:
            raise ValidationError({'preferred_batch': [problem]})
        attrs['preferred_batch'] = None

    def update(self, instance, validated_data):
        # The form sends only its own custom data: keep the file an import came from.
        imported = (instance.custom_data or {}).get('import_file')
        if imported and 'custom_data' in validated_data:
            validated_data['custom_data'] = {
                **(validated_data['custom_data'] or {}), 'import_file': imported,
            }
        return super().update(instance, validated_data)

    def get_call_count(self, obj):
        return obj.calls.count()

    def get_next_followup(self, obj):
        followup = obj.followups.filter(status='pending').order_by('scheduled_at').first()
        if followup:
            return {
                'id': followup.id,
                'scheduled_at': followup.scheduled_at,
                'purpose': followup.purpose,
                'assigned_to': followup.assigned_to_id,
                'assigned_to_name': followup.assigned_to.name if followup.assigned_to else None,
            }
        return None

    def get_enrollment_summary(self, obj):
        enrollment = obj.enrollments.order_by('-enrollment_date').first()
        if enrollment:
            return {
                'is_enrolled': True,
                'latest_status': enrollment.status,
                'course': enrollment.course.name,
                'batch': enrollment.batch.code if enrollment.batch else None,
            }
        return {'is_enrolled': False, 'latest_status': None, 'course': None, 'batch': None}


def call_recording(call):
    """The call's uploaded recording (played at calls/{id}/recording/), or None."""
    try:
        recording = call.recording
    except VoiceNote.DoesNotExist:
        return None
    return {
        'id': recording.id,
        'content_type': recording.content_type,
        'size_bytes': recording.size_bytes,
        'duration_seconds': recording.duration_seconds,
        'created_by': recording.created_by_id,
        'created_at': recording.created_at,
    }


class LeadCallSerializer(serializers.ModelSerializer):
    caller_name = serializers.CharField(source='caller', read_only=True)
    # The outcome is a lead status: it becomes the call's outcome (by name)
    # and the lead's status. A plain outcome text is still taken.
    status = serializers.PrimaryKeyRelatedField(
        queryset=LeadStatus.objects.filter(is_active=True), write_only=True, required=False, allow_null=True,
    )
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    # Blank for a lead with no number: a WhatsApp or other app call.
    phone_number = serializers.CharField(
        max_length=20, required=False, allow_blank=True, allow_null=True, default='',
    )
    duration_input = serializers.CharField(write_only=True, required=False)
    duration_formatted = serializers.SerializerMethodField()
    recording = serializers.SerializerMethodField()
    action = serializers.PrimaryKeyRelatedField(
        queryset=LeadAction.objects.all(), required=False, allow_null=True,
    )
    action_name = serializers.CharField(source='action.name', read_only=True, default=None)
    # Next action "Switch course" (requirement 27): the lead's main course becomes this one
    # when the call is logged. The earlier enquiry stays in the lead's enquiries and history.
    switch_course = serializers.PrimaryKeyRelatedField(
        queryset=Course.objects.all(), write_only=True, required=False, allow_null=True,
    )
    # With the Interested in next batch action: {course_batch | start_date [, course]}.
    next_batch = NextBatchSerializer(write_only=True, required=False, allow_null=True)

    def get_recording(self, obj):
        return call_recording(obj)

    def validate_phone_number(self, value):
        return value or ''

    class Meta:
        model = LeadCall
        exclude = ['branch']
        # Calls about a refund case are logged on the case (apps.lead.refunds).
        read_only_fields = ['lead', 'created_by', 'created_at', 'refund_case']

    def get_duration_formatted(self, obj):
        return format_duration(obj.duration_seconds)

    def validate_duration_seconds(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("The duration can't be below 0.")
        return value

    def to_internal_value(self, data):
        if 'duration_input' in data and data.get('duration_input'):
            try:
                data['duration_seconds'] = parse_duration_to_seconds(
                    data['duration_input'],
                )
            except DjangoValidationError as exc:
                raise serializers.ValidationError({
                    'duration_input': exc.messages[0] if exc.messages else str(exc),
                })
        return super().to_internal_value(data)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get('status') is not None:
            attrs['outcome'] = attrs['status'].name
        action = attrs.get('action')
        when = attrs.get('next_followup_at', getattr(self.instance, 'next_followup_at', None))
        if action is not None and action.kind == LeadAction.Kind.NOT_INTERESTED and when:
            raise serializers.ValidationError({'action': f'A lead marked {action.name} gets no follow-up.'})
        _check_next_batch(attrs, action)
        return attrs

    def create(self, validated_data):
        validated_data.pop('duration_input', None)
        validated_data.pop('status', None)
        validated_data.pop('switch_course', None)
        validated_data.pop('next_batch', None)
        return super().create(validated_data)

    def update(self, instance, validated_data):
        # duration_seconds and caller are locked after creation so the
        # call-minutes ledger cannot be gamed.
        validated_data.pop('duration_seconds', None)
        validated_data.pop('duration_input', None)
        validated_data.pop('caller', None)
        validated_data.pop('status', None)
        validated_data.pop('switch_course', None)  # only when the call is logged
        validated_data.pop('next_batch', None)
        return super().update(instance, validated_data)


class GlobalCallSerializer(serializers.ModelSerializer):
    lead_name = serializers.CharField(source='lead.display_name', read_only=True)
    lead_reference_number = serializers.CharField(
        source='lead.reference_number', read_only=True,
    )
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    recording = serializers.SerializerMethodField()

    def get_recording(self, obj):
        return call_recording(obj)

    class Meta:
        model = LeadCall
        fields = [
            'id', 'lead', 'lead_name', 'lead_reference_number',
            'call_timestamp', 'direction', 'caller', 'phone_number',
            'duration_seconds', 'outcome', 'notes', 'recording_url', 'recording',
            'next_followup_at', 'next_action',
            'created_by', 'created_by_name', 'created_at',
        ]
        read_only_fields = fields


class LeadActivitySerializer(serializers.ModelSerializer):
    performed_by_name = serializers.CharField(source='performed_by.name', read_only=True)
    # A note needs only its text: the title defaults to the type and the time to now.
    title = serializers.CharField(max_length=255, required=False, allow_blank=True)
    activity_at = serializers.DateTimeField(required=False)

    class Meta:
        model = LeadActivity
        exclude = ['branch']
        # performed_by is who added it, set when it is added.
        read_only_fields = ['lead', 'performed_by', 'created_at']

    def validate(self, attrs):
        kind = attrs.get('activity_type', getattr(self.instance, 'activity_type', None))
        description = attrs.get('description', getattr(self.instance, 'description', None))
        title_given = attrs.get('title', getattr(self.instance, 'title', None))
        if kind == LeadActivity.ActivityType.NOTE and not ((description or '').strip() or (title_given or '').strip()):
            raise ValidationError({'description': 'Write the note.'})
        if 'description' in attrs and isinstance(attrs['description'], str):
            attrs['description'] = attrs['description'].strip()
        if not self.instance or 'title' in attrs:
            title = (attrs.get('title') or '').strip()
            if not title and kind:
                title = LeadActivity.ActivityType(kind).label
            attrs['title'] = title
            if not title:
                raise ValidationError({'title': 'This field is required.'})
        if not self.instance and not attrs.get('activity_at'):
            attrs['activity_at'] = timezone.now()
        return attrs


class FollowUpSerializer(RemarksMixin, serializers.ModelSerializer):
    assigned_to_name = serializers.CharField(source='assigned_to.name', read_only=True)
    cancelled_by_name = serializers.CharField(source='cancelled_by.name', read_only=True, default=None)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    updated_by_name = serializers.CharField(source='updated_by.name', read_only=True)
    enrollment_course_name = serializers.CharField(
        source='enrollment.course.name', read_only=True, default=None,
    )

    class Meta:
        model = FollowUp
        exclude = ['branch']
        # enrollment is set only by the payment reminder job.
        read_only_fields = [
            'lead', 'enrollment', 'created_by', 'updated_by', 'created_at', 'updated_at',
            'reminder_sent', 'missed_count', 'missed_since',
            # Set by POST .../cancel/ (apps/lead/followup_cancel.py).
            'cancel_reason', 'cancelled_by', 'cancelled_at',
        ]


class LeadDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.CharField(source='uploaded_by.name', read_only=True)

    class Meta:
        model = LeadDocument
        exclude = ['branch']
        read_only_fields = ['lead', 'uploaded_by', 'uploaded_at']


class VoiceNoteSerializer(serializers.ModelSerializer):
    """Upload: multipart with `file` (audio), optional `enquiry`, `duration_seconds`, `note`."""

    file = serializers.FileField(write_only=True)
    course_name = serializers.SerializerMethodField()
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)

    class Meta:
        model = VoiceNote
        fields = [
            'id', 'lead', 'enquiry', 'course_name', 'content_type', 'size_bytes',
            'duration_seconds', 'note', 'created_by', 'created_by_name', 'created_at',
            'file',
        ]
        read_only_fields = ['lead', 'content_type', 'size_bytes', 'created_by', 'created_at']

    def get_course_name(self, obj):
        enquiry = obj.enquiry
        if enquiry is None:
            return None
        return enquiry.label or None

    def validate_file(self, file):
        from apps.lead import voice_notes

        if voice_notes.audio_type(file) is None:
            raise ValidationError('Only a sound recording can be saved.')
        if file.size > voice_notes.MAX_BYTES:
            raise ValidationError('The recording is too large (10 MB at most).')
        if file.size == 0:
            raise ValidationError('The recording is empty.')
        return file

    def validate_duration_seconds(self, value):
        from apps.lead.voice_notes import MAX_SECONDS

        if value > MAX_SECONDS:
            raise ValidationError('A voice note can be 10 minutes at most.')
        return value

    def validate_enquiry(self, enquiry):
        lead_pk = self.context.get('lead_pk')
        if enquiry is not None and lead_pk is not None and enquiry.lead_id != int(lead_pk):
            raise ValidationError('This enquiry belongs to another lead.')
        return enquiry


class CallRecordingSerializer(serializers.Serializer):
    """Upload a logged call's recording: multipart `file` (audio), optional `duration_seconds`."""

    file = serializers.FileField()
    duration_seconds = serializers.IntegerField(required=False, min_value=0, default=0)

    def validate_file(self, file):
        from apps.lead import voice_notes

        if voice_notes.audio_type(file) is None:
            raise ValidationError('Only a sound recording can be saved (mp3, m4a, wav, ogg, aac or webm).')
        if file.size > voice_notes.CALL_MAX_BYTES:
            raise ValidationError('The recording is too large (25 MB at most).')
        if file.size == 0:
            raise ValidationError('The recording is empty.')
        return file


class GlobalFollowUpSerializer(RemarksMixin, serializers.ModelSerializer):
    lead_name = serializers.CharField(source='lead.display_name', read_only=True)
    # The name as saved (blank when there is none) and the username, apart.
    lead_full_name = serializers.CharField(source='lead.full_name', read_only=True, default='')
    lead_username = serializers.CharField(source='lead.username', read_only=True, default=None)
    lead_phone = serializers.CharField(source='lead.phone', read_only=True)
    assigned_to_name = serializers.CharField(source='assigned_to.name', read_only=True)
    enrollment_course_name = serializers.CharField(
        source='enrollment.course.name', read_only=True, default=None,
    )
    lead_course_name = serializers.CharField(
        source='lead.primary_course.name', read_only=True, default=None,
    )
    lead_source_name = serializers.CharField(source='lead.source.name', read_only=True, default=None)
    lead_origin = serializers.SerializerMethodField()
    # For Complete: what the lead can still become, its status and course.
    lead_is_converted = serializers.BooleanField(source='lead.is_converted', read_only=True)
    lead_status = serializers.IntegerField(source='lead.status_id', read_only=True, default=None)
    lead_course = serializers.IntegerField(source='lead.primary_course_id', read_only=True, default=None)
    due = serializers.SerializerMethodField()
    cancelled_by_name = serializers.CharField(source='cancelled_by.name', read_only=True, default=None)

    class Meta:
        model = FollowUp
        fields = [
            'id', 'lead', 'lead_name', 'lead_full_name', 'lead_username', 'lead_phone', 'phone',
            'lead_course_name', 'lead_source_name', 'lead_origin',
            'lead_is_converted', 'lead_status', 'lead_course',
            'assigned_to', 'assigned_to_name',
            'scheduled_at', 'due', 'purpose', 'status',
            'enrollment', 'enrollment_course_name',
            # Missed and moved on (apps/lead/missed.py): how many times, and the day it was first due.
            'missed_count', 'missed_since',
            # Cancelled: why, by whom, when (apps/lead/followup_cancel.py).
            'cancel_reason', 'cancelled_by', 'cancelled_by_name', 'cancelled_at',
        ]
        read_only_fields = fields

    def get_lead_origin(self, obj):
        return lead_origin(obj.lead)

    def get_due(self, obj):
        """'overdue', 'today' or 'upcoming', by Nepal days."""
        from apps.lead.filters import due_bucket, nepal_today_bounds

        if not hasattr(self, '_today'):
            self._today = nepal_today_bounds()
        return due_bucket(obj.scheduled_at, self._today)


class GlobalEnrollmentSerializer(serializers.ModelSerializer):
    lead_name = serializers.CharField(source='lead.display_name', read_only=True)
    student_name = serializers.CharField(source='student.full_name', read_only=True)
    course_name = serializers.CharField(source='course.name', read_only=True)
    batch_name = serializers.CharField(source='batch.name', read_only=True)
    current_batch_name = serializers.CharField(source='current_batch.name', read_only=True)
    sold_by_name = serializers.CharField(source='sold_by.name', read_only=True, default=None)
    total_paid = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    remaining_amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    is_full_paid = serializers.BooleanField(read_only=True)
    seat_state = serializers.SerializerMethodField()
    paused_on = serializers.SerializerMethodField()
    paused_from_name = serializers.SerializerMethodField()

    class Meta:
        model = Enrollment
        fields = [
            'id', 'lead', 'lead_name',
            'student', 'student_name',
            'course', 'course_name',
            'batch', 'batch_name', 'current_batch', 'current_batch_name',
            'seat_state', 'paused_on', 'paused_from_name',
            'status', 'enrollment_date', 'confirmed_at',
            'sold_by', 'sold_by_name',
            'listed_fee', 'agreed_amount',
            'total_paid', 'remaining_amount', 'is_full_paid',
            'created_at',
        ]
        read_only_fields = fields


    # These read the seat annotations from services.with_seat().
    def get_seat_state(self, obj):
        from apps.lead.services import annotated_seat_state

        return annotated_seat_state(obj)

    def get_paused_on(self, obj):
        paused = self.get_seat_state(obj) == 'paused' and obj.seat_on
        return obj.seat_on.isoformat() if paused else None

    def get_paused_from_name(self, obj):
        return obj.seat_from_name if self.get_seat_state(obj) == 'paused' else None


class GlobalPaymentSerializer(PaymentChangeFields, serializers.ModelSerializer):
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    lead_name = serializers.CharField(source='enrollment.lead.display_name', read_only=True)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    received_by_name = serializers.CharField(source='received_by.name', read_only=True)
    receipt_number = serializers.SerializerMethodField()

    def get_receipt_number(self, payment):
        return active_receipt_number(payment)

    class Meta:
        model = Payment
        fields = [
            'id', 'enrollment',
            'lead', 'lead_name',
            'course_name',
            'amount', 'payment_date',
            'account', 'account_name', 'payment_method', 'transaction_reference', 'notes',
            'status', 'void_reason', 'voided_at',
            'received_by', 'received_by_name',
            'receipt_number', 'pending_change', 'last_correction', 'my_rejected_change',
        ]
        read_only_fields = fields


class NotificationSerializer(serializers.ModelSerializer):
    class Meta:
        model = Notification
        fields = '__all__'
        read_only_fields = ['recipient', 'kind', 'created_at']


class TeamsLicenceSerializer(serializers.ModelSerializer):
    lead = serializers.IntegerField(source='enrollment.lead_id', read_only=True)
    name = serializers.SerializerMethodField()
    student_id = serializers.CharField(source='enrollment.student.student_id', read_only=True, default=None)
    course_name = serializers.CharField(source='enrollment.course.name', read_only=True)
    batch_name = serializers.CharField(
        source='enrollment.current_batch.name', read_only=True, default=None,
    )
    assigned_by_name = serializers.CharField(source='assigned_by.name', read_only=True)
    released_by_name = serializers.CharField(source='released_by.name', read_only=True, default=None)
    state = serializers.SerializerMethodField()
    student_email = serializers.SerializerMethodField()
    has_password = serializers.SerializerMethodField()

    class Meta:
        model = TeamsLicence
        fields = [
            'id', 'enrollment', 'lead', 'name', 'student_id', 'student_email', 'course_name', 'batch_name',
            'teams_account', 'account', 'assigned_by', 'assigned_by_name', 'assigned_at',
            'released_at', 'released_by', 'released_by_name', 'release_reason', 'paused_at',
            'details_sent_at', 'details_sent_to', 'state', 'is_coding', 'has_password',
        ]
        read_only_fields = fields

    def get_name(self, obj):
        e = obj.enrollment
        return e.student.full_name if e.student_id else e.lead.display_name

    def get_student_email(self, obj):
        e = obj.enrollment
        return (e.student.email if e.student_id else None) or e.lead.email or ''

    def get_has_password(self, obj):
        return bool(obj.password_encrypted)

    def get_state(self, obj):
        from apps.lead.teams import STATE_LABELS, licence_state

        if not obj.is_open:
            return None
        state, reason = licence_state(obj)
        return {'state': state, 'label': STATE_LABELS[state], 'reason': reason}


class GiveLicenceSerializer(serializers.Serializer):
    enrollment = serializers.PrimaryKeyRelatedField(queryset=Enrollment.objects.all())
    # A ready account, or a Teams email typed in (added to the accounts if new).
    teams_account = serializers.PrimaryKeyRelatedField(queryset=TeamsAccount.objects.all(), required=False)
    account_email = serializers.EmailField(required=False)
    # Kept encrypted on the licence; sent to the student when send_details is on.
    password = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, max_length=256)
    # Left out: as the course is ticked.
    is_coding = serializers.BooleanField(required=False, allow_null=True, default=None)
    send_details = serializers.BooleanField(default=False)

    def validate(self, attrs):
        if not attrs.get('teams_account') and not attrs.get('account_email'):
            raise serializers.ValidationError({'account_email': 'Enter the Teams email.'})
        if attrs['send_details'] and not attrs.get('password', '').strip():
            raise serializers.ValidationError({'password': 'Enter the Teams password.'})
        return attrs


class TeamsWelcomeSerializer(serializers.Serializer):
    """The welcome email without Teams: for a student whose access waits for payment."""
    enrollment = serializers.PrimaryKeyRelatedField(queryset=Enrollment.objects.all())
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class SendTeamsDetailsSerializer(serializers.Serializer):
    # Left out: the saved password.
    password = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, max_length=256)


class EditLicenceSerializer(serializers.Serializer):
    account_email = serializers.EmailField(required=False)
    # Blank keeps the saved password.
    password = serializers.CharField(required=False, allow_blank=True, trim_whitespace=False, max_length=256)
    is_coding = serializers.BooleanField(required=False, allow_null=True, default=None)


class AddTeamsAccountsSerializer(serializers.Serializer):
    emails = serializers.ListField(child=serializers.EmailField(), allow_empty=False, max_length=500)


class PhoneMatchEnquirySerializer(serializers.ModelSerializer):
    course_name = serializers.SerializerMethodField()
    stage_display = serializers.CharField(source='get_stage_display', read_only=True)

    class Meta:
        model = LeadCourseInterest
        fields = ['id', 'course', 'course_name', 'stage', 'stage_display']

    def get_course_name(self, obj):
        return obj.label or None


class PhoneMatchSerializer(serializers.ModelSerializer):
    """A lead found by phone number."""

    counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True, default=None)
    status_name = serializers.CharField(source='status.name', read_only=True, default=None)
    enquiries = PhoneMatchEnquirySerializer(source='course_interests', many=True, read_only=True)
    state = serializers.SerializerMethodField()

    class Meta:
        model = Lead
        # The form's own fields too: the New lead form offers to put what was typed on this lead.
        fields = [
            'id', 'reference_number', 'full_name', 'username', 'phone', 'secondary_phone', 'email',
            'address', 'landmark', 'heard_from', 'visited_office',
            'assigned_counselor', 'counselor_name', 'status_name', 'is_converted',
            'is_archived', 'state', 'created_at', 'enquiries',
        ]
        read_only_fields = fields

    def get_state(self, obj):
        """Where the lead is: student, archived, dead, not_interested, next_batch, ledger, new or responded."""
        from apps.lead.ledger import on_ledger

        from apps.lead.students import is_student

        if is_student(obj):
            return 'student'
        if obj.is_archived:
            return 'archived'
        if obj.dead_at is not None:
            return 'dead'
        if obj.parked_as:
            return obj.parked_as
        if on_ledger(obj):
            return 'ledger'
        return 'responded' if obj.responded_at else 'new'



# Emails to leads -------------------------------------------------------------


def _check_email_text(attrs):
    """Subject and body: the body cleaned, not empty, and only known variables."""
    from apps.lead import lead_mail

    errors = {}
    if 'subject' in attrs:
        attrs['subject'] = ' '.join(attrs['subject'].split())
        if not attrs['subject']:
            errors['subject'] = ['Write a subject.']
    if 'body' in attrs:
        if len(attrs['body']) > lead_mail.MAX_BODY:
            errors['body'] = ['This email is too long.']
        else:
            attrs['body'] = lead_mail.clean_html(attrs['body'])
            if lead_mail.is_blank(attrs['body']):
                errors['body'] = ['Write the email.']
    for field in ('subject', 'body'):
        unknown = lead_mail.unknown_keys(attrs.get(field, ''))
        if unknown and field not in errors:
            errors[field] = ['Unknown variable: ' + ', '.join('{{%s}}' % k for k in unknown)]
    if errors:
        raise ValidationError(errors)
    return attrs


class EmailTemplateSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)
    updated_by_name = serializers.CharField(source='updated_by.name', read_only=True, default=None)

    class Meta:
        model = EmailTemplate
        fields = [
            'id', 'name', 'subject', 'body', 'use_count', 'last_used_at',
            'created_by_name', 'updated_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['use_count', 'last_used_at', 'created_at', 'updated_at']

    def validate_name(self, value):
        value = ' '.join(value.split())
        taken = EmailTemplate.objects.filter(name__iexact=value)
        if self.instance is not None:
            taken = taken.exclude(pk=self.instance.pk)
        if taken.exists():
            raise ValidationError('A template with this name already exists.')
        return value

    def validate(self, attrs):
        return _check_email_text(attrs)


class EmailTextSerializer(serializers.Serializer):
    """Subject and body of an email being written."""

    subject = serializers.CharField(max_length=255, allow_blank=True, trim_whitespace=False)
    body = serializers.CharField(allow_blank=True, trim_whitespace=False)
    template = serializers.PrimaryKeyRelatedField(
        queryset=EmailTemplate.objects.all(), required=False, allow_null=True,
    )

    def validate(self, attrs):
        return _check_email_text(attrs)


class EmailPreviewSerializer(serializers.Serializer):
    """A preview: needs no subject or body yet, and may name a lead."""

    subject = serializers.CharField(max_length=255, allow_blank=True, required=False, default='')
    body = serializers.CharField(allow_blank=True, required=False, default='')
    lead = serializers.IntegerField(required=False, allow_null=True)


class SendEmailSerializer(EmailTextSerializer):
    to = serializers.EmailField(required=False, allow_blank=True)


def typed_in(attrs, field, read, limit, *, what, one, dry_run):
    """Read the addresses or numbers typed in `field` (comma separated text, or a
    list) with read(); the bad ones refuse a real send and are listed by a dry run."""
    raw = attrs.get(field) or ''
    if not isinstance(raw, (str, list)):
        raise ValidationError({field: ['Type them separated by commas.']})
    good, bad = read(raw)
    if len(good) > limit:
        raise ValidationError({field: [f'At most {limit} extra {what} at a time.']})
    if bad and not dry_run:
        raise ValidationError({field: [f'Not a valid {one}: {", ".join(bad)}.']})
    attrs[field], attrs[f'{field}_invalid'] = good, bad
    return attrs


class BulkEmailSerializer(EmailTextSerializer):
    """Who gets the email: lead ids, and/or (from the student lists, requirement 15)
    student ids or enrollment ids, which mean their leads. At most 200 people in all.
    extra_emails: addresses typed in besides them ("a@x.com, b@y.com", or a list)."""

    leads = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    students = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    enrollments = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    extra_emails = serializers.JSONField(required=False, default='')
    dry_run = serializers.BooleanField(required=False, default=False)

    def validate_leads(self, value):
        from apps.lead.lead_mail import BULK_LIMIT

        value = list(dict.fromkeys(value))
        if len(value) > BULK_LIMIT:
            raise ValidationError(f'Pick at most {BULK_LIMIT} leads at a time.')
        return value

    def validate(self, attrs):
        from apps.lead.lead_mail import BULK_LIMIT, EXTRA_LIMIT, people_to_leads, read_emails

        typed_in(attrs, 'extra_emails', read_emails, EXTRA_LIMIT, what='email addresses', one='email address',
                 dry_run=attrs.get('dry_run'))
        if not (attrs['leads'] or attrs['students'] or attrs['enrollments'] or attrs['extra_emails']):
            raise ValidationError({'leads': 'Pick at least one person, or type an email address.'})
        attrs['leads'], attrs['no_lead'] = people_to_leads(attrs['leads'], attrs['students'], attrs['enrollments'])
        if len(attrs['leads']) > BULK_LIMIT:
            raise ValidationError({'leads': f'Pick at most {BULK_LIMIT} people at a time.'})
        # A check runs while the email is still being written.
        if attrs.get('dry_run'):
            return attrs
        return super().validate(attrs)


class SentEmailSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    subject = serializers.CharField()
    to_email = serializers.CharField()
    reply_to = serializers.CharField()
    status = serializers.CharField()
    status_display = serializers.CharField(source='get_status_display')
    error = serializers.CharField()
    created_at = serializers.DateTimeField()
    sent_at = serializers.DateTimeField()
    by = serializers.CharField(source='created_by.name', default=None)
    body_html = serializers.CharField()
