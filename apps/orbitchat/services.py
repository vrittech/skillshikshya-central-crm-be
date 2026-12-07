"""Turn new Orbit chat contacts into CRM leads.

Only contacts created since the switch on Settings › Orbit chat was turned on
are read, and only those with a phone number become leads; one without a
number is read again on later runs, in case it shares one. A number that
matches a lead adds the course to that lead instead of making a
second one. Each contact handled is remembered (OrbitChatContact), so it is
handled once.
"""
import logging
import time
from collections import Counter
from datetime import timedelta

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.course.matching import match_or_create_course
from apps.lead.enquiries import add_enquiry, open_enquiry_for
from apps.lead.ledger import back_to_new
from apps.lead.models import Lead, LeadCourseInterest, LeadSource
from apps.lead.phones import phone_matches
from apps.orbitchat.client import OrbitChatError, contacts_since, orbitchat_config
from apps.orbitchat.contacts import read_contact
from apps.orbitchat.models import OrbitChatContact, OrbitChatSettings
from apps.workspace.context import workspace_or_default

logger = logging.getLogger(__name__)

# Every few minutes: contacts from the last 2 days. Nightly: the last 30 days,
# for anyone who shared a number later.
RECENT_DAYS = 2
RECHECK_DAYS = 30
LOCK_KEY = 'orbitchat:sync-lock'
LOCK_SECONDS = 10 * 60

CREATED, MATCHED, NO_PHONE, SEEN, FAILED = 'created', 'matched', 'no_phone', 'seen', 'failed'

CHANNEL_SOURCE_NAMES = {
    'instagram': 'Instagram',
    'facebook': 'Facebook',
    'messenger': 'Messenger',
    'whatsapp': 'WhatsApp',
    'tiktok': 'TikTok',
    'chat_widget': 'Chat Widget',
}
DEFAULT_SOURCE = 'Orbit chat'


def source_for(channel):
    name = CHANNEL_SOURCE_NAMES.get(channel or '', DEFAULT_SOURCE)
    return LeadSource.objects.filter(name__iexact=name).first() or LeadSource.objects.create(name=name)


COURSE_NAME_MAX = LeadCourseInterest._meta.get_field('course_name').max_length


def _add_course(lead, course_text, source, primary):
    if not course_text:
        return
    course, _ = match_or_create_course(course_text, create_unknown=False)
    if course is None and len(course_text) > COURSE_NAME_MAX:
        return  # free text, not a course name: a new lead keeps it in its notes
    name = course_text[:COURSE_NAME_MAX]
    if open_enquiry_for(lead, course, name):
        return
    add_enquiry(
        lead, course=course, course_name=name, source=source,
        is_primary=primary, interest_level='high',
    )
    if primary and course and lead.primary_course_id is None:
        lead.primary_course = course
        lead.save(update_fields=['primary_course', 'lead_score'])


def handle_contact(raw):
    """Make or match a lead for one Orbit chat contact. Returns what happened."""
    contact = read_contact(raw)
    if not contact.orbit_id or OrbitChatContact.objects.filter(orbit_id=contact.orbit_id).exists():
        return SEEN
    if not contact.phone:
        return NO_PHONE
    try:
        with transaction.atomic():
            source = source_for(contact.channel)
            existing = phone_matches(contact.phone).first()
            if existing is not None:
                back_to_new(existing)  # someone from the old sheet (Ledger) asking again
                _add_course(existing, contact.course, source, primary=False)
                OrbitChatContact.objects.create(orbit_id=contact.orbit_id, lead=existing)
                return MATCHED
            lead = Lead.objects.create(
                full_name=(contact.name or contact.phone)[:255],
                phone=contact.phone,
                email=contact.email[:254],
                address=contact.address,
                source=source,
                heard_from=source.name,
                notes=contact.course if len(contact.course) > COURSE_NAME_MAX else '',
                custom_data={'orbitchat_id': contact.orbit_id, 'orbitchat_channel': contact.channel},
            )
            _add_course(lead, contact.course, source, primary=True)
            OrbitChatContact.objects.create(orbit_id=contact.orbit_id, lead=lead, made_lead=True)
    except IntegrityError:
        return SEEN  # another run handled it a moment ago
    logger.info('Lead %s from Orbit chat contact %s', lead.reference_number, contact.orbit_id)
    return CREATED


def _record(error):
    OrbitChatSettings.objects.filter(workspace_id=workspace_or_default()).update(
        last_run_at=timezone.now(), last_error=error,
    )


def run_sync(days=RECENT_DAYS):
    """Read new contacts and make leads. Returns counts, or why it didn't run."""
    row = OrbitChatSettings.load()
    if row is None or not row.is_enabled:
        return {'status': 'off'}
    cfg = orbitchat_config()
    if not cfg.ready:
        _record('Save the Orbit chat email and password.')
        return {'status': 'error', 'error': 'Save the Orbit chat email and password.'}
    lock = f'{LOCK_KEY}:{workspace_or_default()}'
    if not cache.add(lock, 1, LOCK_SECONDS):
        return {'status': 'busy'}

    started = time.monotonic()
    counts = Counter()
    now = timezone.now()
    since = max(row.sync_from or now, now - timedelta(days=days))
    try:
        for raw in contacts_since(cfg, since):
            try:
                counts[handle_contact(raw)] += 1
            except Exception:
                logger.exception('Orbit chat contact %s could not be handled', raw.get('id'))
                counts[FAILED] += 1
    except OrbitChatError as exc:
        _record(exc.message)
        logger.warning('Orbit chat sync stopped: %s', exc.message)
        return {'status': 'error', 'error': exc.message, **_counts(counts), 'ms': _ms(started)}
    finally:
        cache.delete(lock)

    _record('')
    result = {'status': 'ok', **_counts(counts), 'ms': _ms(started)}
    if counts[CREATED] or counts[MATCHED]:
        logger.info('Orbit chat sync: %s', result)
    return result


def _counts(counts):
    return {key: counts[key] for key in (CREATED, MATCHED, NO_PHONE, SEEN, FAILED)}


def _ms(started):
    return round((time.monotonic() - started) * 1000)
