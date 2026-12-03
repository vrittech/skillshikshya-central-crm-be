"""Leads someone else gave you that you haven't said "Got it" to (the dashboard banner).

Every workspace you may open is included, so a lead in the other one isn't
missed. A lead stays new until you press "Got it"; reading the notification
doesn't count.
"""
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.global_config.permissions import reads
from apps.lead.models import Lead
from apps.workspace.access import open_workspace_ids

# The banner lists this many; the count covers the rest.
SHOWN = 20


def _mine(user):
    return Lead._base_manager.filter(
        assigned_counselor=user,
        assignment_seen=False,
        is_deleted=False,
        workspace_id__in=open_workspace_ids(user),
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated, reads('lead.view_lead')])
def my_new_leads(request):
    leads = (
        _mine(request.user)
        .select_related('workspace', 'primary_course', 'source')
        .order_by('-assigned_at', '-id')
    )
    return Response({
        'count': leads.count(),
        # "Got it" covers these, so a lead that comes in later stays new.
        'ids': list(leads.values_list('pk', flat=True)[:500]),
        'results': [
            {
                'id': lead.pk,
                'reference_number': lead.reference_number,
                'name': lead.display_name,
                'phone': lead.phone or '',
                'course': lead.primary_course.name if lead.primary_course_id else '',
                'source': lead.source.name if lead.source_id else '',
                'assigned_at': lead.assigned_at,
                'workspace': lead.workspace.slug,
                'workspace_name': lead.workspace.name,
            }
            for lead in leads[:SHOWN]
        ],
    })


class _GotIt(serializers.Serializer):
    ids = serializers.ListField(child=serializers.IntegerField(), allow_empty=False, max_length=500)


@api_view(['POST'])
def got_it(request):
    """Mark these leads as seen. Only leads given to you change."""
    data = _GotIt(data=request.data)
    data.is_valid(raise_exception=True)
    updated = _mine(request.user).filter(pk__in=data.validated_data['ids']).update(assignment_seen=True)
    return Response({'updated': updated})
