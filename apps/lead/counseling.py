"""Online counseling: TidyCal bookings, each with the CRM lead it belongs to.

Bookings are read from TidyCal (see apps/global_config/tidycal.py), never
stored in the database. One copy of all of them (the picked team's, with a
team set on Settings › TidyCal) is kept in the shared cache, and every view of
the page is worked out from that copy: upcoming, past, cancelled, the counts,
the counselors and the calendar.

The copy is read again only when it may be out of date:
- with live updates on, when TidyCal's webhook says a booking changed, and
  after LIVE_SECONDS in case a webhook was missed;
- with live updates off, after SNAPSHOT_SECONDS;
- when someone presses Refresh.

A booking is matched to a lead the user can see by email, else by phone
number (the same matching as phone-match).
"""
import re
import time
from datetime import timedelta

from django.core.cache import cache
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.global_config.tidycal import cached_get, forget_answers, has_next_page, tidycal_get
from apps.lead.models import Lead
from apps.lead.phones import MIN_DIGITS, phone_key, phone_matches

VIEWS = ('upcoming', 'past', 'cancelled')
# A booking still going on counts as upcoming; no session is longer than this.
LONGEST_SESSION = timedelta(hours=8)
MAX_TYPE_PAGES = 10
# Up to this many TidyCal pages of bookings, newest first.
MAX_PAGES = 20
MAX_CANCELLED_PAGES = 3
PAGE_SIZE = 50
LIVE_SECONDS = 6 * 60 * 60
SNAPSHOT_SECONDS = 10 * 60
# Refresh does nothing for this long after the bookings were read.
MIN_REFRESH_SECONDS = 15
# One request reads the bookings; others wait up to this long for it.
READ_WAIT_SECONDS = 30
TYPES_SECONDS = 60 * 60
CALENDAR_MAX_DAYS = 62
TEAM_PAGE = re.compile(r'^(https://tidycal\.com/team/[^/]+)/')
TYPE_FIELDS = (
    'id', 'title', 'duration_minutes', 'price', 'currency_code', 'booking_page_url', 'url',
    'private', 'disabled_at',
)


def _text(value):
    """TidyCal answers are text, numbers or lists of text; contact fields may be null."""
    if value is None:
        return ''
    if isinstance(value, (list, tuple)):
        return ', '.join(t for t in (_text(v) for v in value) if t)
    return str(value).strip()


def _iso(moment):
    return moment.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def booking_types(cfg):
    """Every booking type (the team's, with a team picked), by id. Cached for an hour."""
    path = f'/teams/{cfg.team_id}/booking-types' if cfg.team_id else '/booking-types'
    types = {}
    for page in range(1, MAX_TYPE_PAGES + 1):
        data = cached_get(cfg, path, {'page': page}, seconds=TYPES_SECONDS)
        for item in data.get('data') or []:
            types[item.get('id')] = item
        if not has_next_page(data):
            break
    return types


def booking_type_row(item):
    price = item.get('price')
    return {
        'id': item.get('id'),
        'title': item.get('title') or '',
        'duration_minutes': item.get('duration_minutes'),
        'price': float(price) if price not in (None, '') else None,
        'currency_code': item.get('currency_code') or '',
        'url': item.get('booking_page_url') or item.get('url') or '',
        'private': bool(item.get('private')),
        'disabled': bool(item.get('disabled_at')),
    }


def team_page(cfg):
    """The team's TidyCal page, from its booking types' links (tidycal.com/team/<name>/...)."""
    for item in booking_types(cfg).values():
        found = TEAM_PAGE.match(item.get('booking_page_url') or item.get('url') or '')
        if found:
            return found.group(1)
    return ''


# ------------------------------------------------------------ the bookings copy


def _key(cfg):
    return f'tidycal:{cfg.cache_prefix}:bookings:{cfg.team_id or "account"}'


def _slim(booking):
    """The parts of a TidyCal booking the page uses, to keep the cached copy small."""
    contact = booking.get('contact') or {}
    kind = booking.get('booking_type')
    return {
        'id': booking.get('id'),
        'booking_type_id': booking.get('booking_type_id'),
        'booking_type': {f: kind.get(f) for f in TYPE_FIELDS} if isinstance(kind, dict) else None,
        'starts_at': booking.get('starts_at'),
        'ends_at': booking.get('ends_at'),
        'timezone': booking.get('timezone'),
        'meeting_url': booking.get('meeting_url'),
        'cancelled_at': booking.get('cancelled_at'),
        'created_at': booking.get('created_at'),
        'contact': {
            'name': contact.get('name'),
            'email': contact.get('email'),
            'phone_number': contact.get('phone_number'),
        },
        'questions': [
            {'question': q.get('question'), 'answer': q.get('answer')}
            for q in booking.get('questions') or [] if isinstance(q, dict)
        ],
        'hosts': [
            {'id': h.get('id'), 'name': h.get('name') or ''}
            for h in booking.get('hosts') or [] if isinstance(h, dict) and h.get('id')
        ],
    }


def _pages(cfg, path, params, most):
    rows = []
    for page in range(1, most + 1):
        data = tidycal_get(cfg, path, {**params, 'page': page})
        rows += data.get('data') or []
        if not has_next_page(data):
            break
    return rows


def _download(cfg):
    """All bookings from TidyCal. A team's list takes no filter or order, so it is read whole."""
    if cfg.team_id:
        rows = _pages(cfg, f'/teams/{cfg.team_id}/bookings', {}, MAX_PAGES)
    else:
        rows = _pages(cfg, '/bookings', {'include_teams': 'true', 'order_by': 'starts_at desc'}, MAX_PAGES)
        seen = {row.get('id') for row in rows}
        cancelled = _pages(
            cfg, '/bookings',
            {'include_teams': 'true', 'cancelled': 'true', 'order_by': 'cancelled_at desc'},
            MAX_CANCELLED_PAGES,
        )
        rows += [row for row in cancelled if row.get('id') not in seen]
    return [_slim(row) for row in rows]


def snapshot(cfg):
    """{'bookings': [...], 'fetched_at': iso} from the cache, read from TidyCal if missing.

    Only one request at a time reads TidyCal; the others wait for its answer.
    """
    key = _key(cfg)
    found = cache.get(key)
    if found is not None:
        return found
    lock = f'{key}:reading'
    if not cache.add(lock, 1, READ_WAIT_SECONDS):
        deadline = time.monotonic() + READ_WAIT_SECONDS
        while time.monotonic() < deadline:
            time.sleep(0.25)
            found = cache.get(key)
            if found is not None:
                return found
            if cache.get(lock) is None:
                break  # that read failed: try here
    try:
        found = {'bookings': _download(cfg), 'fetched_at': _iso(timezone.now())}
        cache.set(key, found, LIVE_SECONDS if cfg.live_updates else SNAPSHOT_SECONDS)
    finally:
        cache.delete(lock)
    return found


def forget_bookings(cfg):
    """The next request reads the bookings from TidyCal again."""
    cache.delete(_key(cfg))


def refresh(cfg):
    """Refresh: read the bookings and booking types again, unless they were just read."""
    found = cache.get(_key(cfg))
    if found:
        fetched = parse_datetime(found['fetched_at'])
        if fetched and (timezone.now() - fetched).total_seconds() < MIN_REFRESH_SECONDS:
            return
    forget_answers(cfg)
    forget_bookings(cfg)


def _parse(bookings):
    for booking in bookings:
        booking['_starts'] = parse_datetime(booking.get('starts_at') or '')
        booking['_ends'] = parse_datetime(booking.get('ends_at') or '')
    return bookings


def _hosted_by(bookings, host):
    """Only the bookings this counselor (a TidyCal host id) hosts; all of them for None."""
    if host is None:
        return bookings
    return [b for b in bookings if any(h['id'] == host for h in b['hosts'])]


def _bookings(cfg):
    """(bookings, fetched_at) from the cached copy."""
    found = snapshot(cfg)
    return _parse(found['bookings']), found['fetched_at']


def _is_upcoming(booking, now):
    if booking['_ends']:
        return booking['_ends'] > now
    return booking['_starts'] is not None and booking['_starts'] > now - LONGEST_SESSION


def _view(bookings, view, now):
    """One tab of the page: upcoming soonest first, past latest first, cancelled latest first."""
    if view == 'cancelled':
        rows = [b for b in bookings if b.get('cancelled_at')]
        return sorted(rows, key=lambda b: b.get('cancelled_at') or '', reverse=True)
    rows = [b for b in bookings if not b.get('cancelled_at') and _is_upcoming(b, now) == (view == 'upcoming')]
    return sorted(rows, key=lambda b: b['_starts'] or now, reverse=view == 'past')


def _status(booking, now):
    if booking.get('cancelled_at'):
        return 'cancelled'
    starts, ends = booking['_starts'], booking['_ends']
    if starts and ends and starts <= now < ends:
        return 'live'
    if starts and starts > now:
        return 'upcoming'
    return 'done'


def counselors(bookings, now):
    """Everyone who hosts a booking, with how many upcoming sessions each has."""
    found = {}
    for booking in bookings:
        for host in booking['hosts']:
            row = found.setdefault(host['id'], {'id': host['id'], 'name': host['name'], 'upcoming': 0})
            row['name'] = row['name'] or host['name']
            if not booking.get('cancelled_at') and _is_upcoming(booking, now):
                row['upcoming'] += 1
    return sorted(found.values(), key=lambda r: r['name'].lower())


# ------------------------------------------------------------ rows for the page


def _types_if_needed(cfg, bookings):
    """TidyCal puts the booking type on each booking; look types up only if one lacks it."""
    if all(isinstance(b.get('booking_type'), dict) for b in bookings):
        return {}
    return booking_types(cfg)


def _lead_finder(bookings):
    """A function booking -> lead dict or None."""
    emails = {_text((b.get('contact') or {}).get('email')).lower() for b in bookings} - {''}
    phones = [_text((b.get('contact') or {}).get('phone_number')) for b in bookings]
    visible = Lead.objects.filter(is_deleted=False)
    by_email, by_phone = {}, {}
    if emails:
        found = (
            visible.annotate(email_lower=Lower('email'))
            .filter(email_lower__in=emails)
            .order_by('created_at')
        )
        for lead in found:
            by_email[lead.email_lower] = lead
    if any(len(phone_key(p)) >= MIN_DIGITS for p in phones):
        found = visible.filter(
            pk__in=phone_matches(*phones).values('pk'),
        ).order_by('created_at')
        for lead in found:
            for number in (lead.phone, lead.secondary_phone):
                if number:
                    by_phone[phone_key(number)] = lead

    def find(booking):
        contact = booking.get('contact') or {}
        lead = by_email.get(_text(contact.get('email')).lower())
        if lead is None:
            key = phone_key(_text(contact.get('phone_number')))
            lead = by_phone.get(key) if len(key) >= MIN_DIGITS else None
        if lead is None:
            return None
        return {
            'id': lead.pk,
            'reference_number': lead.reference_number,
            'name': lead.display_name,
        }

    return find


def _row(booking, types, find_lead, now):
    contact = booking.get('contact') or {}
    starts, ends = booking['_starts'], booking['_ends']
    embedded = booking.get('booking_type')
    kind = types.get(booking.get('booking_type_id')) or (embedded if isinstance(embedded, dict) else None)
    return {
        'id': booking.get('id'),
        'status': _status(booking, now),
        'starts_at': booking.get('starts_at'),
        'ends_at': booking.get('ends_at'),
        'duration_minutes': round((ends - starts).total_seconds() / 60) if starts and ends else None,
        'timezone': booking.get('timezone') or '',
        'booking_type': booking_type_row(kind) if kind else None,
        'name': _text(contact.get('name')),
        'email': _text(contact.get('email')),
        'phone': _text(contact.get('phone_number')),
        'meeting_url': booking.get('meeting_url') or '',
        'questions': [
            {'question': _text(q.get('question')), 'answer': _text(q.get('answer'))}
            for q in booking.get('questions') or []
            if _text(q.get('answer'))
        ],
        'hosts': [{'id': h['id'], 'name': h['name']} for h in booking['hosts'] if h['name']],
        'cancelled_at': booking.get('cancelled_at'),
        'created_at': booking.get('created_at'),
        'lead': find_lead(booking),
    }


def _rows(cfg, bookings, now):
    types = _types_if_needed(cfg, bookings)
    find_lead = _lead_finder(bookings)
    return [_row(b, types, find_lead, now) for b in bookings]


def bookings_page(cfg, view, page, host=None):
    """{'results', 'page', 'has_next'} for one tab of the Online counseling list."""
    now = timezone.now()
    bookings, _ = _bookings(cfg)
    rows = _view(_hosted_by(bookings, host), view, now)
    start = (page - 1) * PAGE_SIZE
    shown = rows[start:start + PAGE_SIZE]
    return {
        'results': _rows(cfg, shown, now),
        'page': page,
        'has_next': len(rows) > start + PAGE_SIZE,
    }


def calendar(cfg, start, end, host=None):
    """Bookings starting from start up to end, cancelled ones too, soonest first."""
    now = timezone.now()
    bookings, _ = _bookings(cfg)
    shown = sorted(
        (b for b in _hosted_by(bookings, host) if b['_starts'] and start <= b['_starts'] < end),
        key=lambda b: b['_starts'],
    )
    return {'results': _rows(cfg, shown, now)}


def summary(cfg, host=None):
    """Counts for the top of the page, the counselors, and when the bookings were read."""
    now = timezone.now()
    today = timezone.localdate()
    week_end = today + timedelta(days=7)
    every, fetched_at = _bookings(cfg)
    upcoming = _view(_hosted_by(every, host), 'upcoming', now)
    find_lead = _lead_finder(upcoming)

    def local_day(booking):
        return timezone.localtime(booking['_starts']).date() if booking['_starts'] else None

    next_one = next((b for b in upcoming if b['_starts'] and b['_starts'] > now), None)
    types = _types_if_needed(cfg, [next_one]) if next_one else {}
    return {
        'counts': {
            'today': sum(1 for b in upcoming if local_day(b) == today),
            'next_7_days': sum(1 for b in upcoming if local_day(b) and local_day(b) < week_end),
            'upcoming': len(upcoming),
            'no_lead': sum(1 for b in upcoming if find_lead(b) is None),
            'live': sum(1 for b in upcoming if _status(b, now) == 'live'),
            'next': _row(next_one, types, find_lead, now) if next_one else None,
        },
        'counselors': counselors(every, now),
        'fetched_at': fetched_at,
    }
