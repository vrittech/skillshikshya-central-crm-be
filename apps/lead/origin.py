"""Where a lead came from, in five groups, for the dashboard, lead list and follow-ups.

First match wins:

1. walk_in     - marked Visited office. Only these: a lead typed in by staff
                 is not a walk-in unless it is marked so.
2. counseling  - its source is an online counseling one ("Online counseling").
3. social      - its source is a social network or chat app (Facebook, Instagram,
                 Messenger, WhatsApp, TikTok...). Orbit chat names its sources so.
4. website     - its source is the website (the enroll form, the chat widget).
5. other       - anything else: referrals, calls, imports, no source.

The same rules run in SQL (origin_case, for filters and counts) and in Python
(lead_origin, for a lead already loaded). The patterns use only alternation,
`?`, `^` and `$`, which read the same in Postgres and Python.
"""
import re

from django.db.models import Case, CharField, Q, Value, When

WALK_IN, COUNSELING, SOCIAL, WEBSITE, OTHER = 'walk_in', 'counseling', 'social', 'website', 'other'
ORIGINS = (WALK_IN, COUNSELING, SOCIAL, WEBSITE, OTHER)
ORIGIN_CHOICES = [
    (WALK_IN, 'Walk-in'), (COUNSELING, 'Online counseling'), (SOCIAL, 'Social'),
    (WEBSITE, 'Website'), (OTHER, 'Other'),
]

COUNSELING_RE = r'counsel'
SOCIAL_RE = (
    r'facebook|instagram|messenger|whats ?app|tik ?tok|you ?tube|linked ?in|viber|twitter|social'
    r'|^fb$|^ig$|^meta'
)
WEBSITE_RE = r'web|site|chat widget|landing'


def origin_case(prefix=''):
    """The origin as an SQL expression on Lead, or on a model reaching it by `prefix` ('lead__')."""
    def q(**lookups):
        return Q(**{f'{prefix}{key}': value for key, value in lookups.items()})

    return Case(
        When(q(visited_office=True), then=Value(WALK_IN)),
        When(q(source__name__iregex=COUNSELING_RE), then=Value(COUNSELING)),
        When(q(source__name__iregex=SOCIAL_RE), then=Value(SOCIAL)),
        When(q(source__name__iregex=WEBSITE_RE), then=Value(WEBSITE)),
        default=Value(OTHER),
        output_field=CharField(),
    )


def lead_origin(lead):
    """The origin of a loaded lead: the annotation when the query added it, else the same rules."""
    annotated = getattr(lead, 'origin', None)
    if annotated:
        return annotated
    source = lead.source.name if lead.source_id else ''

    def matches(pattern):
        return bool(source) and re.search(pattern, source, re.IGNORECASE) is not None

    if lead.visited_office:
        return WALK_IN
    if matches(COUNSELING_RE):
        return COUNSELING
    if matches(SOCIAL_RE):
        return SOCIAL
    if matches(WEBSITE_RE):
        return WEBSITE
    return OTHER
