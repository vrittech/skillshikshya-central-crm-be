"""OTJ API: partners, their OTJ batches, members and partner payments.

Reads need the model's view right; adds, changes and deletes its add,
change and delete rights (staff hold all). See apps/otj/models.py for the idea.
"""
from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import IsStaffOrHasPermission, ReadRights, needs
from apps.lead.services import ActionRefused
from apps.otj import services
from apps.otj.models import OtjBatch, OtjMember, OtjPayment, Partner
from apps.otj.serializers import (
    AddManySerializer, AddMemberSerializer, AssignManySerializer, AssignSerializer, MembersSerializer,
    OtjBatchSerializer, OtjMemberSerializer, OtjPaymentSerializer, PartnerSerializer, ReasonSerializer,
    RecordPaymentSerializer, UnassignManySerializer,
)


def _search(queryset, request, *fields):
    term = (request.query_params.get('search') or '').strip()
    if not term:
        return queryset
    q = Q()
    for field in fields:
        q |= Q(**{f'{field}__icontains': term})
    return queryset.filter(q)


class PartnerViewSet(ReadRights, viewsets.ModelViewSet):
    """Partners. ?search= (name, contact, phone, email), ?is_active=true|false.

    A partner with OTJ batches can't be deleted: switch it off (is_active false).
    """

    read_perm = 'otj.view_partner'
    serializer_class = PartnerSerializer
    queryset = Partner.objects.all()
    pagination_class = CustomPagination
    permission_classes = [IsAuthenticated, IsStaffOrHasPermission]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = Partner.objects.select_related('created_by')
        active = self.request.query_params.get('is_active')
        if active in ('true', 'false'):
            qs = qs.filter(is_active=active == 'true')
        return _search(qs, self.request, 'name', 'contact_person', 'phone', 'email')

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.batches.exists():
            raise ActionRefused('This partner has OTJ batches, so it stays. Switch it off instead.')
        instance.delete()


class OtjBatchViewSet(ReadRights, viewsets.ModelViewSet):
    """OTJ batches. ?partner=, ?status=, ?search=.

    GET/POST {id}/members/ lists or adds one member; POST {id}/add-many/ adds many.
    Ticked members: POST {id}/assign-many/, {id}/unassign-many/, {id}/remove-many/.
    An OTJ batch with members can't be deleted.
    """

    read_perm = 'otj.view_otjbatch'
    serializer_class = OtjBatchSerializer
    queryset = OtjBatch.objects.all()
    pagination_class = CustomPagination
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = OtjBatch.objects.select_related('partner')
        for name in ('partner', 'status'):
            value = self.request.query_params.get(name)
            if value:
                qs = qs.filter(**{name: value})
        return _search(qs, self.request, 'name', 'partner__name')

    def get_permissions(self):
        if self.action in ('members', 'add_many') and self.request.method == 'POST':
            return [IsAuthenticated(), needs('otj.add_otjmember')()]
        if self.action in ('assign_many', 'unassign_many'):
            return [IsAuthenticated(), needs('otj.change_otjmember')(), needs('lead.change_enrollment')()]
        if self.action == 'remove_many':
            return [IsAuthenticated(), needs('otj.delete_otjmember')()]
        return [IsAuthenticated(), IsStaffOrHasPermission()]

    def read_right(self):
        if self.action == 'members':
            return 'otj.view_otjmember'
        return super().read_right()

    def perform_create(self, serializer):
        serializer.save(created_by=self.request.user)

    def perform_destroy(self, instance):
        if instance.members.exists():
            raise ActionRefused('This OTJ batch has students, so it stays. Close it instead.')
        instance.delete()

    @action(detail=True, methods=['get', 'post'])
    def members(self, request, *args, **kwargs):
        """GET: the batch's members with fee, paid, due and course seat. POST: add one (AddMemberSerializer)."""
        batch = self.get_object()
        if request.method == 'GET':
            members = services.with_paid(batch.members.all()).select_related(
                'lead', 'otj_batch__partner', 'enrollment__course', 'enrollment__current_batch',
            )
            return Response(OtjMemberSerializer(members, many=True).data)
        body = AddMemberSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        member = services.add_member(batch, user=request.user, **body.validated_data)
        data = OtjMemberSerializer(member).data
        data['lead_was_made'] = member.lead_was_made
        return Response(data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='add-many')
    def add_many(self, request, *args, **kwargs):
        """Add many: {"rows": [{"full_name", "phone", "email"}], "fee"?, "course"?}. All or nothing."""
        batch = self.get_object()
        body = AddManySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        members = services.add_many(
            batch, body.validated_data['rows'], user=request.user,
            fee=body.validated_data.get('fee'), course=body.validated_data.get('course'),
        )
        return Response({
            'added': len(members),
            'new_leads': sum(1 for m in members if m.lead_was_made),
            'members': OtjMemberSerializer(members, many=True).data,
        }, status=status.HTTP_201_CREATED)

    def _bulk_result(self, done, skipped, key):
        ids = [m.pk for m in done]
        fresh = services.with_paid(OtjMember.objects.filter(pk__in=ids)).select_related(
            'lead', 'otj_batch__partner', 'enrollment__course', 'enrollment__current_batch',
        )
        by_id = {m.pk: m for m in fresh}
        return Response({
            key: len(done),
            'skipped': [{'member': m.pk, 'name': m.lead.display_name} for m in skipped],
            'members': OtjMemberSerializer([by_id[i] for i in ids], many=True).data,
        })

    @action(detail=True, methods=['post'], url_path='assign-many')
    def assign_many(self, request, *args, **kwargs):
        """Ticked members get a course: {"members": [ids], "course", "course_batch"?, "shift"?, "reason"?}.

        All or nothing; members already there are skipped.
        """
        batch = self.get_object()
        body = AssignManySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        done, skipped = services.assign_many(
            batch, data['members'], data['course'], data.get('course_batch'), user=request.user,
            shift=data.get('shift'), reason=data.get('reason', ''),
        )
        return self._bulk_result(done, skipped, 'assigned')

    @action(detail=True, methods=['post'], url_path='unassign-many')
    def unassign_many(self, request, *args, **kwargs):
        """Ticked members leave their course: {"members": [ids], "reason"}. Members with no course are skipped."""
        batch = self.get_object()
        body = UnassignManySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        done, skipped = services.unassign_many(
            batch, body.validated_data['members'], user=request.user, reason=body.validated_data['reason'],
        )
        return self._bulk_result(done, skipped, 'unassigned')

    @action(detail=True, methods=['post'], url_path='remove-many')
    def remove_many(self, request, *args, **kwargs):
        """Ticked members leave the OTJ batch: {"members": [ids]}. All or nothing."""
        batch = self.get_object()
        body = MembersSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        removed = services.remove_many(batch, body.validated_data['members'], user=request.user)
        return Response({'removed': len(removed)})


class OtjMemberViewSet(ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin,
                       mixins.DestroyModelMixin, viewsets.GenericViewSet):
    """OTJ members across batches. ?otj_batch=, ?partner=, ?lead=, ?search=,
    ?assigned=true|false (has a course), ?seated=true|false (sits in a course batch).

    PATCH changes fee and notes. DELETE takes them out of the batch (not once
    paid for or given a course). POST {id}/assign/ gives them a course (and
    a course batch), POST {id}/unassign/ takes them out of it.
    """

    read_perm = 'otj.view_otjmember'
    serializer_class = OtjMemberSerializer
    queryset = OtjMember.objects.all()
    pagination_class = CustomPagination
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        qs = services.with_paid(OtjMember.objects.select_related(
            'lead', 'otj_batch__partner', 'enrollment__course', 'enrollment__current_batch',
        ))
        params = self.request.query_params
        for name, field in (('otj_batch', 'otj_batch'), ('partner', 'otj_batch__partner'), ('lead', 'lead')):
            if params.get(name):
                qs = qs.filter(**{field: params[name]})
        assigned = params.get('assigned')
        if assigned in ('true', 'false'):
            qs = qs.filter(services.HAS_COURSE) if assigned == 'true' else qs.exclude(services.HAS_COURSE)
        seated = params.get('seated')
        if seated == 'true':
            qs = qs.filter(services.HAS_COURSE, enrollment__current_batch__isnull=False)
        elif seated == 'false':
            qs = qs.exclude(services.HAS_COURSE & Q(enrollment__current_batch__isnull=False))
        return _search(qs, self.request, 'lead__full_name', 'lead__phone', 'lead__email')

    def get_permissions(self):
        if self.action in ('assign', 'unassign'):
            return [IsAuthenticated(), needs('otj.change_otjmember')(), needs('lead.change_enrollment')()]
        return [IsAuthenticated(), IsStaffOrHasPermission()]

    def perform_update(self, serializer):
        fee = serializer.validated_data.get('fee')
        if fee is not None and fee != serializer.instance.fee:
            services.change_fee(serializer.instance, fee, user=self.request.user)
        serializer.save()

    def perform_destroy(self, instance):
        services.remove_member(instance, user=self.request.user)

    def _fresh(self, member):
        return Response(self.get_serializer(self.get_queryset().get(pk=member.pk)).data)

    @action(detail=True, methods=['post'])
    def assign(self, request, *args, **kwargs):
        """Give a course: {"course", "course_batch"?, "shift"?, "reason"?}. See services.assign."""
        member = self.get_object()
        body = AssignSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        services.assign(
            member, data['course'], data.get('course_batch'), user=request.user,
            shift=data.get('shift'), reason=data.get('reason', ''),
        )
        return self._fresh(member)

    @action(detail=True, methods=['post'])
    def unassign(self, request, *args, **kwargs):
        """Take out of the course (and batch), with {"reason"}. Their OTJ enrollment is cancelled."""
        member = self.get_object()
        body = ReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        services.unassign(member, user=request.user, reason=body.validated_data['reason'])
        return self._fresh(member)


class OtjPaymentViewSet(ReadRights, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                        viewsets.GenericViewSet):
    """Partner payments: list, record, void. ?partner=, ?otj_batch=, ?member=, ?voided=true|false.

    Payments are only added. Fix a wrong one with void (reason) and record a new one.
    """

    read_perm = 'otj.view_otjpayment'
    serializer_class = OtjPaymentSerializer
    queryset = OtjPayment.objects.all()
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    ordering_fields = ['payment_date', 'created_at', 'amount']
    ordering = ['-payment_date', '-id']

    def get_queryset(self):
        qs = OtjPayment.objects.select_related(
            'partner', 'otj_batch', 'account', 'received_by', 'voided_by',
        ).prefetch_related('lines__member__lead')
        params = self.request.query_params
        for name, field in (('partner', 'partner'), ('otj_batch', 'otj_batch'), ('member', 'lines__member')):
            if params.get(name):
                qs = qs.filter(**{field: params[name]})
        voided = params.get('voided')
        if voided in ('true', 'false'):
            qs = qs.filter(voided_at__isnull=voided == 'false')
        return qs.distinct()

    def get_permissions(self):
        if self.action == 'void':
            return [IsAuthenticated(), needs('otj.change_otjpayment')()]
        return [IsAuthenticated(), IsStaffOrHasPermission()]

    def create(self, request, *args, **kwargs):
        body = RecordPaymentSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        payment = services.record_payment(
            data['partner'], data['lines'], user=request.user, payment_date=data.get('payment_date'),
            account=data.get('account'), reference=data.get('reference', ''), note=data.get('note', ''),
        )
        return Response(self.get_serializer(self.get_queryset().get(pk=payment.pk)).data, status=201)

    @action(detail=True, methods=['post'])
    def void(self, request, *args, **kwargs):
        body = ReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        payment = services.void_payment(self.get_object(), reason=body.validated_data['reason'], user=request.user)
        return Response(self.get_serializer(self.get_queryset().get(pk=payment.pk)).data)
