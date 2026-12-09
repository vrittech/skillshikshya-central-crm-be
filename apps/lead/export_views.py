"""Settings › Lead exports: the export log of the open workspace. Admins only."""
from rest_framework import serializers, viewsets
from rest_framework.filters import OrderingFilter
from rest_framework.permissions import IsAdminUser
from django_filters.rest_framework import DjangoFilterBackend

from apps.global_config.pagination import CustomPagination
from apps.global_config.permissions import STAFF, ReadRights
from apps.lead.exports import filters_text
from apps.lead.models import LeadExport


class LeadExportSerializer(serializers.ModelSerializer):
    what = serializers.SerializerMethodField()

    class Meta:
        model = LeadExport
        fields = [
            'id', 'exported_by', 'exported_by_name', 'created_at', 'rows', 'file_type', 'scope', 'filters', 'what',
        ]
        read_only_fields = fields

    def get_what(self, obj):
        return filters_text(obj)


class LeadExportViewSet(ReadRights, viewsets.ReadOnlyModelViewSet):
    read_perm = STAFF
    queryset = LeadExport.objects.all()
    serializer_class = LeadExportSerializer
    permission_classes = [IsAdminUser]
    pagination_class = CustomPagination
    filter_backends = [DjangoFilterBackend, OrderingFilter]
    filterset_fields = ['exported_by', 'scope', 'file_type']
    ordering_fields = ['created_at', 'rows']
    ordering = ['-created_at', '-id']
