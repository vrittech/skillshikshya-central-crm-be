import csv

from django.db import transaction
from django.http import HttpResponse

from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from django_filters.rest_framework import DjangoFilterBackend

from apps.global_config.search import SearchFilter
from apps.account.models import User
from apps.account.filters import UserFilter
from apps.account.serializers.user_serializer import (
    AskEmailChangeSerializer, EmailChangeRequestSerializer, UserMiniSerializer, UserSerializer,
)
from apps.account.tasks import send_invite_email_task
from apps.global_config.pagination import CustomPagination
from apps.account.super_admin import rights_beyond
from apps.global_config.permissions import IsStaffOrHasPermission, OPEN, ReadRights, can, needs, needs_any


class UserViewSet(ReadRights, viewsets.ModelViewSet):
    read_perm = OPEN
    read_perms = {
        'export_csv': 'account.view_user',
    }
    # POST {id}/change-email/ changes the sign-in email (an administrator) or
    # asks for it (others with user rights): apps.account.email_change.
    queryset = User.objects.all()
    serializer_class = UserSerializer
    pagination_class = CustomPagination
    # POST only for resend-invite: users are added through /api/auth/register/.
    http_method_names = ['get', 'post', 'put', 'patch', 'delete', 'head', 'options']
    filterset_class = UserFilter
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['name', 'email', 'designation', 'phone']
    ordering_fields = ['id', 'name', 'email', 'is_active', 'is_staff']
    ordering = ['id']

    def create(self, request, *args, **kwargs):
        raise MethodNotAllowed('POST')

    def get_queryset(self):
        user = self.request.user
        if can(user, 'account.view_user'):
            return User.objects.all()
        return User.objects.filter(id=user.id)

    def perform_destroy(self, instance):
        # The same rules as changing the user (UserSerializer._check_rights).
        actor = self.request.user
        if instance.pk == actor.pk:
            raise PermissionDenied('You can’t delete yourself.')
        if instance.is_superuser and not actor.is_superuser:
            raise PermissionDenied('Only the super admin can delete the super admin.')
        if rights_beyond(actor, instance):
            raise PermissionDenied(f'You can’t delete {instance.name}: they have rights you don’t have.')
        instance.delete()

    def get_permissions(self):
        if self.action in ['update', 'partial_update', 'destroy', 'resend_invite']:
            permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
        elif self.action == 'change_email':
            permission_classes = [
                IsAuthenticated, needs_any('account.change_user', 'account.approve_emailchangerequest'),
            ]
        else:
            permission_classes = [IsAuthenticated]
        return [p() for p in permission_classes]

    @action(detail=True, methods=['post'], url_path='resend-invite')
    def resend_invite(self, request, pk=None):
        """Email a new invite link to someone who hasn't accepted theirs yet."""
        target = self.get_object()
        actor = request.user
        if rights_beyond(actor, target):
            raise PermissionDenied(f'You can’t invite {target.name}: they have rights you don’t have.')
        if target.email_verified:
            return Response({'detail': f'{target.name} has already confirmed their email.'}, status=400)
        transaction.on_commit(lambda: send_invite_email_task.delay(target.pk, actor.name))
        return Response({'detail': f'Invite sent to {target.email}.'})

    @action(detail=True, methods=['post'], url_path='change-email')
    def change_email(self, request, pk=None):
        from apps.account.email_change import ask

        body = AskEmailChangeSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        change = ask(self.get_object(), actor=request.user, **body.validated_data)
        return Response(EmailChangeRequestSerializer(change).data, status=201)

    @action(detail=False, methods=['get'])
    def me(self, request):
        """The signed-in user with their current permissions, including those from groups."""
        return Response(UserMiniSerializer(request.user).data)

    @action(detail=False, methods=['get'])
    def export_csv(self, request):
        users = self.filter_queryset(self.get_queryset()).prefetch_related('groups')
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = 'attachment; filename="users.csv"'

        writer = csv.writer(response)
        writer.writerow([
            'ID', 'Name', 'Email', 'Designation', 'Phone',
            'Is Active', 'Super Admin', 'Roles',
            'Daily Call Target (min)', 'Monthly Enrollment Target',
            'Shift Start', 'Shift End',
            'Work Sun', 'Work Mon', 'Work Tue', 'Work Wed',
            'Work Thu', 'Work Fri', 'Work Sat',
            'Exclude From Calls', 'Exclude From Enrollment',
        ])

        for user in users:
            writer.writerow([
                user.id,
                user.name,
                user.email,
                user.designation or '',
                user.phone or '',
                'Yes' if user.is_active else 'No',
                'Yes' if user.is_superuser else 'No',
                ', '.join(sorted(g.name for g in user.groups.all())),
                user.daily_call_target_min or '',
                user.monthly_enrollment_target or '',
                user.shift_start.strftime('%H:%M') if user.shift_start else '',
                user.shift_end.strftime('%H:%M') if user.shift_end else '',
                'Yes' if user.work_sun else 'No',
                'Yes' if user.work_mon else 'No',
                'Yes' if user.work_tue else 'No',
                'Yes' if user.work_wed else 'No',
                'Yes' if user.work_thu else 'No',
                'Yes' if user.work_fri else 'No',
                'Yes' if user.work_sat else 'No',
                'Yes' if user.exclude_from_calls else 'No',
                'Yes' if user.exclude_from_enrollment else 'No',
            ])

        return response


class EmailChangeViewSet(ReadRights, viewsets.ReadOnlyModelViewSet):
    """Email changes: GET lists them (?status=pending), POST {id}/approve/ and
    POST {id}/reject/ (with a reason) decide one. Deciding needs
    account.approve_emailchangerequest."""

    read_perm = 'account.view_user'
    serializer_class = EmailChangeRequestSerializer
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['status', 'user']

    def get_queryset(self):
        from apps.account.models import EmailChangeRequest

        return EmailChangeRequest.objects.select_related('user', 'requested_by', 'decided_by')

    def get_permissions(self):
        if self.action in ('approve', 'reject'):
            return [IsAuthenticated(), needs('account.approve_emailchangerequest')()]
        return [IsAuthenticated()]

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        from apps.account.email_change import approve

        change = approve(self.get_object(), actor=request.user)
        return Response(self.get_serializer(change).data)

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        from apps.account.email_change import reject

        change = reject(self.get_object(), reason=request.data.get('reason', ''), actor=request.user)
        return Response(self.get_serializer(change).data)
