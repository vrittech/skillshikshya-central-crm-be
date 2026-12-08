from rest_framework import serializers
from apps.student.models import Student, StudentDocument, Attendance
from apps.global_config.permissions import can
from apps.lead.models import Payment


class StudentListSerializer(serializers.ModelSerializer):
    source_name = serializers.CharField(source='source.name', read_only=True)
    assigned_counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)

    class Meta:
        model = Student
        fields = [
            'id', 'student_id', 'full_name', 'phone', 'email',
            'gender', 'status', 'enrolled_at',
            'source_name', 'assigned_counselor_name', 'created_by_name',
            'created_at',
            # The lead they came from: payments are recorded on it.
            'lead',
        ]


class StudentSerializer(serializers.ModelSerializer):
    source_name = serializers.CharField(source='source.name', read_only=True)
    assigned_counselor_name = serializers.CharField(source='assigned_counselor.name', read_only=True)
    created_by_name = serializers.CharField(source='created_by.name', read_only=True)
    updated_by_name = serializers.CharField(source='updated_by.name', read_only=True)
    document_count = serializers.SerializerMethodField()
    total_paid = serializers.SerializerMethodField()
    recent_payments = serializers.SerializerMethodField()
    enrollment_count = serializers.SerializerMethodField()

    class Meta:
        model = Student
        exclude = ['branch']
        read_only_fields = [
            'student_id', 'created_at', 'updated_at',
            'created_by', 'updated_by',
        ]

    def get_document_count(self, obj):
        return obj.documents.count()

    def get_total_paid(self, obj):
        from django.db.models import Sum
        result = Payment.objects.filter(
            enrollment__student=obj,
            status='successful',
        ).aggregate(Sum('amount'))
        return result['amount__sum'] or 0

    def get_recent_payments(self, obj):
        payments = Payment.objects.filter(
            enrollment__student=obj,
        ).select_related('enrollment__course', 'account').order_by('-payment_date')[:5]
        return [{
            'id': p.id,
            'amount': str(p.amount),
            'payment_date': p.payment_date,
            'payment_method': p.payment_method,
            'account_name': p.account_name,
            'status': p.status,
            'course': p.enrollment.course.name if p.enrollment else None,
            'transaction_reference': p.transaction_reference,
        } for p in payments]

    def get_enrollment_count(self, obj):
        return obj.enrollments.count()

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get('request')
        user = request.user if request else None
        if not can(user, 'lead.view_enrollment'):
            data['total_paid'] = None
        if not can(user, 'lead.view_payment'):
            data['recent_payments'] = []
        return data


class StudentDocumentSerializer(serializers.ModelSerializer):
    uploaded_by_name = serializers.CharField(source='uploaded_by.name', read_only=True)

    class Meta:
        model = StudentDocument
        exclude = ['branch']
        read_only_fields = ['student', 'uploaded_by', 'uploaded_at']


class AttendanceSerializer(serializers.ModelSerializer):
    course_name = serializers.CharField(source='course.name', read_only=True)
    marked_by_name = serializers.CharField(source='marked_by.name', read_only=True)
    student_name = serializers.CharField(source='student.full_name', read_only=True)

    class Meta:
        model = Attendance
        fields = '__all__'
        read_only_fields = ['student', 'marked_by', 'created_at']
