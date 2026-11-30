"""Settings › Orbit chat. Admins only.

GET shows the account (never the password), the branch new leads go to, the
switch and the last run. PUT saves the account and branch (a blank password
keeps the saved one); DELETE removes the account and turns the switch off.
The switch (POST on, DELETE off) starts from the moment it is turned on:
contacts made before then are never imported. Check now runs the sync at once.
"""
from dataclasses import replace

from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from apps.lead.intake import website_branch
from apps.orbitchat.client import orbitchat_config, run_test
from apps.orbitchat.models import OrbitChatContact, OrbitChatSettings
from apps.orbitchat.serializers import OrbitChatSettingsSerializer, OrbitChatTestSerializer
from apps.orbitchat.services import run_sync

NEEDS_ACCOUNT = 'Save the Orbit chat email and password first.'


def _person(user):
    return (getattr(user, 'name', '') or getattr(user, 'email', '') or '') if user else ''


def _payload():
    row = OrbitChatSettings.load()
    cfg = orbitchat_config()
    branch = (row.branch if row else None) or website_branch()
    return {
        'source': 'saved' if cfg.ready else 'none',
        'ready': cfg.ready,
        'email': cfg.email,
        'password_set': bool(cfg.password),
        'branch': {'id': branch.id, 'name': branch.name} if branch else None,
        'is_enabled': bool(row and row.is_enabled),
        'sync_from': row.sync_from if row else None,
        'last_run_at': row.last_run_at if row else None,
        'last_error': row.last_error if row else '',
        'leads_made': OrbitChatContact.objects.filter(made_lead=True).count(),
        'updated_at': row.updated_at if row else None,
        'updated_by_name': _person(row.updated_by) if row else '',
    }


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAdminUser])
def orbitchat_settings(request):
    if request.method == 'GET':
        return Response(_payload())

    row = OrbitChatSettings.load() or OrbitChatSettings()
    if request.method == 'DELETE':
        row.email = ''
        row.password = ''
        row.is_enabled = False
        row.last_error = ''
    else:
        serializer = OrbitChatSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        password = data.get('password') or row.password
        if not password:
            return Response({'password': ['Enter the password.']}, status=status.HTTP_400_BAD_REQUEST)
        row.email = data['email'].strip()
        row.password = password
        row.branch = data['branch']
        row.last_error = ''
    row.updated_by = request.user
    row.save()
    return Response(_payload())


@api_view(['POST'])
@permission_classes([IsAdminUser])
def test_orbitchat(request):
    """Sign in with the account as typed (or the saved one) and read the newest contacts."""
    serializer = OrbitChatTestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    current = orbitchat_config()
    cfg = replace(
        current,
        email=(data.get('email') or '').strip() or current.email,
        password=data.get('password') or current.password,
    )
    if not cfg.ready:
        return Response({'detail': 'Enter the email and password.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(run_test(cfg))


@api_view(['POST', 'DELETE'])
@permission_classes([IsAdminUser])
def orbitchat_switch(request):
    """POST turns the sync on from now; DELETE turns it off."""
    row = OrbitChatSettings.load()
    if request.method == 'POST':
        if row is None or not orbitchat_config().ready:
            return Response({'detail': NEEDS_ACCOUNT}, status=status.HTTP_400_BAD_REQUEST)
        if not row.is_enabled:
            row.is_enabled = True
            row.sync_from = timezone.now()
            row.last_error = ''
    elif row is not None:
        row.is_enabled = False
    if row is not None:
        row.updated_by = request.user
        row.save()
    return Response(_payload())


@api_view(['POST'])
@permission_classes([IsAdminUser])
def check_now(request):
    """Run the sync now (contacts from the last 2 days, never before the switch went on)."""
    result = run_sync()
    if result['status'] == 'off':
        return Response({'detail': 'Turn on Orbit chat leads first.'}, status=status.HTTP_400_BAD_REQUEST)
    if result['status'] == 'busy':
        return Response(
            {'detail': 'Orbit chat is being checked right now. Try again in a minute.'},
            status=status.HTTP_409_CONFLICT,
        )
    return Response({'result': result, 'settings': _payload()})
