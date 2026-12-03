"""Online counseling page: TidyCal bookings and booking types.

Anyone who can see leads can see this page. The bookings come from the one
TidyCal account set on Settings › TidyCal, and only its team's bookings when a
team is picked there. ?host=<TidyCal host id> shows one counselor's bookings.

tidycal_webhook is TidyCal's way in when live updates are on: it checks the
signature and has the bookings read again.
"""
import logging

from django.core.cache import cache
from django.http import HttpResponse
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from apps.global_config.models import TidyCalSettings
from apps.global_config.permissions import reads
from apps.global_config.tidycal import TidyCalError, account, signature_ok, tidycal_config
from apps.lead import counseling

logger = logging.getLogger(__name__)

NOT_SET_UP = 'TidyCal is not set up. An admin adds the API token on Settings › TidyCal.'
# After a webhook, the bookings are read again this many seconds later, once for a burst.
REFRESH_DELAY = 3


def _tidycal_error(exc):
    return Response({'detail': exc.message}, status=status.HTTP_502_BAD_GATEWAY)


def _host(request):
    """The ?host= counselor id, or None for everyone (or a value that isn't a number)."""
    value = request.query_params.get('host', '')
    return int(value) if value.isdigit() else None


@api_view(['GET'])
@permission_classes([reads('lead.view_lead')])
def counseling_summary(request):
    """Whether TidyCal is set up, the account (or team), counts and the counselors.

    ?refresh=1 reads the bookings from TidyCal again first.
    """
    cfg = tidycal_config()
    if not cfg.ready:
        return Response({'ready': False, 'account': None, 'team': None, 'counts': None})
    try:
        if request.query_params.get('refresh') == '1':
            counseling.refresh(cfg)
        shown = account(cfg)
        team = None
        if cfg.team_id:
            team = {'id': cfg.team_id, 'name': cfg.team_name}
            shown = {**shown, 'booking_page': counseling.team_page(cfg)}
        return Response({
            'ready': True,
            'account': shown,
            'team': team,
            'live_updates': cfg.live_updates,
            **counseling.summary(cfg, _host(request)),
        })
    except TidyCalError as exc:
        return _tidycal_error(exc)


@api_view(['GET'])
@permission_classes([reads('lead.view_lead')])
def counseling_bookings(request):
    """?view=upcoming|past|cancelled&page=N&host=ID. 50 bookings a page."""
    cfg = tidycal_config()
    if not cfg.ready:
        return Response({'detail': NOT_SET_UP}, status=status.HTTP_400_BAD_REQUEST)
    view = request.query_params.get('view', 'upcoming')
    if view not in counseling.VIEWS:
        return Response(
            {'view': ['Use upcoming, past or cancelled.']}, status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        page = max(1, min(int(request.query_params.get('page', 1)), 1000))
    except ValueError:
        page = 1
    try:
        return Response(counseling.bookings_page(cfg, view, page, _host(request)))
    except TidyCalError as exc:
        return _tidycal_error(exc)


@api_view(['GET'])
@permission_classes([reads('lead.view_lead')])
def counseling_calendar(request):
    """?start=<ISO time>&end=<ISO time>&host=ID: the bookings starting in that range.

    The page sends its own midnights, so days line up in the viewer's time zone.
    """
    cfg = tidycal_config()
    if not cfg.ready:
        return Response({'detail': NOT_SET_UP}, status=status.HTTP_400_BAD_REQUEST)
    start = parse_datetime(request.query_params.get('start', ''))
    end = parse_datetime(request.query_params.get('end', ''))
    if not start or not end or start.tzinfo is None or end.tzinfo is None or end <= start:
        return Response(
            {'detail': 'Give start and end as times with a time zone, end after start.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if (end - start).days > counseling.CALENDAR_MAX_DAYS:
        return Response(
            {'detail': f'Ask for {counseling.CALENDAR_MAX_DAYS} days or fewer.'},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        return Response(counseling.calendar(cfg, start, end, _host(request)))
    except TidyCalError as exc:
        return _tidycal_error(exc)


@api_view(['GET'])
@permission_classes([reads('lead.view_lead')])
def counseling_booking_types(request):
    """The booking types (the team's, with a team picked): the links people book through."""
    cfg = tidycal_config()
    if not cfg.ready:
        return Response({'detail': NOT_SET_UP}, status=status.HTTP_400_BAD_REQUEST)
    try:
        types = counseling.booking_types(cfg)
    except TidyCalError as exc:
        return _tidycal_error(exc)
    rows = [counseling.booking_type_row(t) for t in types.values()]
    rows.sort(key=lambda r: (r['disabled'], r['title'].lower()))
    return Response({'results': rows})


@csrf_exempt
@require_POST
def tidycal_webhook(request):
    """TidyCal says a booking was made, cancelled, moved or approved.

    The post is trusted only with a valid TidyCal-Signature for the saved
    secret. With live updates off the answer is 410 Gone, which turns a
    leftover webhook off at TidyCal. The cached bookings are dropped and read again a few seconds later
    (once for a burst of posts). TidyCal needs a 2xx within 10 seconds.
    Each workspace's webhook says which workspace it is for (?workspace=);
    one without it is the default workspace's.
    """
    from apps.workspace.context import set_workspace, workspace_or_default
    from apps.workspace.models import Workspace

    slug = request.GET.get('workspace', '')
    if slug:
        workspace_id = Workspace.objects.filter(slug=slug).values_list('id', flat=True).first()
        if workspace_id is None:
            return HttpResponse(status=410)
        set_workspace(workspace_id)  # the middleware puts it back after the request
    row = TidyCalSettings.load()
    if row is None or not row.webhook_id:
        return HttpResponse(status=410)  # live updates are off: TidyCal turns the webhook off
    if not signature_ok(row.webhook_secret, request.headers.get('TidyCal-Signature', ''), request.body):
        return HttpResponse(status=401)

    cfg = tidycal_config()
    counseling.forget_bookings(cfg)
    if cache.add(f'tidycal:{cfg.cache_prefix}:refresh-queued', 1, REFRESH_DELAY + 5):
        from apps.lead.tasks import refresh_counseling_bookings

        try:
            refresh_counseling_bookings.apply_async((workspace_or_default(),), countdown=REFRESH_DELAY)
        except Exception:  # noqa: BLE001 - the next page visit reads them instead
            logger.exception('Could not queue the TidyCal bookings refresh.')
    return HttpResponse(status=204)
