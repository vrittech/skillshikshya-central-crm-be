"""Settings page: Cloud storage (R2), Email (SMTP), TidyCal, Fonepay, Organisation, Lead exports and
Certificate. Admins only.

GET shows the values in use now (saved on this page, else from .env). Secrets
are never sent back, only whether one is set. PUT saves the whole form; a blank
secret keeps the one in use. The test endpoints use the form as sent, without
saving it, so a change can be tried before it goes live.
"""
import logging
from dataclasses import replace

from django.conf import settings
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from apps.global_config.integrations import (
    email_config, r2_config, run_r2_test, send_test_email,
)
from apps.global_config.fonepay import fonepay_config, return_url
from apps.global_config.models import (
    CertificateSettings, EmailSettings, FonepaySettings, LeadExportSettings, OrganisationSettings, StorageSettings, TidyCalSettings,
)
from apps.global_config.serializers.saved_settings import (
    EmailSettingsSerializer, EmailTestSerializer, FonepaySettingsSerializer, OrganisationSettingsSerializer,
    StorageSettingsSerializer, StorageTestSerializer, TidyCalSettingsSerializer,
)
from apps.global_config.tidycal import (
    TidyCalError, account, run_tidycal_test, teams, tidycal_config, tidycal_delete, tidycal_post,
)

logger = logging.getLogger(__name__)


def _person(user):
    return (getattr(user, 'name', '') or getattr(user, 'email', '') or '') if user else ''


def _saved_meta(model):
    row = model.load()
    if row is None:
        return {'updated_at': None, 'updated_by_name': ''}
    return {'updated_at': row.updated_at, 'updated_by_name': _person(row.updated_by)}


def _storage_payload():
    cfg = r2_config()
    return {
        'source': cfg.source,
        'ready': cfg.ready,
        'account_id': cfg.account_id,
        'access_key_id': cfg.access_key_id,
        'secret_access_key_set': bool(cfg.secret_access_key),
        'bucket_name': cfg.bucket_name,
        'public_url': cfg.public_url,
        **_saved_meta(StorageSettings),
    }


def _email_payload(request):
    cfg = email_config()
    return {
        'source': cfg.source,
        'ready': cfg.ready,
        'host': cfg.host,
        'port': cfg.port,
        'security': cfg.security,
        'username': cfg.username,
        'password_set': bool(cfg.password),
        'from_email': cfg.from_email,
        'shared_from': cfg.shared_from,
        'test_to': request.user.email,
        **_saved_meta(EmailSettings),
    }


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def storage_settings(request):
    if request.method == 'GET':
        return Response(_storage_payload())

    serializer = StorageSettingsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    secret = data.get('secret_access_key') or r2_config().secret_access_key
    if not secret:
        return Response(
            {'secret_access_key': ['Enter the secret access key.']},
            status=status.HTTP_400_BAD_REQUEST,
        )
    row = StorageSettings.load() or StorageSettings()
    row.account_id = data['account_id']
    row.access_key_id = data['access_key_id']
    row.secret_access_key = secret
    row.bucket_name = data['bucket_name']
    row.public_url = data.get('public_url', '')
    row.updated_by = request.user
    row.save()
    return Response(_storage_payload())


@api_view(['POST'])
@permission_classes([IsAdminUser])
def test_storage(request):
    serializer = StorageTestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    current = r2_config()
    cfg = replace(
        current,
        account_id=data.get('account_id') or current.account_id,
        access_key_id=data.get('access_key_id') or current.access_key_id,
        secret_access_key=data.get('secret_access_key') or current.secret_access_key,
        bucket_name=data.get('bucket_name') or current.bucket_name,
    )
    if not cfg.ready:
        return Response(
            {'detail': 'Fill in the account ID, access key ID, secret access key and bucket name.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Response(run_r2_test(cfg))


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def email_settings(request):
    if request.method == 'GET':
        return Response(_email_payload(request))

    serializer = EmailSettingsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    username = data.get('username', '')
    password = (data.get('password') or email_config().password) if username else ''
    if username and not password:
        return Response({'password': ['Enter the password.']}, status=status.HTTP_400_BAD_REQUEST)
    row = EmailSettings.load() or EmailSettings()
    row.host = data['host']
    row.port = data['port']
    row.security = data['security']
    row.username = username
    row.password = password
    row.from_email = data['from_email']
    row.updated_by = request.user
    row.save()
    return Response(_email_payload(request))


@api_view(['POST'])
@permission_classes([IsAdminUser])
def test_email(request):
    serializer = EmailTestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    current = email_config()
    cfg = replace(
        current,
        host=data.get('host') or current.host,
        port=data.get('port') or current.port,
        security=data.get('security') or current.security,
        username=data['username'] if 'username' in data else current.username,
        password=data.get('password') or current.password,
        from_email=data.get('from_email') or current.from_email,
    )
    if not cfg.host:
        return Response({'detail': 'Fill in the SMTP server.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(send_test_email(cfg, data['to'], sent_by=_person(request.user)))


def _organisation_payload():
    from dataclasses import asdict

    from apps.global_config.mailer import organisation

    return {**asdict(organisation()), **_saved_meta(OrganisationSettings)}


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def organisation_settings(request):
    """Who emails, invoices and receipts come from."""
    if request.method == 'GET':
        return Response(_organisation_payload())
    serializer = OrganisationSettingsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    row = OrganisationSettings.load() or OrganisationSettings()
    for field, value in serializer.validated_data.items():
        setattr(row, field, value.strip() if isinstance(value, str) else value)
    row.updated_by = request.user
    row.save()
    return Response(_organisation_payload())


CERTIFICATE_FIELDS = ('signer_name', 'signer_title', 'signature_url', 'stamp_url')


def _certificate_payload():
    row = CertificateSettings.load()
    return {
        **{name: getattr(row, name) if row else '' for name in CERTIFICATE_FIELDS},
        # The Chat link holds the space's key: only whether one is saved goes back.
        'chat_webhook_set': bool(row and row.chat_webhook),
        **_saved_meta(CertificateSettings),
    }


def _chat_webhook_error(value):
    from urllib.parse import urlparse

    url = urlparse(value)
    if url.scheme != 'https' or url.hostname != 'chat.googleapis.com' or 'key=' not in (url.query or ''):
        return 'Paste the Google Chat webhook link (https://chat.googleapis.com/…?key=…).'
    if len(value) > 1000:
        return 'At most 1000 characters.'
    return None


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def certificate_settings(request):
    """Who signs the completion certificates, the signature and stamp images, and
    the Google Chat space told about each one.

    chat_webhook: a new link (left out or blank keeps the saved one);
    chat_webhook_clear: true removes it.
    """
    from django.core.exceptions import ValidationError
    from django.core.validators import URLValidator

    if request.method == 'GET':
        return Response(_certificate_payload())
    values, errors = {}, {}
    for name in CERTIFICATE_FIELDS:
        value = request.data.get(name, '')
        if not isinstance(value, str):
            errors[name] = 'Must be text.'
            continue
        value = value.strip()
        limit = 500 if name.endswith('_url') else 120
        if len(value) > limit:
            errors[name] = f'At most {limit} characters.'
        elif value and name.endswith('_url'):
            try:
                URLValidator(schemes=['https', 'http'])(value)
            except ValidationError:
                errors[name] = 'Enter a valid link.'
        values[name] = value
    webhook = request.data.get('chat_webhook') or ''
    if not isinstance(webhook, str):
        errors['chat_webhook'] = 'Must be text.'
    else:
        webhook = webhook.strip()
        if webhook and _chat_webhook_error(webhook):
            errors['chat_webhook'] = _chat_webhook_error(webhook)
    if errors:
        return Response(errors, status=status.HTTP_400_BAD_REQUEST)
    row = CertificateSettings.load() or CertificateSettings()
    for name, value in values.items():
        setattr(row, name, value)
    if webhook:
        row.chat_webhook = webhook
    elif request.data.get('chat_webhook_clear') is True:
        row.chat_webhook = ''
    row.updated_by = request.user
    row.save()
    return Response(_certificate_payload())


def _lead_export_payload():
    row = LeadExportSettings.load()
    return {'notify_admins': bool(row and row.notify_admins), **_saved_meta(LeadExportSettings)}


@api_view(['GET', 'PUT'])
@permission_classes([IsAdminUser])
def lead_export_settings(request):
    """Whether admins get an email after each leads export (apps.lead.exports)."""
    if request.method == 'GET':
        return Response(_lead_export_payload())
    value = request.data.get('notify_admins')
    if not isinstance(value, bool):
        return Response({'notify_admins': 'Must be true or false.'}, status=status.HTTP_400_BAD_REQUEST)
    row = LeadExportSettings.load() or LeadExportSettings()
    row.notify_admins = value
    row.updated_by = request.user
    row.save()
    return Response(_lead_export_payload())


def _tidycal_payload():
    cfg = tidycal_config()
    connected, team_list, error = None, [], ''
    if cfg.ready:
        try:
            connected = account(cfg)
            team_list = teams(cfg)
        except TidyCalError as exc:
            error = exc.message
    return {
        'source': cfg.source,
        'ready': cfg.ready,
        'token_set': cfg.ready,
        'token_hint': cfg.token_hint,
        'account': connected,
        'account_error': error,
        'team': {'id': cfg.team_id, 'name': cfg.team_name} if cfg.team_id else None,
        'teams': team_list,
        'live_updates': cfg.live_updates,
        **_saved_meta(TidyCalSettings),
    }


# What TidyCal's webhook posts about: anything that changes the bookings list.
WEBHOOK_EVENTS = ['booking.created', 'booking.cancelled', 'booking.rescheduled', 'booking.approved']


def tidycal_webhook_url():
    """Where TidyCal posts for the current workspace's account.

    The default workspace's address has no ?workspace=, as before workspaces.
    """
    from apps.workspace.context import default_workspace_id, workspace_or_default
    from apps.workspace.models import Workspace

    url = settings.FRONTEND_URL.rstrip('/') + '/api/public/tidycal-webhook/'
    current = workspace_or_default()
    if current == default_workspace_id():
        return url
    slug = Workspace.objects.filter(pk=current).values_list('slug', flat=True).first()
    return f'{url}?workspace={slug}'


def _forget_webhook(row, cfg):
    """Delete the row's TidyCal webhook, if any, and forget it. Returns an error message, or ''.

    One TidyCal no longer has (404) counts as deleted.
    """
    if row.webhook_id and cfg.ready:
        try:
            tidycal_delete(cfg, f'/webhooks/{row.webhook_id}')
        except TidyCalError as exc:
            if exc.status != 404:
                return exc.message
    row.webhook_id = None
    row.webhook_secret = ''
    return ''


def _pick_team(row, cfg, team_id):
    """Set the row's team from TidyCal's list. Returns an error message, or ''."""
    if team_id is None:
        row.team_id, row.team_name = None, ''
        return ''
    try:
        found = {t['id']: t for t in teams(cfg)}
    except TidyCalError as exc:
        return exc.message
    if team_id not in found:
        return 'Pick one of the TidyCal teams.'
    row.team_id, row.team_name = team_id, found[team_id]['name']
    return ''


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAdminUser])
def tidycal_settings(request):
    """The TidyCal token and team.

    PUT saves them: a blank token keeps the one in use, a left-out team keeps
    the team (a new token's account starts with none). DELETE removes both.
    """
    if request.method == 'GET':
        return Response(_tidycal_payload())

    row = TidyCalSettings.load() or TidyCalSettings()
    if request.method == 'DELETE':
        _drop_webhook_quietly(row, tidycal_config())
        row.api_token = ''
        row.team_id, row.team_name = None, ''
    else:
        serializer = TidyCalSettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        current = tidycal_config()
        token = serializer.validated_data.get('api_token') or current.api_token
        if not token:
            return Response(
                {'api_token': ['Enter the API token.']}, status=status.HTTP_400_BAD_REQUEST,
            )
        team_before = row.team_id
        if 'team_id' in serializer.validated_data:
            problem = _pick_team(row, replace(current, api_token=token), serializer.validated_data['team_id'])
            if problem:
                return Response({'team_id': [problem]}, status=status.HTTP_400_BAD_REQUEST)
        elif token != current.api_token:
            row.team_id, row.team_name = None, ''
        if token != current.api_token or row.team_id != team_before:
            # The webhook belongs to the old account or team: live updates go off.
            _drop_webhook_quietly(row, current)
        row.api_token = token
    row.updated_by = request.user
    row.save()
    return Response(_tidycal_payload())


def _drop_webhook_quietly(row, cfg):
    problem = _forget_webhook(row, cfg)
    if problem:
        logger.warning('Could not delete the TidyCal webhook: %s', problem)
        row.webhook_id = None
        row.webhook_secret = ''


@api_view(['POST', 'DELETE'])
@permission_classes([IsAdminUser])
def tidycal_live_updates(request):
    """Live updates: POST adds a TidyCal webhook for booking changes, DELETE removes it.

    TidyCal posts to /api/public/tidycal-webhook/ (on FRONTEND_URL, which must
    be https) and shows the webhook's secret only now, so it is saved, encrypted.
    """
    row = TidyCalSettings.load()
    cfg = tidycal_config()
    if row is None or not cfg.ready:
        return Response(
            {'detail': 'Save the API token on this page first.'}, status=status.HTTP_400_BAD_REQUEST,
        )
    if request.method == 'DELETE':
        problem = _forget_webhook(row, cfg)
        if problem:
            return Response({'detail': problem}, status=status.HTTP_502_BAD_GATEWAY)
    elif not row.webhook_id:
        url = tidycal_webhook_url()
        if not url.startswith('https://'):
            return Response(
                {'detail': f'Live updates need the CRM on an https address, not {url}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        body = {'url': url, 'events': WEBHOOK_EVENTS, 'description': 'SkillShikshya CRM: Online counseling'}
        if cfg.team_id:
            body['team_id'] = cfg.team_id
        try:
            made = tidycal_post(cfg, '/webhooks', body)
        except TidyCalError as exc:
            return Response({'detail': exc.message}, status=status.HTTP_502_BAD_GATEWAY)
        if isinstance(made.get('data'), dict):
            made = made['data']
        if not made.get('id') or not made.get('secret'):
            return Response(
                {'detail': "TidyCal didn't send the webhook's secret."}, status=status.HTTP_502_BAD_GATEWAY,
            )
        row.webhook_id = made['id']
        row.webhook_secret = made['secret']
    row.updated_by = request.user
    row.save()
    return Response(_tidycal_payload())


@api_view(['POST'])
@permission_classes([IsAdminUser])
def test_tidycal(request):
    """Try the token as typed (or the one in use) without saving it."""
    serializer = TidyCalSettingsSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    current = tidycal_config()
    cfg = replace(current, api_token=serializer.validated_data.get('api_token') or current.api_token)
    if not cfg.ready:
        return Response({'detail': 'Enter the API token.'}, status=status.HTTP_400_BAD_REQUEST)
    return Response(run_tidycal_test(cfg))


def _fonepay_payload():
    cfg = fonepay_config()
    row = FonepaySettings.load()
    account = row.account if row is not None and row.account_id else None
    return {
        'enabled': cfg.is_enabled,
        'live': cfg.is_live,
        'ready': cfg.ready,
        'merchant_code': cfg.merchant_code,
        'secret_key_set': bool(cfg.secret_key),
        'account': account.pk if account else None,
        'account_name': account.name if account else '',
        'return_url': return_url(),
        **_saved_meta(FonepaySettings),
    }


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAdminUser])
def fonepay_settings(request):
    """Fonepay for the fee page. PUT saves the form (a blank secret key keeps
    the saved one); DELETE removes the merchant details and turns it off."""
    if request.method == 'GET':
        return Response(_fonepay_payload())

    row = FonepaySettings.load() or FonepaySettings()
    if request.method == 'DELETE':
        row.is_enabled = False
        row.merchant_code = ''
        row.secret_key = ''
    else:
        serializer = FonepaySettingsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        secret = data.get('secret_key') or row.secret_key
        if not secret:
            return Response({'secret_key': ['Enter the secret key.']}, status=status.HTTP_400_BAD_REQUEST)
        row.is_enabled = data['enabled']
        row.is_live = data['live']
        row.merchant_code = data['merchant_code']
        row.secret_key = secret
        row.account = data['account']
    row.updated_by = request.user
    row.save()
    return Response(_fonepay_payload())
