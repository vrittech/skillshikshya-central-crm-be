from decimal import Decimal

from rest_framework import serializers

from apps.course.models import BatchShift, Course, CourseBatch
from apps.lead.models import Lead, PaymentAccount
from apps.otj import services
from apps.otj.models import OtjBatch, OtjMember, OtjPayment, OtjPaymentLine, Partner


class PartnerSerializer(serializers.ModelSerializer):
    created_by_name = serializers.CharField(source='created_by.name', read_only=True, default=None)
    batches_count = serializers.SerializerMethodField()
    # Money over all its batches: {"members", "fee", "paid", "due"}.
    totals = serializers.SerializerMethodField()

    class Meta:
        model = Partner
        fields = [
            'id', 'name', 'kind', 'address', 'phone', 'email', 'contact_person', 'contact_phone', 'notes',
            'is_active', 'batches_count', 'totals', 'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['created_by', 'created_at', 'updated_at']

    def get_batches_count(self, obj):
        return obj.batches.count()

    def get_totals(self, obj):
        return services.totals_json(services.totals(OtjMember.objects.filter(otj_batch__partner=obj)))

    def validate_name(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('Enter a name.')
        same = Partner.objects.filter(name__iexact=value)
        if self.instance:
            same = same.exclude(pk=self.instance.pk)
        if same.exists():
            raise serializers.ValidationError('A partner with this name already exists.')
        return value


class OtjBatchSerializer(serializers.ModelSerializer):
    partner = serializers.PrimaryKeyRelatedField(queryset=Partner.objects.all())
    partner_name = serializers.CharField(source='partner.name', read_only=True)
    totals = serializers.SerializerMethodField()
    # Members given a course (with or without a course batch), and those sitting in a course batch.
    assigned_count = serializers.SerializerMethodField()
    seated_count = serializers.SerializerMethodField()

    class Meta:
        model = OtjBatch
        fields = [
            'id', 'partner', 'partner_name', 'name', 'start_date', 'end_date', 'fee_per_student', 'status',
            'completed_at', 'notes', 'totals', 'assigned_count', 'seated_count', 'created_at', 'updated_at',
        ]
        read_only_fields = ['completed_at', 'created_at', 'updated_at']

    def get_totals(self, obj):
        return services.totals_json(services.totals(obj.members.all()))

    def get_assigned_count(self, obj):
        return obj.members.filter(services.HAS_COURSE).count()

    def get_seated_count(self, obj):
        return obj.members.filter(services.HAS_COURSE, enrollment__current_batch__isnull=False).count()

    def validate(self, attrs):
        if attrs.get('fee_per_student') is not None and attrs['fee_per_student'] < 0:
            raise serializers.ValidationError({'fee_per_student': "The fee can't be below 0."})
        start = attrs.get('start_date', getattr(self.instance, 'start_date', None))
        end = attrs.get('end_date', getattr(self.instance, 'end_date', None))
        if start and end and end < start:
            raise serializers.ValidationError({'end_date': 'The end is before the start.'})
        if self.instance is not None and 'partner' in attrs and attrs['partner'] != self.instance.partner:
            raise serializers.ValidationError({'partner': "An OTJ batch can't move to another partner."})
        partner = attrs.get('partner')
        if self.instance is None and partner is not None and not partner.is_active:
            raise serializers.ValidationError({'partner': 'This partner is switched off.'})
        return attrs


class MemberEnrollmentSerializer(serializers.Serializer):
    """The member's OTJ enrollment, when they have one."""

    id = serializers.IntegerField()
    status = serializers.CharField()
    course = serializers.IntegerField(source='course_id')
    course_name = serializers.CharField(source='course.name')
    current_batch = serializers.IntegerField(source='current_batch_id', allow_null=True)
    current_batch_name = serializers.CharField(source='current_batch.name', default=None)


class OtjMemberSerializer(serializers.ModelSerializer):
    otj_batch_name = serializers.CharField(source='otj_batch.name', read_only=True)
    partner = serializers.IntegerField(source='otj_batch.partner_id', read_only=True)
    partner_name = serializers.CharField(source='otj_batch.partner.name', read_only=True)
    name = serializers.CharField(source='lead.display_name', read_only=True)
    phone = serializers.CharField(source='lead.phone', read_only=True, default=None)
    email = serializers.CharField(source='lead.email', read_only=True, default=None)
    reference_number = serializers.CharField(source='lead.reference_number', read_only=True)
    is_student = serializers.BooleanField(source='lead.is_converted', read_only=True)
    paid = serializers.SerializerMethodField()
    due = serializers.SerializerMethodField()
    enrollment = serializers.SerializerMethodField()

    class Meta:
        model = OtjMember
        fields = [
            'id', 'otj_batch', 'otj_batch_name', 'partner', 'partner_name', 'lead', 'name', 'phone', 'email',
            'reference_number', 'is_student', 'fee', 'paid', 'due', 'enrollment', 'notes', 'created_at',
        ]
        read_only_fields = ['otj_batch', 'lead', 'created_at']

    def _paid(self, obj):
        paid = getattr(obj, 'paid', None)
        return paid if paid is not None else services.member_paid(obj)

    def get_paid(self, obj):
        return str(self._paid(obj))

    def get_due(self, obj):
        return str(obj.fee - self._paid(obj))

    def get_enrollment(self, obj):
        e = obj.enrollment
        if e is None or not services._live(e):
            return None
        return MemberEnrollmentSerializer(e).data

    def validate_fee(self, value):
        if value < 0:
            raise serializers.ValidationError("The fee can't be below 0.")
        return value


class AddMemberSerializer(serializers.Serializer):
    """Add one: an existing lead, or a name and phone (the lead with that phone is used, else a new one)."""

    lead = serializers.PrimaryKeyRelatedField(queryset=Lead.objects.filter(is_deleted=False), required=False)
    full_name = serializers.CharField(required=False, allow_blank=True)
    phone = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    course = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), required=False, allow_null=True)
    fee = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0'), required=False)
    notes = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get('lead') and not (attrs.get('full_name', '').strip() and attrs.get('phone', '').strip()):
            raise serializers.ValidationError('Pick a lead, or give a name and a phone number.')
        return attrs


class RowSerializer(serializers.Serializer):
    full_name = serializers.CharField(allow_blank=True)
    phone = serializers.CharField(allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)


class AddManySerializer(serializers.Serializer):
    rows = RowSerializer(many=True)
    course = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), required=False, allow_null=True)
    fee = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0'), required=False)


class AssignSerializer(serializers.Serializer):
    """A course, and optionally one of its batches. The course can be left out when a batch is given."""

    course = serializers.PrimaryKeyRelatedField(queryset=Course.objects.all(), required=False, allow_null=True)
    course_batch = serializers.PrimaryKeyRelatedField(
        queryset=CourseBatch.objects.all(), required=False, allow_null=True,
    )
    shift = serializers.PrimaryKeyRelatedField(queryset=BatchShift.objects.all(), required=False, allow_null=True)
    reason = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        course, batch = attrs.get('course'), attrs.get('course_batch')
        if course is None and batch is None:
            raise serializers.ValidationError({'course': 'Pick a course.'})
        if course is not None and batch is not None and batch.course_id != course.pk:
            raise serializers.ValidationError({'course_batch': f'{batch.name} is not a batch of {course.name}.'})
        if batch is None and attrs.get('shift') is not None:
            raise serializers.ValidationError({'shift': 'Pick a batch to pick its shift.'})
        attrs['course'] = course or batch.course
        return attrs


class MembersSerializer(serializers.Serializer):
    """Bulk actions on ticked members of one OTJ batch."""

    members = serializers.ListField(child=serializers.IntegerField(), allow_empty=False)

    def validate_members(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError('A student is in the list twice.')
        return value


class AssignManySerializer(MembersSerializer, AssignSerializer):
    pass


class UnassignManySerializer(MembersSerializer):
    reason = serializers.CharField()


class ReasonSerializer(serializers.Serializer):
    reason = serializers.CharField()


class PaymentLineSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source='member.lead.display_name', read_only=True)
    otj_batch = serializers.IntegerField(source='member.otj_batch_id', read_only=True)

    class Meta:
        model = OtjPaymentLine
        fields = ['id', 'member', 'name', 'otj_batch', 'amount']


class OtjPaymentSerializer(serializers.ModelSerializer):
    partner_name = serializers.CharField(source='partner.name', read_only=True)
    otj_batch_name = serializers.CharField(source='otj_batch.name', read_only=True, default=None)
    account_name = serializers.CharField(source='account.name', read_only=True, default=None)
    received_by_name = serializers.CharField(source='received_by.name', read_only=True)
    voided_by_name = serializers.CharField(source='voided_by.name', read_only=True, default=None)
    lines = PaymentLineSerializer(many=True, read_only=True)

    class Meta:
        model = OtjPayment
        fields = [
            'id', 'partner', 'partner_name', 'otj_batch', 'otj_batch_name', 'amount', 'payment_date', 'account',
            'account_name', 'reference', 'note', 'received_by', 'received_by_name', 'created_at', 'voided_at',
            'voided_by', 'voided_by_name', 'void_reason', 'lines',
        ]
        read_only_fields = fields


class LineInSerializer(serializers.Serializer):
    member = serializers.PrimaryKeyRelatedField(queryset=OtjMember.objects.all())
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal('0.01'))


class RecordPaymentSerializer(serializers.Serializer):
    """A partner payment: lines per member, or pay_full_due for every member of an OTJ batch that still owes."""

    partner = serializers.PrimaryKeyRelatedField(queryset=Partner.objects.all())
    lines = LineInSerializer(many=True, required=False)
    otj_batch = serializers.PrimaryKeyRelatedField(queryset=OtjBatch.objects.all(), required=False)
    pay_full_due = serializers.BooleanField(required=False, default=False)
    payment_date = serializers.DateField(required=False)
    account = serializers.PrimaryKeyRelatedField(
        queryset=PaymentAccount.objects.filter(is_active=True), required=False, allow_null=True,
    )
    reference = serializers.CharField(required=False, allow_blank=True)
    note = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        if attrs.get('pay_full_due'):
            batch = attrs.get('otj_batch')
            if batch is None:
                raise serializers.ValidationError({'otj_batch': 'Pick the OTJ batch to pay in full.'})
            if batch.partner_id != attrs['partner'].pk:
                raise serializers.ValidationError({'otj_batch': 'This OTJ batch is of another partner.'})
            attrs['lines'] = [
                {'member': m, 'amount': m.fee - m.paid}
                for m in services.with_paid(batch.members.all()) if m.fee - m.paid > 0
            ]
            if not attrs['lines']:
                raise serializers.ValidationError({'otj_batch': 'Nothing is left to pay in this OTJ batch.'})
        elif not attrs.get('lines'):
            raise serializers.ValidationError({'lines': 'Add at least one student to pay for.'})
        return attrs
