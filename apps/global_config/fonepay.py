"""Fonepay web payments: the signed address that sends a student to Fonepay,
the check of what Fonepay sends back, and Fonepay's own word on a payment.

How it goes (Fonepay web integration):
1. The student's browser goes to <host>/api/merchantRequest with the payment
   (PID, MD, PRN, AMT, CRN, DT, R1, R2, RU) and DV, an HMAC-SHA512 of those
   fields made with the merchant's secret key.
2. After paying, Fonepay sends the browser back to RU with PRN, PID, PS, RC,
   UID, BC, INI, P_AMT, R_AMT and DV, signed the same way.
3. The CRM asks Fonepay itself (verificationMerchant) before it records any
   money, so a made-up return address records nothing.

Test mode uses Fonepay's test site (dev-clientapi), with Fonepay's test merchant.
"""
import hashlib
import hmac
import json
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

LIVE_HOST = 'https://clientapi.fonepay.com'
TEST_HOST = 'https://dev-clientapi.fonepay.com'

REQUEST_FIELDS = ('PID', 'MD', 'PRN', 'AMT', 'CRN', 'DT', 'R1', 'R2', 'RU')
RETURN_FIELDS = ('PRN', 'PID', 'PS', 'RC', 'UID', 'BC', 'INI', 'P_AMT', 'R_AMT')
TIMEOUT = 20


class FonepayError(Exception):
    """Fonepay couldn't be asked, or its answer couldn't be read."""


@dataclass(frozen=True)
class FonepayConfig:
    merchant_code: str = ''
    secret_key: str = ''
    is_live: bool = False
    is_enabled: bool = False
    account_id: int | None = None

    @property
    def ready(self):
        """Everything is filled in, so payments can be checked."""
        return bool(self.merchant_code and self.secret_key and self.account_id)

    @property
    def takes_payments(self):
        """Students see Pay on the fee page."""
        return self.is_enabled and self.ready

    @property
    def host(self):
        return LIVE_HOST if self.is_live else TEST_HOST


def fonepay_config():
    """The current workspace's Fonepay settings."""
    from apps.global_config.models import FonepaySettings

    row = FonepaySettings.load()
    if row is None:
        return FonepayConfig()
    return FonepayConfig(
        merchant_code=row.merchant_code, secret_key=row.secret_key, is_live=row.is_live,
        is_enabled=row.is_enabled, account_id=row.account_id,
    )


def return_url():
    """Where Fonepay sends the student back. One address for every workspace:
    the PRN says which payment it is."""
    return settings.FRONTEND_URL.rstrip('/') + '/api/public/fonepay/return/'


def sign(secret_key, *fields):
    """Fonepay's DV: HMAC-SHA512 of the fields joined with commas, in capital hex."""
    message = ','.join(str(f) for f in fields)
    return hmac.new(secret_key.encode(), message.encode(), hashlib.sha512).hexdigest().upper()


def amount_text(amount):
    """5000 for whole rupees, 5000.50 otherwise: the same text is signed and sent."""
    amount = Decimal(amount).quantize(Decimal('0.01'))
    return str(amount.quantize(Decimal('1'))) if amount == amount.to_integral() else str(amount)


def to_amount(text):
    try:
        return Decimal(str(text).strip()).quantize(Decimal('0.01'))
    except (InvalidOperation, ValueError):
        return None


def _remark(text, limit):
    """R1/R2 must not be blank; commas would blur the signed text."""
    text = ' '.join(str(text or '').replace(',', ' ').split())[:limit]
    return text or 'N/A'


def payment_address(cfg, *, prn, amount, on_date, remark1, remark2):
    """The Fonepay page to send the student to, signed."""
    fields = {
        'PID': cfg.merchant_code,
        'MD': 'P',
        'PRN': prn,
        'AMT': amount_text(amount),
        'CRN': 'NPR',
        'DT': on_date.strftime('%m/%d/%Y'),
        'R1': _remark(remark1, 160),
        'R2': _remark(remark2, 50),
        'RU': return_url(),
    }
    fields['DV'] = sign(cfg.secret_key, *(fields[k] for k in REQUEST_FIELDS))
    return f'{cfg.host}/api/merchantRequest?{urlencode(fields)}'


def return_is_signed(cfg, params):
    """Fonepay signed what came back with the student, for this merchant."""
    given = str(params.get('DV', '')).strip().upper()
    if not given or not cfg.secret_key or params.get('PID') != cfg.merchant_code:
        return False
    expected = sign(cfg.secret_key, *(params.get(k, '') for k in RETURN_FIELDS))
    return hmac.compare_digest(expected, given)


def return_says_paid(params):
    return str(params.get('PS', '')).strip().lower() in ('true', 'success')


@dataclass(frozen=True)
class Verified:
    paid: bool
    amount: Decimal | None
    message: str


def _answer_fields(text):
    """Fonepay answers in XML (or JSON): its fields by name, lower case."""
    text = (text or '').strip()
    if text.startswith('{'):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise FonepayError("Fonepay's answer couldn't be read.") from exc
        return {str(k).lower(): '' if v is None else str(v) for k, v in data.items()}
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise FonepayError("Fonepay's answer couldn't be read.") from exc
    return {el.tag.split('}')[-1].lower(): (el.text or '').strip() for el in root.iter()}


def verify(cfg, *, prn, amount, uid):
    """Ask Fonepay whether payment `prn` of `amount` (Fonepay id `uid`) went through."""
    params = {'PRN': prn, 'PID': cfg.merchant_code, 'BID': '', 'AMT': amount_text(amount), 'UID': uid}
    params['DV'] = sign(cfg.secret_key, params['PID'], params['AMT'], params['PRN'], params['BID'], params['UID'])
    try:
        response = requests.get(
            f'{cfg.host}/api/merchantRequest/verificationMerchant', params=params, timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise FonepayError("Fonepay couldn't be reached.") from exc
    if response.status_code != 200:
        raise FonepayError(f'Fonepay answered {response.status_code}.')
    fields = _answer_fields(response.text)
    if 'success' not in fields:
        logger.warning('Fonepay verification answer without "success": %s', sorted(fields))
        raise FonepayError("Fonepay's answer couldn't be read.")
    code = fields.get('response_code', '').lower()
    paid = fields['success'].lower() == 'true' and code in ('', 'successful', 'success')
    return Verified(
        paid=paid,
        amount=to_amount(fields['txnamount']) if fields.get('txnamount') else None,
        message=(fields.get('message') or fields.get('response_code') or '')[:255],
    )
