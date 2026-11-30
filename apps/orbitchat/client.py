"""Orbit chat API (https://workspace.orbitchat.ai, ORBITCHAT_API_URL to change it).

The CRM signs in as the account saved on Settings › Orbit chat
(POST /api/auth/user/login) and reads GET /api/contacts with that token.
Tokens are kept in the shared cache for a while, keyed by the account, and a
401 signs in again once. Orbit chat has no webhook for new contacts, so the
CRM asks every few minutes (see tasks.py).
"""
import hashlib
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.cache import cache

from apps.orbitchat.models import OrbitChatSettings

DEFAULT_URL = 'https://workspace.orbitchat.ai'
TIMEOUT = (5, 20)  # seconds to connect, seconds to answer
PAGE_SIZE = 200  # the most Orbit chat sends in one page
MAX_PAGES = 50
TOKEN_SECONDS = 20 * 60
TEST_SAMPLE = 50


def base_url():
    return (getattr(settings, 'ORBITCHAT_API_URL', '') or DEFAULT_URL).rstrip('/')


@dataclass(frozen=True)
class OrbitChatConfig:
    email: str = ''
    password: str = ''
    url: str = DEFAULT_URL

    @property
    def ready(self):
        return bool(self.email and self.password)

    @property
    def token_key(self):
        account = f'{self.url}\n{self.email}\n{self.password}'.encode()
        return 'orbitchat:token:' + hashlib.sha256(account).hexdigest()[:16]


def orbitchat_config():
    row = OrbitChatSettings.load()
    if row is None:
        return OrbitChatConfig(url=base_url())
    return OrbitChatConfig(email=row.email, password=row.password, url=base_url())


class OrbitChatError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.message = message
        self.status = status


SIGN_IN_REFUSED = "Orbit chat didn't accept the email or password."

STATUS_MESSAGES = {
    401: SIGN_IN_REFUSED,
    403: "This Orbit chat account isn't allowed to read contacts.",
    404: "Orbit chat couldn't find that.",
    429: 'Orbit chat is busy. Try again in a minute.',
}


def _detail(response):
    try:
        data = response.json()
    except ValueError:
        return ''
    if isinstance(data, dict):
        for key in ('detail', 'message', 'error'):
            if isinstance(data.get(key), str) and data[key].strip():
                return data[key].strip()[:200]
    return ''


def _error_for(response):
    code = response.status_code
    if code in STATUS_MESSAGES:
        return OrbitChatError(STATUS_MESSAGES[code], code)
    if code >= 500:
        return OrbitChatError(f'Orbit chat had a problem ({code}). Try again later.', code)
    detail = _detail(response)
    return OrbitChatError(f'Orbit chat: {detail}' if detail else f'Orbit chat answered {code}.', code)


def _send(method, url, **kwargs):
    try:
        response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.Timeout:
        raise OrbitChatError("Orbit chat didn't answer in time. Try again later.")
    except requests.RequestException:
        raise OrbitChatError(f"Couldn't reach Orbit chat at {urlsplit(url).netloc}.")
    if response.status_code >= 400:
        raise _error_for(response)
    try:
        return response.json()
    except ValueError:
        raise OrbitChatError("Orbit chat sent an answer the CRM couldn't read.")


def _token_of(data):
    if not isinstance(data, dict):
        return ''
    for holder in (data.get('tokens'), data, data.get('data')):
        if isinstance(holder, dict):
            token = holder.get('access_token') or holder.get('token')
            if isinstance(token, str) and token:
                return token
    return ''


def sign_in(cfg, fresh=False):
    """An access token for the account, from the cache unless fresh."""
    if not fresh:
        token = cache.get(cfg.token_key)
        if token:
            return token
    try:
        data = _send('POST', f'{cfg.url}/api/auth/user/login', json={'email': cfg.email, 'password': cfg.password})
    except OrbitChatError as exc:
        if exc.status in (400, 401, 403, 422):
            raise OrbitChatError(SIGN_IN_REFUSED, exc.status)
        raise
    token = _token_of(data)
    if not token:
        raise OrbitChatError('Orbit chat signed in but sent no token.')
    cache.set(cfg.token_key, token, TOKEN_SECONDS)
    return token


def _get_contacts(cfg, params, fresh=False):
    url = f'{cfg.url}/api/contacts'
    token = sign_in(cfg, fresh=fresh)
    try:
        return _send('GET', url, headers={'Authorization': f'Bearer {token}'}, params=params)
    except OrbitChatError as exc:
        if exc.status != 401 or fresh:
            raise
    # The kept token ran out: sign in again, once.
    token = sign_in(cfg, fresh=True)
    return _send('GET', url, headers={'Authorization': f'Bearer {token}'}, params=params)


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def page_of(data):
    """(contacts, total) from a contacts answer: a list, or a dict holding one."""
    if isinstance(data, list):
        return [c for c in data if isinstance(c, dict)], None
    if not isinstance(data, dict):
        return [], None
    total = _number(data.get('total'))
    if total is None:
        total = _number(data.get('count'))
    for key in ('contacts', 'items', 'results', 'data'):
        inner = data.get(key)
        if isinstance(inner, list):
            return [c for c in inner if isinstance(c, dict)], total
        if isinstance(inner, dict):
            contacts, inner_total = page_of(inner)
            return contacts, total if total is not None else inner_total
    return [], total


def contacts_since(cfg, since):
    """Every contact created at or after `since` (an aware datetime), oldest first."""
    skip = 0
    for _ in range(MAX_PAGES):
        params = {
            'skip': skip, 'limit': PAGE_SIZE, 'ordering': 'date_created',
            'date_from': since.isoformat(timespec='seconds'),
        }
        batch, total = page_of(_get_contacts(cfg, params))
        yield from batch
        skip += len(batch)
        if len(batch) < PAGE_SIZE or (total is not None and skip >= total):
            return


def run_test(cfg):
    """Sign in and read the newest contacts. Returns {'ok', 'ms', 'error', 'total', 'latest', 'with_phone'}."""
    from apps.orbitchat.contacts import read_contact

    started = time.monotonic()
    try:
        data = _get_contacts(cfg, {'skip': 0, 'limit': TEST_SAMPLE, 'ordering': '-date_created'}, fresh=True)
    except OrbitChatError as exc:
        return {'ok': False, 'ms': _ms(started), 'error': exc.message, 'total': None, 'latest': 0, 'with_phone': 0}
    batch, total = page_of(data)
    with_phone = sum(1 for c in batch if read_contact(c).phone)
    return {
        'ok': True, 'ms': _ms(started), 'error': None,
        'total': total, 'latest': len(batch), 'with_phone': with_phone,
    }


def _ms(started):
    return round((time.monotonic() - started) * 1000)
