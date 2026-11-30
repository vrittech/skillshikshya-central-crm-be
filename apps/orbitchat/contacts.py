"""Read one Orbit chat contact into the fields a lead needs.

Orbit chat's contacts carry id, name, email, phone, address and the channel
they came from (channel_type), plus leads_fields: the answers the bot
collected, keyed by field. The course is the answer to a field whose key or
label mentions "course".
"""
import re
from dataclasses import dataclass

from apps.lead.phones import MIN_DIGITS, phone_key

PHONE_MAX = 20  # Lead.phone


@dataclass(frozen=True)
class OrbitContact:
    orbit_id: str
    name: str
    phone: str
    email: str
    address: str
    channel: str
    course: str


def _text(value):
    """A plain answer from a string, a number, a list (first answer) or a {label|value|name} dict."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, list):
        for item in value:
            text = _text(item)
            if text:
                return text
        return ''
    if isinstance(value, dict):
        for key in ('label', 'value', 'name', 'text'):
            text = _text(value.get(key))
            if text:
                return text
    return ''


def _first(contact, *keys):
    for key in keys:
        text = _text(contact.get(key))
        if text:
            return text
    return ''


def _answers(contact):
    """(key, label, value) for each collected answer."""
    for holder in ('leads_fields', 'leads_fields_typed', 'lead_fields'):
        fields = contact.get(holder)
        if isinstance(fields, dict):
            for key, value in fields.items():
                label = value.get('label', '') if isinstance(value, dict) else ''
                yield str(key), str(label or ''), value
        elif isinstance(fields, list):
            for item in fields:
                if isinstance(item, dict):
                    yield str(item.get('key', '')), str(item.get('label', '')), item


def _answer(contact, word):
    for key, label, value in _answers(contact):
        if word in key.lower() or word in label.lower():
            # A {label, value} field holds its answer in value; its label names the field.
            text = _text(value['value'] if isinstance(value, dict) and 'value' in value else value)
            if text:
                return text
    return ''


def _phone(raw):
    """The number as given, or '' when it has too few digits to be one."""
    raw = (raw or '').strip()
    if len(phone_key(raw)) < MIN_DIGITS:
        return ''
    if len(raw) > PHONE_MAX:
        raw = re.sub(r'[^\d+]', '', raw)[:PHONE_MAX]
    return raw


def _channel(contact):
    channel = contact.get('channel_type') or contact.get('channel') or contact.get('platform')
    if isinstance(channel, dict):
        channel = channel.get('type') or channel.get('channel_type') or channel.get('name')
    return channel.strip().lower() if isinstance(channel, str) else ''


def read_contact(contact):
    return OrbitContact(
        orbit_id=_first(contact, 'id', '_id', 'contact_id')[:64],
        name=_first(contact, 'name', 'full_name', 'display_name'),
        phone=_phone(_first(contact, 'phone', 'phone_number', 'mobile') or _answer(contact, 'phone')),
        email=_first(contact, 'email') or _answer(contact, 'email'),
        address=_first(contact, 'address') or _answer(contact, 'address'),
        channel=_channel(contact),
        course=_answer(contact, 'course') or _first(contact, 'notes'),
    )
