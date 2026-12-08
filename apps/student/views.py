import csv

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404

from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from django_filters.rest_framework import DjangoFilterBackend

from apps.global_config.search import SearchFilter
from apps.student.models import Student, StudentDocument, Attendance
from apps.student.serializers import (
    StudentSerializer, StudentListSerializer, StudentDocumentSerializer, AttendanceSerializer,
)
from apps.student.filters import StudentFilter, StudentDocumentFilter, AttendanceFilter
from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import IsStaffOrHasPermission, ReadRights


class StudentViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = 'student.view_student'
    read_perms = {
        'attendance_profile': 'student.view_attendance',
    }
    queryset = Student.objects.select_related(
        'source', 'assigned_counselor', 'created_by', 'updated_by',
    )
    pagination_class = CustomPagination
    filterset_class = StudentFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = [
        'student_id', 'full_name', 'phone', 'email',
        'guardian_name', 'guardian_phone', 'notes',
    ]
    ordering_fields = [
        'id', 'student_id', 'full_name', 'status',
        'enrolled_at', 'created_at', 'updated_at',
    ]
    ordering = ['-created_at']

    def get_serializer_class(self):
        if self.action == 'list':
            return StudentListSerializer
        return StudentSerializer

    @action(detail=True, methods=['get'])
    def attendance_profile(self, request, pk=None):
        student = self.get_object()
        course_id = request.query_params.get('course')
        profile = student.get_attendance_profile(course=course_id)

        recent = Attendance.objects.filter(student=student)
        if course_id:
            recent = recent.filter(course_id=course_id)
        recent = recent.select_related('course', 'marked_by').order_by('-date')[:20]

        profile['recent_records'] = AttendanceSerializer(recent, many=True).data
        return Response(profile)

    def perform_create(self, serializer):
        # A lead becomes a student only through Confirm enrollment, which also
        # links the enrollment and makes the fee invoice.
        if serializer.validated_data.get('lead'):
            raise ValidationError({
                'lead': 'A lead becomes a student when one of their enrollments is '
                        'confirmed. Use Confirm enrollment on the lead.'
            })
        serializer.save(created_by=self.request.user)

    def perform_update(self, serializer):
        from apps.lead.edit_history import STUDENT_FIELDS, record_edits, snapshot
        from apps.lead.models import LeadChange

        before = snapshot(serializer.instance, STUDENT_FIELDS)
        student = serializer.save(updated_by=self.request.user)
        # The history lives on the lead, where the student came from.
        if student.lead_id:
            record_edits(
                student.lead, before, snapshot(student, STUDENT_FIELDS),
                fields=STUDENT_FIELDS, user=self.request.user, kind=LeadChange.Field.STUDENT_EDIT,
            )

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]

    @action(detail=False, methods=['get'])
    def export_csv(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="students.csv"'
        writer = csv.writer(response)
        writer.writerow([
            'Student ID', 'Full Name', 'Phone', 'Email', 'Gender',
            'Status', 'Enrolled At', 'Source',
            'Guardian Name', 'Guardian Phone', 'City', 'State',
            'Created At', 'Updated At',
        ])
        for s in queryset.iterator(chunk_size=500):
            writer.writerow([
                s.student_id, s.full_name, s.phone, s.email,
                s.get_gender_display() if s.gender else '',
                s.get_status_display(),
                s.enrolled_at,
                s.source.name if s.source else '',
                s.guardian_name, s.guardian_phone,
                s.city, s.state,
                s.created_at, s.updated_at,
            ])
        return response


def visible_student(request, pk):
    """The student, or 404."""
    return get_object_or_404(Student, pk=pk)


class StudentDocumentViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = 'student.view_studentdocument'
    serializer_class = StudentDocumentSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_class = StudentDocumentFilter
    ordering_fields = ['uploaded_at']
    ordering = ['-uploaded_at']

    def get_queryset(self):
        return StudentDocument.objects.filter(student_id=self.kwargs['student_pk']).select_related('uploaded_by')

    def perform_create(self, serializer):
        student = visible_student(self.request, self.kwargs['student_pk'])
        serializer.save(student=student, uploaded_by=self.request.user)

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]


class AttendanceViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = 'student.view_attendance'
    queryset = Attendance.objects.all()
    serializer_class = AttendanceSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_class = AttendanceFilter
    ordering_fields = ['date', 'created_at']
    ordering = ['-date']

    def get_queryset(self):
        qs = Attendance.objects.select_related('course', 'marked_by')
        if 'student_pk' in self.kwargs:
            qs = qs.filter(student_id=self.kwargs['student_pk'])
        return qs

    # A mark added, changed or removed here keeps the batch register's rules:
    # the student sits in a batch of the course, and that batch is open and
    # takes marks on the day (apps/course/closing.py, check_one_mark). A saved
    # mark with no course belongs to no batch, so only its new values are checked.

    @staticmethod
    def _check(student_id, course, day):
        from apps.course.closing import check_one_mark

        check_one_mark(student_id, course.pk if course else None, day)

    def _check_saved(self, mark):
        if mark.course_id is not None:
            self._check(mark.student_id, mark.course, mark.date)

    def perform_create(self, serializer):
        if 'student_pk' not in self.kwargs:
            raise ValidationError({'student': ['This field is required.']})
        student = visible_student(self.request, self.kwargs['student_pk'])
        data = serializer.validated_data
        with transaction.atomic():
            self._check(student.pk, data.get('course'), data['date'])
            serializer.save(marked_by=self.request.user, student=student)

    def perform_update(self, serializer):
        mark = serializer.instance
        data = serializer.validated_data
        with transaction.atomic():
            self._check_saved(mark)
            self._check(mark.student_id, data.get('course', mark.course), data.get('date', mark.date))
            serializer.save()

    def perform_destroy(self, instance):
        with transaction.atomic():
            self._check_saved(instance)
            instance.delete()

    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]
