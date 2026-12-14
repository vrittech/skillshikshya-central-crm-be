"""Bring the B2B team's four old Google Sheets into the B2B workspace (manage.py import_b2b_sheets).

The sheets: the call log (a tab per sector), the mail-merge contact lists,
the money sheet (training deals, mentor payments, sponsorships, CapCut IDs,
the Ilam trip) and the visit log (a tab per month). `read` turns them into a
Book of organizations and what happened with each; `save` writes it.

- One organization per name (b2b.name_key). A name already in B2B gets the
  sheets' rows added to it, and only its empty fields are filled. Names from
  the money, mail and visit sheets may match by a similar name; the report
  lists those, and ALIASES fixes the spellings that don't match.
- Nothing is sent: no emails, no notifications, no call minutes. Open
  browsers get one live update at the end.
- Everything made is listed in a manifest (ids per model), so `undo` can take
  it out again.
- Left out on purpose: the Master Class batches with their mentor fees and
  visits, and the LIVE STUDENTS list.
"""
import json
import re
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from apps.lead.b2b import ensure_b2b_setup, name_key
from apps.lead.followup_time import NEPAL
from apps.lead.models import (
    Expense, Lead, LeadAction, LeadCall, LeadContact, LeadStatus, Mentor, MentorCost, Sector, Training,
    TrainingPayment, Visit,
)
from apps.live import events
from apps.workspace.context import use_workspace

# The sheets, shared "anyone with the link" (--download).
SHEET_IDS = {
    'calls': '1Ps09RWV1_IIhVk79K1zZov9HLHWPrAaQCjJOXP4Tvpo',
    'mail': '1ha4l0A2hPzONW9nR8fRXbf4we68CLFUdifdYuAuMS3w',
    'money': '1OE2nsRKyENqJ-fyQ-EIECdkOkH7U6x3-UWUTYx9hoSc',
    'visits': '1S9YCiGKniWDJdOVyJo-2QCcO1Clq2RMW4LcqtG4axhA',
}
CALLER = 'Old sheets'
CALL_HOUR = time(11, 0)

# Spellings in the money, mail and visit sheets: name_key as written → name_key of the organization.
ALIASES = {
    'pheonix college': 'phoenix college',
    'kct': 'kathmandu college of technology',
    'padma shree college': 'padmashree college',
    'arc logi': 'arc logic',
    'himalayan white house': 'himalayan white house college',
    'himalayan white house international college': 'himalayan white house college',
    'meta horizon college': 'metahorizon college',
    'kuhs': 'kathmandu university high school',
    'subha shree collehe': 'subha shree college',
    'kct and swastik': 'kathmandu college of technology',
    'litmus cables': 'litmus',
}
# A "name" that is a column heading repeated inside a tab.
HEADER_WORDS = {'college', 'colleges', 'name', 'location', 'contact', 'remarks', 'number', 'organization'}
# Names never matched by a similar name: more than one organization fits.
KEEP_APART = {'himalayan college', 'sagarmatha engineering college'}
# Words that don't tell organizations apart: "Pinnacle College" is like
# "Pinnacle College, Lalitpur", but "Global College" is not like "Sai Global College".
GENERIC_WORDS = {
    'college', 'colleges', 'collage', 'campus', 'school', 'secondary', 'higher', 'international', 'national',
    'multiple', 'global', 'nepal', 'of', 'and', 'for', 'in', 'engineering', 'management', 'technology',
    'technical', 'institute', 'academy', 'education', 'educational', 'consultancy', 'consultant', 'group',
    'services', 'science', 'sciences', 'studies', 'university', 'hss', 'hs', 'bank', 'insurance',
    'municipality', 'rural', 'metropolitan', 'city', 'office', 'bachelors', 'bachelor', 'plus',
}
# Team names in the visit sheet as written → as the user's first name.
PEOPLE_ALIASES = {'umanaga': 'umanga', 'umangav': 'umanga', 'prabnab': 'pranav'}
NOT_A_PERSON = {'', '-', 'on office', 'on oficce', 'office', 'none', 'no', 'n/a', 'self'}
# Contact cells that hold a stray word, or a note about the organization, not a person.
NOT_A_NAME = {'remarks', 'mobile', 'ext', 'wp', 'only wp number', 'students', 'student', 'ward no', 'phone',
              'contact number', 'number', 'email'}
DESCRIPTION = re.compile(r'affiliated|constituent|\bprograms?\b|located at|main campus|teaching hospital'
                         r'|\braixa\b|\bwala\b|\b(?:college|campus|school)$', re.I)
DOMAIN = re.compile(r'^[\w-]+(?:\.[\w-]+)*\.(?:com|np|org|net|edu)(?:\.[a-z]{2})?$', re.I)
HONORIFICS = {'sir', 'mam', 'maam', 'madam', 'ji', 'miss', 'mr', 'mrs', 'ms', 'dr', 'er'}

# Call log tabs, most specific sector first: a name in two tabs keeps the first tab's sector.
# Columns are 0-based. remarks: one cell per call, " | " between calls; followups: later call dates.
CALL_TABS = [
    ('Bank', 'Bank', dict(name=0, address=[1], emails=[2], phones=[3], date=4, remarks=[5])),
    ('Insurance Company', 'Insurance', dict(
        name=0, extra={'Type': 1}, phones=[2], emails=[2, 3], website=4, date=5, remarks=[6])),
    ('Micro Finance', 'Microfinance', dict(name=0, address=[1], phones=[2], emails=[3], date=4, remarks=[5])),
    ('INGO  NGO', 'INGO / NGO', dict(name=0, phones=[1], emails=[2], remarks=[3], date=4)),
    ('Hotels', 'Hotel', dict(name=0, address=[1], extra={'Halls': 2}, phones=[3], emails=[3], date=4, remarks=[5])),
    ('Media', 'Media', dict(name=0, phones=[1], emails=[1], date=2, remarks=[3])),
    ('Internet Provider', 'Internet provider', dict(name=0, phones=[1, 2], emails=[2])),
    ('Professional Industry', 'Salon & beauty', dict(address=[0], name=1, phones=[2], date=3, remarks=[4])),
    ('Corporates', 'Corporate house', dict(
        name=1, extra={'Key sectors': 2}, phones=[3], emails=[4], date=5, remarks=[6])),
    ('consultancy', 'Consultancy', dict(name=0, phones=[1], date=2, remarks=[3])),
    ('consultancy in kathmandu', 'Consultancy', dict(
        website=0, name_from_website=True, emails=[1], phones=[2], date=3, remarks=[4])),
    ('technical collegs', 'Technical college', dict(
        name=0, extra={'Programs': 1}, phones=[2], person=3, emails=[4], remarks=[5], date=7)),
    ('CTEVT Colleges', 'Technical college', dict(name=0, address=[1], phones=[2])),
    ('+2 College', '+2 College', dict(name=1, phones=[2], emails=[3], date=4, remarks=[5])),
    ('OTJ', 'College', dict(
        name=0, phones=[1], person=2, emails=[3], remarks=[4], date=5, mailed=6, followups=[7, 8, 9],
        city_rows=True)),
    ('MBAMBS', 'College', dict(name=0, phones=[1], person=2, emails=[3], remarks=[4])),
    ('Colleges', 'College', dict(
        name=0, phones=[1], person=2, emails=[3], remarks=[4], mailed=5, date=6, followups=[7, 8, 9, 10],
        city_rows=True)),
    ('2-program-colleges', 'College', dict(name=0, phones=[1], emails=[2], date=3, remarks=[4])),
    ('Tech Company', 'Tech company', dict(
        name=0, website=1, address=[2], phones=[3], emails=[5], date=6, remarks=[4, 7], followups=[7, 8, 9, 10])),
    ('Sheet1', 'Tech company', dict(
        name=1, address=[2], phones=[3], emails=[4, 6], person=5, remarks=[7], date=8, year=2024)),
    ('COMPANY', 'Company', dict(
        phones=[0, 4], person=4, name=1, website=2, emails=[3], remarks=[5], mailed=6, date=7,
        # Further down: rows found on websites (address, ['emails'], ['numbers'], note), no name.
        scraped=dict(website=0, name_from_website=True, emails=[1], phones=[2], remarks=[3]))),
]
MAIL_TABS = {
    # tab: (sector, name, first, last, company, email, phone, designation, sent, no_email)
    'Company': ('Company', 0, 1, 2, 4, 5, 6, 7, 8, None),
    'COLLEGES': ('College', 0, 1, 2, 4, 5, 6, 7, 8, 9),
}
SKIPPED_TABS = {'LIVE STUDENTS', 'AD Distributor', 'Influncer', 'Master Class', 'master class', 'Sheet26',
                'MOU Signed college'}

# What a call ended with, from the words of its note (b2b.OUTCOMES), first match wins.
OUTCOME_WORDS = [
    ('Not interested', ('not interested', 'no need', 'interest chaina', 'interested chaina', 'not intrested')),
    ('Number not registered', ('not registered', 'wrong number', 'register garya chaina', 'register garyeko chaina',
                               'out of service', 'no such number')),
    ('Switched off', ('switched off', 'switch off', 'switchoff', 'subscriber not available')),
    ('Meeting fixed', ('meeting fixed', 'meeting garne', 'meeting set', 'meet garne')),
    ('Wants proposal', ('proposal', 'send the details', 'mail garnu', 'mail garinus')),
    ('Busy', ('busy',)),
    ('Call not received', ('not received', 'not recieved', 'not picked', 'not receive', 'didnt ans', "didn't ans",
                           'no answer', 'not answered', 'call lagena', 'samparka huna sakena', 'not reachable',
                           'call hung up', 'did not pick')),
    ('Call later', ('call later', 'pachi call', 'call after', 'later', 'bholi', 'tomorrow', 'next week')),
]
KINDS = {'meeting': 'meeting', 'workshop': 'workshop', 'training': 'training', 'traning': 'training',
         'mou': 'mou', 'stall': 'stall'}
MODES = {'physical': 'physical', 'physcial': 'physical', 'online': 'online', 'on-office': 'our_office',
         'on office': 'our_office', 'office': 'our_office'}

# ---------------------------------------------------------------- reading cells

JUNK = {'', 'n/a', 'na', 'none', '-', '--', '#error!', '#value!', '[]', '.', 'nil', '…', '...', '/'}
DEVANAGARI_DIGITS = str.maketrans('०१२३४५६७८९', '0123456789')
EARLIEST, LATEST = date(2024, 1, 1), date(2027, 12, 31)
ORDINAL = re.compile(r'(\d+)(st|nd|rd|th)\b', re.I)
EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
BAD_EMAILS = {'ex@abc.xyz'}
PHONE_SPLIT = re.compile(r'[,/|;\n]|\s{2,}|\bext\.?\b|\bextension\b', re.I)
PHONE_RUN = re.compile(r'\+?\d[\d\s().\-]*\d')
URL = re.compile(r'(?:https?://)?(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/[^\s|]*)?', re.I)
MONEY = re.compile(r'-?\d[\d,]*(?:\.\d+)?')
HOURS = re.compile(r'(\d+(?:\.\d+)?)\s*(?:hrs?|hours?)\b|^\s*(\d+(?:\.\d+)?)\s*$', re.I)


def filled(value):
    return value is not None and str(value).strip() != ''


def cell(row, i):
    return row[i] if i is not None and i < len(row) else None


def text(value):
    """A cell as one line of text, '' for empty or junk. Dates are not text."""
    if value is None or isinstance(value, (datetime, date)):
        return ''
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    s = ' '.join(str(value).replace('\xa0', ' ').split())
    return '' if s.lower() in JUNK else s


def day(value, year=None):
    """A cell as a date in the sheets' years, else None. `year` for "18th Oct"."""
    found = None
    if isinstance(value, datetime):
        found = value.date()
    elif isinstance(value, date):
        found = value
    elif isinstance(value, str):
        s = ' '.join(ORDINAL.sub(r'\1', value).replace(',', ' ').replace('Sept', 'Sep').split())
        for fmt in ('%d/%m/%Y', '%d %B %Y', '%d %b %Y', '%Y-%m-%d', '%B %d %Y', '%b %d %Y'):
            try:
                found = datetime.strptime(s, fmt).date()
                break
            except ValueError:
                continue
        if found is None and year:
            for fmt in ('%d %b %Y', '%d %B %Y'):
                try:
                    found = datetime.strptime(f'{s} {year}', fmt).date()
                    break
                except ValueError:
                    continue
    return found if found and EARLIEST <= found <= LATEST else None


def amount(value):
    """A cell as rupees ("Rs. 5,800", 3150.0), else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return Decimal(str(round(value, 2)))
    if isinstance(value, str):
        m = MONEY.search(value.replace('Rs.', ' ').replace('Rs', ' '))
        if m:
            try:
                return Decimal(m.group().replace(',', ''))
            except InvalidOperation:
                return None
    return None


def hours_of(value):
    """Hours from 35.0, "12hrs", "36hr each", "10 days | 20 hrs"; None for "1month"."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return Decimal(str(value)) if 0 < value < 1000 else None
    for m in HOURS.finditer(str(value or '')):
        found = m.group(1) or m.group(2)
        return Decimal(found)
    return None


def phone_number(digits):
    """Digits as a Nepal number (98XXXXXXXX, 01-XXXXXXX, 0XX-XXXXXX), '' when it isn't one.
    Excel dropped the 0 of landlines saved as numbers: 14794142 is 01-4794142."""
    if digits.startswith('977') and len(digits) >= 11:
        digits = digits[3:]
    n = len(digits)
    if n == 11 and digits[0] == '0' and digits[1:3] in ('98', '97', '96'):
        digits, n = digits[1:], 10
    if n == 10 and digits[:2] in ('98', '97', '96'):
        return digits
    if n == 9 and digits.startswith('01'):
        return f'01-{digits[2:]}'
    if n == 9 and digits.startswith('0'):
        return f'{digits[:3]}-{digits[3:]}'
    if n == 8 and digits.startswith('1'):
        return f'01-{digits[1:]}'
    if n == 8 and not digits.startswith('0'):
        return f'0{digits[:2]}-{digits[2:]}'
    if n == 7:
        return digits
    return ''


def phones(*values):
    """Every phone number in these cells, once each, in order."""
    out = []
    for value in values:
        if value is None or isinstance(value, (datetime, date, bool)):
            continue
        found = []
        if isinstance(value, (int, float)):
            if value > 0:
                found.append(phone_number(str(int(value))))
        else:
            s = str(value).translate(DEVANAGARI_DIGITS).replace('‑', '-').replace('–', '-')
            for part in PHONE_SPLIT.split(s):
                for run in PHONE_RUN.findall(part or ''):
                    digits = re.sub(r'\D', '', run)
                    if len(digits) > 13 and ' ' in run.strip():
                        found += [phone_number(re.sub(r'\D', '', p)) for p in run.split()]
                    else:
                        found.append(phone_number(digits))
        for number in found:
            if number and number not in out:
                out.append(number)
    return out


def emails(*values):
    """Every email address in these cells, lower case, once each."""
    out = []
    for value in values:
        if not isinstance(value, str):
            continue
        for found in EMAIL.findall(value):
            address = found.strip('.').lower()
            if address in BAD_EMAILS or address in out or len(address) > 254:
                continue
            try:
                validate_email(address)
            except ValidationError:
                continue
            out.append(address)
    return out


def website(value):
    s = EMAIL.sub(' ', text(value))
    s = re.sub(r'^(website|web)\s*:\s*', '', s, flags=re.I)
    m = URL.search(s)
    return m.group().rstrip('/.,')[:255] if m else ''


def host_name(url):
    """dreamintconsultancy.com from http://www.dreamintconsultancy.com/about."""
    host = re.sub(r'^https?://', '', url, flags=re.I).split('/')[0]
    return re.sub(r'^www\.', '', host, flags=re.I)


def org_name(value):
    """An organization's name as written, without phone numbers or emails typed into it."""
    name = PHONE_RUN.sub(lambda m: ' ' if len(re.sub(r'\D', '', m.group())) >= 7 else m.group(), EMAIL.sub(' ', text(value)))
    name = ' '.join(name.split()).strip(' -,.:;|')
    key = name_key(name)
    if not key or key in HEADER_WORDS or not re.search(r'[^\W\d_]', name):
        return ''
    return name[:255]


def distinctive(key):
    return {w for w in key.split() if w not in GENERIC_WORDS and len(w) > 1}


def alike(written, other):
    """Name keys of one organization: they share a word of their own, and
    either every word written is in the other ("Pinnacle College" is "Pinnacle
    College, Lalitpur") or the words written on top are general ("PCPS College"
    is "PCPS", "Padma Kanya College" is not "Padma College")."""
    words, others = set(written.split()), set(other.split())
    if not distinctive(' '.join(words & others)):
        return False
    if words <= others:
        return True
    return others <= words and all(w in GENERIC_WORDS or len(w) <= 2 or w.isdigit() for w in words - others)


def not_a_person(name):
    """'' for a person's name; 'note' for text to keep on the organization (a description,
    a call note); 'drop' for a stray word, a number or a web address."""
    key = name_key(name)
    if not key or not re.search(r'[^\W\d_]', key) or key in NOT_A_NAME or DOMAIN.match(name):
        return 'drop'
    if DESCRIPTION.search(name) or outcome_of(name) or len(name) > 60 or len(name.split()) > 6:
        return 'note'
    return ''


def person_words(name):
    return [w for w in name_key(name).split() if w not in HONORIFICS]


def same_person(have, new):
    """"Bijay", "Bijay Sir" and "Bijay Mishra" are one person; "Sudip Karki" and
    "Sudip Bajgain" are two."""
    if not have or not new or have[0] != new[0]:
        return False
    return set(have) <= set(new) or set(new) <= set(have)


# ---------------------------------------------------------------- what the sheets hold

@dataclass
class Person:
    name: str
    designation: str = ''
    phones: list = field(default_factory=list)
    emails: list = field(default_factory=list)
    no_email: bool = False
    notes: list = field(default_factory=list)


@dataclass
class Call:
    day: date
    notes: str = ''
    outcome: str = ''
    phone: str = ''


@dataclass
class Org:
    key: str
    name: str
    sector: str = ''
    lead: Lead = None  # already in B2B
    phones: list = field(default_factory=list)
    emails: list = field(default_factory=list)
    website: str = ''
    address: str = ''
    notes: list = field(default_factory=list)
    people: dict = field(default_factory=dict)
    calls: list = field(default_factory=list)
    tabs: list = field(default_factory=list)
    emailed: bool = False
    days: list = field(default_factory=list)

    def add(self, *, phones_=(), emails_=(), site='', address='', note=''):
        self.phones += [p for p in phones_ if p not in self.phones]
        self.emails += [e for e in emails_ if e not in self.emails]
        self.website = self.website or site
        self.address = self.address or address
        if note and note not in self.notes:
            self.notes.append(note)

    def person(self, found):
        """Add a contact person, merged with one of the same name ("Bijay", "Bijay Sir" and
        "Bijay Mishra" are one person). A cell that holds a note or a stray word is kept on
        the organization instead."""
        name = ' '.join(found.name.split()).strip(' -,:;.')
        if '|' in name:
            name, _, title = name.partition('|')
            name, found.designation = name.strip(), (found.designation or title.strip())[:255]
        found.emails += [e for e in emails(name) if e not in found.emails]
        name = ' '.join(EMAIL.sub(' ', name).split()).strip(' -,:;.')
        if DESCRIPTION.search(name) and name.split()[-1].casefold() in ('college', 'campus', 'school') \
                and re.fullmatch(r'[^\W\d_]+(?: [^\W\d_]+){1,3}', found.designation or ''):
            name, found.designation = found.designation, ''  # "Himalayan darshan college, Jiwan Niraoul"
        what = not_a_person(name)
        if what:
            note = ', '.join(t for t in (name, found.designation) if t) if what == 'note' else ''
            self.add(phones_=found.phones, emails_=found.emails, note=note)
            return None
        found.name = name
        words = person_words(name)
        have = next((p for p in self.people.values() if same_person(person_words(p.name), words)), None)
        if have is None:
            self.people[name_key(name)] = found
            return found
        if len(words) > len(person_words(have.name)):
            have.name = name
        have.designation = have.designation or found.designation
        have.phones += [p for p in found.phones if p not in have.phones]
        have.emails += [e for e in found.emails if e not in have.emails]
        have.no_email = have.no_email or found.no_email
        have.notes += [n for n in found.notes if n not in have.notes]
        return have


@dataclass
class VisitRow:
    org: Org
    day: date
    kind: str
    mode: str
    met: str
    person: Person
    notes: str
    team: list
    riders: list


@dataclass
class TrainingRow:
    org: Org
    title: str
    hours: Decimal
    amount: Decimal
    vat: str
    status: str
    end: date
    person: Person
    notes: list
    received: Decimal
    tds: Decimal
    paid_on: date
    costs: list = field(default_factory=list)
    payments: list = field(default_factory=list)  # (date, amount, tds, note)
    expenses: list = field(default_factory=list)


@dataclass
class CostRow:
    org: Org
    topic: str
    mentor: str
    hours: Decimal
    in_house: bool
    amount: Decimal
    fuel: Decimal
    estimate: Decimal
    paid_on: date
    note: str


@dataclass
class ExpenseRow:
    day: date
    category: str
    title: str
    amount: Decimal
    org: Org = None
    vendor: str = ''
    spent_by: str = ''
    note: str = ''


class Book:
    """Everything read from the sheets, before anything is saved."""

    def __init__(self, existing=(), users=()):
        self.orgs = {}
        self.existing = {}
        for lead in existing:
            self.existing.setdefault(name_key(lead.full_name), lead)
        self.users = list(users)
        self.visits, self.trainings, self.costs, self.expenses = [], [], [], []
        self.mentors = {}  # name key -> dict
        self.skipped = Counter()
        self.similar = []  # (written, matched)
        self.unknown_people = Counter()

    # Organizations --------------------------------------------------------

    def org(self, name, sector='', *, tab='', similar=False):
        name = org_name(name)
        if not name:
            return None
        key = name_key(name)
        key = ALIASES.get(key, key)
        if not key:
            return None
        found = self.orgs.get(key)
        if found is None and similar and '|' in name:
            for part in name.split('|'):
                part_key = name_key(part)
                if part_key in self.orgs or part_key in self.existing:
                    return self.org(part, sector, tab=tab)
        if found is None and similar and key not in KEEP_APART:
            found = self._alike(key, name)
        if found is None:
            found = Org(key=key, name=name, lead=self.existing.get(key))
            self.orgs[key] = found
        if sector and not found.sector:
            found.sector = sector
        if tab and tab not in found.tabs:
            found.tabs.append(tab)
        return found

    def _alike(self, key, name):
        keys = [k for k in self.orgs if alike(key, k)]
        keys += [k for k in self.existing if k not in self.orgs and alike(key, k)]
        if not keys:
            return None
        best = min(keys, key=lambda k: (abs(len(k.split()) - len(key.split())), len(k), k))
        if best not in self.orgs:
            lead = self.existing[best]
            self.orgs[best] = Org(key=best, name=lead.full_name, lead=lead)
        found = self.orgs[best]
        self.similar.append((name, found.name))
        return found

    # People on the team ---------------------------------------------------

    def team(self, value, *, count=True):
        """(users, names): the users named in a "Pranav & Umanga" cell, and how
        many names it has. Names with no user are counted for the report."""
        found, names = [], 0
        for raw in re.split(r'[&,/+]|\band\b', text(value), flags=re.I):
            word = raw.strip().casefold()
            if word in NOT_A_PERSON:
                continue
            names += 1
            first = PEOPLE_ALIASES.get(word.split()[0], word.split()[0])
            matches = [u for u in self.users if (u.name or '').strip().casefold().split()[:1] == [first]]
            if len(matches) == 1:
                if matches[0] not in found:
                    found.append(matches[0])
            elif count:
                self.unknown_people[raw.strip().title()] += 1
        return found, names

    def user_named(self, value):
        users, _ = self.team(value, count=False)
        return users[0] if users else None


# ---------------------------------------------------------------- the call log

def people_in(value, *, designation=''):
    """Contact people written in one cell: "Bipul Manandhar, Program Manager / Kesh…",
    "9841173386-Santosh rijal". Long sentences are not people."""
    if value is None or isinstance(value, (datetime, date)):
        return []
    found = []
    for part in re.split(r'\s/\s|\||\n', str(value)):
        part_phones, part_emails = phones(part), emails(part)
        rest = PHONE_RUN.sub(' ', EMAIL.sub(' ', part))
        rest = re.sub(r'\((.*?)\)', r', \1', rest)
        rest = ' '.join(rest.replace('_', ' ').split()).strip(' -,:;.')
        if not re.search(r'[^\W\d_]', rest):
            rest = ''
        name, title = rest, designation
        for sep in (',', ' - ', '-'):
            if sep in rest:
                name, _, title = rest.partition(sep)
                name, title = name.strip(' -,'), (title.strip(' -,') or designation)
                break
        if len(name) > 60 or len(name.split()) > 6:
            continue
        if name:
            found.append(Person(name=name[:255], designation=title[:255], phones=part_phones, emails=part_emails))
    return found


def outcome_of(note):
    """The outcome of a call note; for "busy | send the proposal" the latest part decides."""
    for part in reversed(note.casefold().split('|')):
        for outcome, words in OUTCOME_WORDS:
            if any(w in part for w in words):
                return outcome
    return ''


def is_place(value):
    """A one-cell row naming a city ("Biratnagar", "Dharan"), not an organization."""
    words = text(value).split()
    return 0 < len(words) <= 3 and not set(name_key(text(value)).split()) & ORG_WORDS


ORG_WORDS = {'college', 'campus', 'school', 'academy', 'institute', 'university', 'hss', 'group', 'bank', 'company'}


def _parts(row, cols):
    """Each call's note: the cells' text split at "|"."""
    parts = []
    for i in cols or ():
        for piece in str(text(cell(row, i))).split('|'):
            piece = piece.strip(' /')
            if piece and piece.casefold() not in JUNK:
                parts.append(piece)
    return parts


def read_call_tab(book, tab, sector, spec, rows):
    city = ''
    for row in rows[1:]:
        if spec.get('city_rows') and sum(filled(c) for c in row) == 1 and is_place(cell(row, spec['name'])):
            city = text(cell(row, spec['name']))
            continue
        if spec.get('scraped') and website(cell(row, 0)) and (
                not text(cell(row, 1)) or text(cell(row, 1)).startswith('[')):
            read_call_row(book, tab, sector, spec['scraped'], row, city)
            continue
        read_call_row(book, tab, sector, spec, row, city)


def read_call_row(book, tab, sector, spec, row, city=''):
    """One organization row of a call log tab."""
    site = website(cell(row, spec.get('website')))
    if spec.get('name_from_website'):
        name = host_name(site) if site else ''
    else:
        name = org_name(cell(row, spec['name']))
    if not name or not re.search(r'[^\W\d_]', name):
        book.skipped[f'{tab}: no usable name'] += 1
        return
    org = book.org(name, sector, tab=tab)
    values = [cell(row, i) for i in spec.get('phones', [])]
    mails = [cell(row, i) for i in spec.get('emails', [])]
    address = ', '.join(t for t in (text(cell(row, i)) for i in spec.get('address', [])) if t) or city
    org.add(phones_=phones(*values), emails_=emails(*mails), site=site, address=address[:500])
    for label, i in spec.get('extra', {}).items():
        if text(cell(row, i)):
            org.add(note=f'{label}: {text(cell(row, i))}')
    if spec.get('person') is not None:
        for person in people_in(cell(row, spec['person'])):
            org.person(person)

    parts = [p for p in _parts(row, spec.get('remarks')) if p.casefold() not in ('mailed', 'mail sent')]
    if any(text(cell(row, i)).casefold() in ('mailed', 'mail sent') for i in spec.get('remarks', [])):
        org.emailed = True
    mailed = cell(row, spec.get('mailed'))
    if (isinstance(mailed, str) and mailed.strip().casefold() == 'yes') or day(mailed):
        org.emailed = True
    first = day(cell(row, spec.get('date')), spec.get('year'))
    later = sorted({d for d in (day(cell(row, i)) for i in spec.get('followups', [])) if d})
    slots = ([first] if first else []) + [d for d in later if not first or d > first]
    if slots:
        for n, when in enumerate(slots):
            note = parts[n] if n < len(parts) else ''
            if n == len(slots) - 1 and len(parts) > len(slots):
                note = ' | '.join(parts[n:])
            org.calls.append(Call(day=when, notes=note, outcome=outcome_of(note),
                                  phone=org.phones[0] if org.phones else ''))
            org.days.append(when)
    elif parts:
        org.add(note=f'Call notes: {" | ".join(parts)}')


def read_government(book, rows):
    """Government: a list of municipalities, Lalitpur's ward offices, Kathmandu's ward IT
    officers, Tarkeshwar's people, Bhaktapur's IT officers by ward, then district lists
    (names in Nepali)."""
    sector, tab = 'Government', 'Government'
    mode, district, ward_org, people_org = 'list', '', None, None
    for n, row in enumerate(rows):
        first = text(cell(row, 0))
        if sum(filled(c) for c in row) == 1 and first:
            district, mode, people_org = first, 'districts', None
            if re.search(r'nagarpalika|municipality', first, re.I):
                mode = 'people'
            continue
        if first == 'Ward No.':
            city = book.org(f"{district.replace('Kathamndu', 'Kathmandu')} Metropolitan City", sector, tab=tab)
            mode, ward_org = ('it-wards' if text(cell(row, 1)) == 'IT Officer Name' else 'wards'), city
            continue
        if first == 'Municipality':
            mode = 'officers'
            continue
        if mode == 'wards' and isinstance(cell(row, 0), (int, float)):
            ward = int(cell(row, 0))
            place = text(cell(row, 1))
            ward_org.add(address=district)
            for name_col, phone_col, role in ((2, 3, 'Chairperson'), (4, 5, 'Secretary'), (6, 7, 'Technical officer')):
                name = text(cell(row, name_col))
                if name:
                    title = f'Ward {ward} {role}' + (f', {place}' if place else '')
                    ward_org.person(Person(name=name, designation=title, phones=phones(cell(row, phone_col))))
            office = phones(cell(row, 8))
            if office:
                ward_org.add(note=f'Ward {ward} office: {", ".join(office)}')
            continue
        if mode == 'it-wards' and isinstance(cell(row, 0), (int, float)):
            _it_ward(ward_org, row)
            continue
        if mode == 'people':
            if first:
                people_org = people_org or book.org(district, sector, tab=tab)
                people_org.person(Person(name=first, designation=text(cell(row, 1))[:255],
                                         emails=emails(cell(row, 2)), phones=phones(cell(row, 3))))
                if text(cell(row, 4)):
                    people_org.add(note=f'{first}: {text(cell(row, 4))}')
            continue
        if not first or not re.search(r'[^\W\d_]', first):
            continue
        org = book.org(first, sector, tab=tab)
        if org is None:
            continue
        if n == 0 or mode == 'list':
            org.add(phones_=phones(cell(row, 2)), emails_=emails(cell(row, 3), cell(row, 4)),
                    site=website(cell(row, 4)), address=text(cell(row, 1)))
            continue
        phone = ''
        if mode == 'officers' and not website(cell(row, 1)):
            org.add(phones_=phones(cell(row, 3)), emails_=emails(cell(row, 5)), address=text(cell(row, 2)))
            officer = text(cell(row, 4))
            if officer:
                org.person(Person(name=officer, designation='IT officer', phones=phones(cell(row, 6)),
                                  emails=emails(cell(row, 5))))
            dates, notes = [day(c) for c in row[7:]], [text(c) for c in row[7:] if text(c)]
        else:  # a district list: office, website, "name | post", email, phone, remark, call date
            org.add(site=website(cell(row, 1)), emails_=emails(cell(row, 3)), address=district)
            officer_phones = phones(cell(row, 4))
            if text(cell(row, 2)):
                org.person(Person(name=text(cell(row, 2)), phones=officer_phones, emails=emails(cell(row, 3))))
            else:
                org.add(phones_=officer_phones)
            phone = officer_phones[0] if officer_phones else ''
            dates, notes = [day(c) for c in row[5:]], [text(c) for c in row[5:] if text(c)]
        when = next((d for d in dates if d), None)
        note = ' | '.join(notes)
        if when:
            org.calls.append(Call(day=when, notes=note, outcome=outcome_of(note),
                                  phone=phone or (org.phones[0] if org.phones else '')))
            org.days.append(when)
        elif note:
            org.add(note=f'Call notes: {note}')


def _it_ward(city, row):
    """Kathmandu: ward, IT officer, (a second ward column, one off), numbers, remark, call date.
    The numbers cell can name other people: "9841793448 -Nirajan Bikram Basnet-Sachib"."""
    ward = int(cell(row, 0))
    officer = text(cell(row, 1))
    person = city.person(Person(name=officer, designation=f'Ward {ward} IT officer')) if officer else None
    if text(cell(row, 2)) == 'Ward No.':  # the second half's header
        return
    numbers = cell(row, 3)
    found = phones(numbers)
    named = people_in(numbers) if re.search(r'[^\W\d_]', text(numbers)) else []
    for other in named:
        other.designation = f'Ward {ward} {other.designation}'.strip()[:255]
        city.person(other)
    theirs = {p for other in named for p in other.phones}
    rest = [p for p in found if p not in theirs]
    if person:
        person.phones += [p for p in rest if p not in person.phones]
    else:
        city.add(phones_=rest)
    remark, when = text(cell(row, 4)), day(cell(row, 5))
    note = f'Ward {ward}: {remark}' if remark else f'Ward {ward}'
    if when:
        city.calls.append(Call(day=when, notes=note, outcome=outcome_of(remark), phone=found[0] if found else ''))
        city.days.append(when)
    elif remark:
        city.add(note=note)


# ---------------------------------------------------------------- the mail lists

def read_mail(book, tabs):
    for tab, (sector, name_i, first_i, last_i, company_i, email_i, phone_i, title_i, sent_i, flag_i) in MAIL_TABS.items():
        for row in tabs.get(tab, [])[1:]:
            company = org_name(cell(row, company_i))
            if not company:
                book.skipped[f'{tab}: no organization'] += 1
                continue
            org = book.org(company, sector, tab=f'Mail: {tab}', similar=True)
            name = text(cell(row, name_i)) or ' '.join(t for t in (text(cell(row, first_i)), text(cell(row, last_i))) if t)
            sent = day(cell(row, sent_i))
            person = Person(
                name=name[:255], designation=text(cell(row, title_i))[:255],
                phones=phones(cell(row, phone_i)), emails=emails(cell(row, email_i)),
                no_email='do not send' in text(cell(row, flag_i)).casefold(),
                notes=[f'Mail merge email sent on {sent:%d %b %Y}'] if sent else [],
            )
            if sent:
                org.emailed = True
                org.days.append(sent)
            if person.name:
                org.person(person)
            else:
                org.add(phones_=person.phones, emails_=person.emails)
    for row in tabs.get('colleges 2', [])[1:]:
        company = org_name(cell(row, 0))
        if not company:
            continue
        org = book.org(company, 'College', tab='Mail: colleges 2', similar=True)
        sent = day(cell(row, 4))
        found = people_in(cell(row, 2)) or [Person(name='')]
        found[0].phones += phones(cell(row, 1))
        found[0].emails += emails(cell(row, 3))
        if sent:
            org.emailed = True
            org.days.append(sent)
            found[0].notes.append(f'Mail merge email sent on {sent:%d %b %Y}')
        if found[0].name:
            org.person(found[0])
        else:
            org.add(phones_=found[0].phones, emails_=found[0].emails)
    for row in tabs.get('Mentors', [])[1:]:
        name = text(cell(row, 0)) or ' '.join(t for t in (text(cell(row, 1)), text(cell(row, 2))) if t)
        if name:
            book.mentors.setdefault(name_key(name), {'name': name, 'in_house': False})
            mentor = book.mentors[name_key(name)]
            mentor.update(email=(emails(cell(row, 5)) or [''])[0], phone=(phones(cell(row, 6)) or [''])[0],
                          courses=text(cell(row, 4)))


# ---------------------------------------------------------------- the visit log

def read_visits(book, tabs):
    for tab, rows in tabs.items():
        if tab in SKIPPED_TABS or not rows or text(cell(rows[0], 0)).casefold() != 'date':
            continue
        for row in rows[1:]:
            when = day(cell(row, 0))
            name = org_name(cell(row, 1))
            if not when or not name:
                book.skipped[f'Visits {tab}: no date or organization'] += 1
                continue
            sector = 'College' if re.search(r'college|campus|school|academy|institute', name, re.I) else ''
            org = book.org(name, sector, tab=f'Visits: {tab}', similar=True)
            met = text(cell(row, 2))
            person = None
            for found in people_in(cell(row, 2)):
                person = org.person(found)
            kind = KINDS.get(text(cell(row, 4)).casefold(), 'other' if text(cell(row, 4)) else 'meeting')
            mode = MODES.get(text(cell(row, 5)).casefold(), 'physical')
            team_cell, ride_cell = cell(row, 6), cell(row, 8) if filled(cell(row, 8)) else cell(row, 7)
            (team, named), (riders, rode) = book.team(team_cell), book.team(ride_cell)
            notes = text(cell(row, 3))
            if len(team) < named:
                notes = f'{notes}\nTeam: {text(team_cell)}'.strip()
            if len(riders) < rode:
                notes = f'{notes}\nRode: {text(ride_cell)}'.strip()
            book.visits.append(VisitRow(org=org, day=when, kind=kind, mode=mode, met=met[:255], person=person,
                                        notes=notes, team=team, riders=riders))
            org.days.append(when)


# ---------------------------------------------------------------- the money sheet

def _header(rows, first):
    for n, row in enumerate(rows):
        if text(cell(row, 0)).casefold() == first.casefold():
            return n
    return None


def _tail(row, start):
    """The cells from `start` on, sorted: (texts, dates, status)."""
    cells = [c for c in row[start:] if filled(c)]
    status = ''
    for i in range(len(cells) - 1, max(len(cells) - 3, -1), -1):
        if text(cells[i]).casefold() in ('completed', 'pending', 'running', 'cancelled', 'confirmed'):
            status = text(cells.pop(i))
            break
    dates = [day(c) for c in cells if day(c)]
    texts = [text(c) for c in cells if text(c) and not day(c)]
    return texts, dates, status


def read_trainings(book, rows):
    top = _header(rows, 'S.N')
    for row in rows[(top or 0) + 1:]:
        name = org_name(cell(row, 1))
        if not name or top is None:
            continue
        org = book.org(name, '', tab='Money: trainings', similar=True)
        vat_word = text(cell(row, 5)).casefold()
        vat = 'included' if vat_word.startswith('incl') else 'excluded' if vat_word.startswith('ex') else 'none'
        texts, dates, status = _tail(row, 10)
        contact_text = text(cell(row, 10))
        person = None
        if contact_text and not day(cell(row, 10)):
            found = people_in(contact_text)
            if found:
                found[0].phones += [p for p in phones(cell(row, 11)) if p not in found[0].phones]
                person = org.person(found[0])
            texts = [t for t in texts if t != contact_text and not (phones(t) and len(t) < 30)]
        hours = hours_of(cell(row, 3))
        notes = [t for t in texts if t]
        if hours is None and text(cell(row, 3)):
            notes.insert(0, f'Hours: {text(cell(row, 3))}')
        end = day(cell(row, 9))
        follow = dates[-1] if dates else None
        started = 'start' in ' '.join(notes).casefold()
        training = TrainingRow(
            org=org, title=text(cell(row, 2))[:255] or 'Training', hours=hours,
            amount=amount(cell(row, 4)) or Decimal('0'), vat=vat,
            status='completed' if status.casefold() == 'completed' else ('running' if started else 'confirmed'),
            end=end, person=person, notes=notes, received=amount(cell(row, 8)) or Decimal('0'),
            tds=amount(cell(row, 7)) or Decimal('0'), paid_on=follow or end,
        )
        if training.received > 0:
            training.payments.append((training.paid_on or end, training.received, training.tds, ''))
        book.trainings.append(training)
        for when in (end, follow):
            if when:
                org.days.append(when)


def read_costs(book, rows):
    top = _header(rows, 'S.N')
    if top is None:
        return
    for row in rows[top + 1:]:
        if text(cell(row, 0)).upper().startswith('CCMC'):
            book.skipped['Mentor payments: Master Class'] += 1
            continue
        name, mentor = org_name(cell(row, 1)), text(cell(row, 6))
        if not name or not mentor:
            continue
        paid = amount(cell(row, 4))
        estimate = amount(cell(row, 5))
        texts, dates, _ = _tail(row, 7)
        in_house = estimate is not None
        book.costs.append(CostRow(
            org=book.org(name, '', tab='Money: mentor payments', similar=True), topic=text(cell(row, 2))[:255],
            mentor=mentor, hours=hours_of(cell(row, 3)), in_house=in_house,
            amount=None if in_house else paid, fuel=(paid or Decimal('0')) if in_house else Decimal('0'),
            estimate=estimate, paid_on=dates[-1] if dates else None, note=' | '.join(texts),
        ))
        book.mentors.setdefault(name_key(mentor), {'name': mentor})
        book.mentors[name_key(mentor)]['in_house'] = book.mentors[name_key(mentor)].get('in_house') or in_house


def read_sponsorships(book, rows):
    top = _header(rows, 'S.N')
    for row in rows[(top or 0) + 1:]:
        name, paid = org_name(cell(row, 1)), amount(cell(row, 4))
        if top is None or not name or not paid:
            continue
        when = day(cell(row, 6))
        if not when:
            book.skipped['Sponsorship: no date'] += 1
            continue
        days_ = text(cell(row, 3))
        book.expenses.append(ExpenseRow(
            day=when, category='sponsorship', title=text(cell(row, 2))[:255] or 'Sponsorship', amount=paid,
            org=book.org(name, '', tab='Money: sponsorships', similar=True),
            note=' | '.join(t for t in (text(cell(row, 5)), f'{days_} days' if days_ else '') if t),
        ))


def batch_starts(rows):
    """Master Class batch number → its start date (for CapCut IDs bought without a date)."""
    top = _header(rows, 'S.N')
    found = {}
    for row in rows[(top or 0) + 1:]:
        m = re.match(r'\s*(\d+)', text(cell(row, 2)))
        when = day(cell(row, 4))
        if m and when:
            found[int(m.group(1))] = when
    return found


def read_capcut(book, rows, starts):
    top = _header(rows, 'Name of the Batches')
    for row in rows[(top or 0) + 1:]:
        batch, price = cell(row, 0), amount(cell(row, 2))
        if top is None or not isinstance(batch, (int, float)) or not price:
            continue
        batch = int(batch)
        when = day(cell(row, 7)) or starts.get(batch)
        if not when:
            book.skipped['CapCut: no date'] += 1
            continue
        ids = cell(row, 1)
        book.expenses.append(ExpenseRow(
            day=when, category='software', amount=price, vendor=text(cell(row, 6))[:255],
            title=f'CapCut IDs for batch {batch}' + (f' ({int(ids)} IDs)' if isinstance(ids, (int, float)) else ''),
            spent_by=text(cell(row, 5)),
        ))


def read_ilam(book, rows):
    """The Ilam trip (Arc Logic's training): each person's tickets and lunch, and
    the travel fund Arc Logic paid on top of the training."""
    training = next((t for t in book.trainings if t.org.key == name_key('Arc Logic')), None)
    if training is None:
        book.skipped['Ilam: no Arc Logic training'] += 1
        return
    when = training.paid_on or training.end or date(2026, 7, 15)
    table = None
    for row in rows:
        first = text(cell(row, 0))
        if first == 'Person':
            table = 'travel' if 'budget' in text(cell(row, 1)).casefold() else (
                'lunch' if 'received' in text(cell(row, 1)).casefold() else None)
            continue
        if table is None or not first or first.upper() == 'TOTAL' or first.upper().startswith('TOTAL'):
            if first.upper().startswith('TOTAL'):
                table = None
            continue
        spent = amount(cell(row, 4)) if table == 'travel' else amount(cell(row, 3))
        if not spent:
            continue
        category, title = ('travel', f'Ilam trip tickets: {first}') if table == 'travel' else ('food', f'Ilam trip lunch: {first}')
        training.expenses.append(ExpenseRow(day=when, category=category, title=title, amount=spent, org=training.org,
                                            spent_by=first))
    fund = next((amount(cell(row, 1)) for row in rows if text(cell(row, 1)).startswith('Arc Logic set aside')), None)
    if fund:
        training.payments.append((when, fund, Decimal('0'), 'Travel fund for the Ilam trip'))


# ---------------------------------------------------------------- reading it all

def load(path):
    """A workbook's tabs: title (trimmed) → rows that have something in them."""
    import openpyxl

    with warnings.catch_warnings():
        warnings.simplefilter('ignore')
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
        tabs = {}
        for sheet in book.worksheets:
            rows = [list(r) for r in sheet.iter_rows(values_only=True)]
            tabs[sheet.title.strip()] = [r for r in rows if any(filled(c) for c in r)]
        book.close()
    return tabs


def read(*, calls, mail, money, visits, existing=(), users=()):
    """The four workbooks (as from `load`) as a Book."""
    book = Book(existing=existing, users=users)
    for tab, sector, spec in CALL_TABS:
        if tab in calls:
            read_call_tab(book, tab, sector, spec, calls[tab])
    if 'Government' in calls:
        read_government(book, calls['Government'])
    known = {t for t, _, _ in CALL_TABS} | {'Government'} | SKIPPED_TABS
    for tab in calls:
        if tab not in known and len(calls[tab]) > 1:
            book.skipped[f'Call log tab not read: {tab}'] += len(calls[tab]) - 1
    read_trainings(book, money.get('College  corporate', money.get('College corporate', [])))
    read_costs(book, money.get('mentor payment', []))
    read_sponsorships(book, money.get('Sponsorship', []))
    read_capcut(book, money.get('CAPCUT ID CHARGES', []), batch_starts(money.get('Master Class', [])))
    read_ilam(book, money.get('Ilam Expenses', []))
    read_mail(book, mail)
    read_visits(book, visits)
    for name in ('LIVE STUDENTS',):
        if mail.get(name):
            book.skipped[f'Mail: {name} (left out)'] += len(mail[name]) - 1
    if visits.get('master class'):
        book.skipped['Visits: master class (left out)'] += len(visits['master class']) - 1
    return book


# ---------------------------------------------------------------- saving

STAGE_ORDER = ['New', 'Called', 'Proposal sent', 'Meeting', 'MOU signed', 'Training running', 'Completed']


def stage_of(org, trainings, visits):
    stage = 'New'
    if org.calls:
        stage = 'Called'
        if org.calls[-1].outcome == 'Not interested':
            stage = 'Not interested'
    if org.emailed:
        stage = 'Proposal sent'
    if visits:
        stage = 'MOU signed' if any(v.kind == 'mou' for v in visits) else 'Meeting'
    if trainings:
        stage = 'Completed' if all(t.status == 'completed' for t in trainings) else 'Training running'
    return stage


def at(when):
    return datetime.combine(when, CALL_HOUR, tzinfo=NEPAL)


class Rollback(Exception):
    pass


def _note_block(org):
    lines = list(org.notes)
    if len(org.phones) > 2:
        lines.append(f'Other numbers: {", ".join(org.phones[2:])}')
    if len(org.emails) > 1:
        lines.append(f'Other emails: {", ".join(org.emails[1:])}')
    lines.append(f'From the old sheets: {", ".join(org.tabs)}')
    return '\n'.join(lines)


def _contact_values(person):
    return {
        'designation': person.designation[:255],
        'phone': ', '.join(person.phones)[:50],
        'email': person.emails[0] if person.emails else '',
        'no_email': person.no_email,
        'notes': '\n'.join(person.notes + ([f'Other emails: {", ".join(person.emails[1:])}'] if len(person.emails) > 1 else [])),
    }


def _best_training(trainings, topic, when):
    """The deal a mentor payment belongs to: most words of the topic in its title, then the nearest date."""
    words = set(name_key(topic).split())

    def score(t):
        overlap = len(words & set(name_key(t.title).split()))
        ref = t.end or t.paid_on
        gap = abs((ref - when).days) if ref and when else 9999
        return (-overlap, gap)
    return min(trainings, key=score) if trainings else None


def save(book, *, workspace, by=None):
    """Write the Book into `workspace`. Returns (counts, manifest)."""
    made = defaultdict(list)
    counts = Counter()
    with use_workspace(workspace.id):
        ensure_b2b_setup(workspace)
        stages = {s.name.casefold(): s for s in LeadStatus.objects.all()}
        outcomes = {a.name.casefold(): a for a in LeadAction.objects.all()}
        sectors = {s.name.casefold(): s for s in Sector.objects.all()}
        visits_of, trainings_of = defaultdict(list), defaultdict(list)
        for visit in book.visits:
            visits_of[visit.org.key].append(visit)
        for training in book.trainings:
            trainings_of[training.org.key].append(training)

        leads, contacts = {}, {}
        for org in book.orgs.values():
            org.calls.sort(key=lambda c: c.day)
            stage = stages.get(stage_of(org, trainings_of[org.key], visits_of[org.key]).casefold())
            lead = org.lead
            if lead is None:
                lead = Lead(
                    full_name=org.name, phone=(org.phones[0] if org.phones else None),
                    secondary_phone=(org.phones[1] if len(org.phones) > 1 else None),
                    email=(org.emails[0] if org.emails else None), website=org.website,
                    address=org.address or None, sector=sectors.get(org.sector.casefold()), status=stage,
                    notes=_note_block(org), created_by=by,
                )
                lead._skip_assign_notice = True
                lead._changed_by = by
                lead.save()
                made['lead'].append(lead.pk)
                counts['organizations added'] += 1
            else:
                changed = []
                for attr, value in (('phone', org.phones[0] if org.phones else None),
                                    ('email', org.emails[0] if org.emails else None),
                                    ('website', org.website), ('address', org.address or None),
                                    ('sector', sectors.get(org.sector.casefold()))):
                    if value and not getattr(lead, attr):
                        setattr(lead, attr, value)
                        changed.append(attr)
                lead.notes = '\n\n'.join(t for t in (lead.notes or '', _note_block(org)) if t)
                lead._changed_by = by
                lead.save(update_fields=changed + ['notes', 'lead_score'])
                counts['organizations already in B2B'] += 1
            leads[org.key] = lead

            have = {name_key(c.name): c for c in lead.contacts.all()}
            for person in org.people.values():
                key = name_key(person.name)
                if key in have:
                    contacts[id(person)] = have[key]
                    continue
                contact = LeadContact.objects.create(lead=lead, name=person.name, created_by=by,
                                                     position=len(have), **_contact_values(person))
                have[key] = contact
                contacts[id(person)] = contact
                made['contact'].append(contact.pk)

            last_outcome = None
            for call in org.calls:
                action = outcomes.get(call.outcome.casefold()) if call.outcome else None
                row = LeadCall.objects.create(
                    lead=lead, call_timestamp=at(call.day), direction=LeadCall.Direction.OUTBOUND,
                    caller=CALLER, phone_number=(call.phone or lead.phone or '')[:20],
                    notes=call.notes or None, action=action,
                )
                made['call'].append(row.pk)
                if action:
                    last_outcome = (action, at(call.day))

            touched = sorted(org.days)
            update = {}
            if touched:
                update['last_contact_at'] = max(at(touched[-1]), lead.last_contact_at or at(touched[-1]))
            if org.calls and not lead.responded_at:
                update['responded_at'] = at(org.calls[0].day)
            if last_outcome and not lead.action_id:
                update['action'], update['action_at'] = last_outcome
            if org.lead is None and touched:
                update['created_at'] = at(touched[0])
            if update:
                Lead._base_manager.filter(pk=lead.pk).update(**update)

        mentors = _save_mentors(book, by, made)
        trainings = {}
        for row in book.trainings:
            lead = leads[row.org.key]
            training = Training.objects.create(
                lead=lead, title=row.title, hours=row.hours, amount=row.amount, vat=row.vat, status=row.status,
                end_date=row.end, contact=contacts.get(id(row.person)),
                notes='\n'.join(row.notes), created_by=by,
            )
            made['training'].append(training.pk)
            trainings[id(row)] = training
            for when, paid, tds, note in row.payments:
                if not when:
                    counts['payments left out (no date)'] += 1
                    continue
                payment = TrainingPayment.objects.create(training=training, date=when, amount=paid, tds=tds,
                                                         note=note, created_by=by)
                made['payment'].append(payment.pk)
            for expense in row.expenses:
                _save_expense(book, expense, leads, by, made, training=training)

        for row in book.costs:
            candidates = [t for t in book.trainings if t.org.key == row.org.key]
            deal = _best_training(candidates, row.topic, row.paid_on)
            if deal is None:
                lead = leads[row.org.key]
                training = Training.objects.create(
                    lead=lead, title=row.topic or 'Training', hours=row.hours, amount=Decimal('0'), vat='none',
                    status='completed', end_date=row.paid_on, notes='Not in the training deals sheet.', created_by=by,
                )
                made['training'].append(training.pk)
                counts['trainings added for a mentor payment'] += 1
            else:
                training = trainings[id(deal)]
            note = row.note
            if row.in_house and row.estimate is not None and row.hours:
                if row.estimate != (row.hours * Decimal('800')).quantize(Decimal('0.01')):
                    note = ' | '.join(t for t in (note, f'Sheet estimate: Rs {row.estimate:,.0f}') if t)
            cost = MentorCost.objects.create(
                training=training, mentor=mentors[name_key(row.mentor)], topic=row.topic, hours=row.hours,
                in_house=row.in_house, amount=row.amount, fuel=row.fuel or Decimal('0'), status='paid',
                paid_on=row.paid_on, note=note, created_by=by,
            )
            made['mentor_cost'].append(cost.pk)

        for expense in book.expenses:
            _save_expense(book, expense, leads, by, made)

        for visit in book.visits:
            lead = leads[visit.org.key]
            deal = None
            if visit.kind in ('training', 'workshop'):
                options = [t for t in book.trainings if t.org.key == visit.org.key]
                best = _best_training(options, visit.notes, visit.day) if options else None
                deal = trainings.get(id(best)) if best else None
            row = Visit.objects.create(
                lead=lead, date=visit.day, kind=visit.kind, mode=visit.mode, met=visit.met, notes=visit.notes,
                contact=contacts.get(id(visit.person)),
                training=deal, created_by=by,
            )
            row.team.set(visit.team)
            row.riders.set(visit.riders)
            made['visit'].append(row.pk)

    for kind, ids in made.items():
        counts[kind] = len(ids)
    return counts, dict(made)


def _save_mentors(book, by, made):
    found = {name_key(m.name): m for m in Mentor.objects.all()}
    for key, data in book.mentors.items():
        mentor = found.get(key)
        if mentor is None:
            mentor = Mentor.objects.create(
                name=data['name'][:255], email=data.get('email', ''), phone=data.get('phone', ''),
                courses=data.get('courses', ''), in_house=bool(data.get('in_house')),
                user=book.user_named(data['name']) if data.get('in_house') else None,
            )
            made['mentor'].append(mentor.pk)
            found[key] = mentor
    return found


def _save_expense(book, row, leads, by, made, training=None):
    expense = Expense.objects.create(
        date=row.day, category=row.category, title=row.title[:255], amount=row.amount,
        lead=leads.get(row.org.key) if row.org else None, training=training, vendor=row.vendor[:255],
        spent_by=book.user_named(row.spent_by) if row.spent_by else None, status='paid', paid_on=row.day,
        note=row.note, created_by=by,
    )
    made['expense'].append(expense.pk)


def run(book, *, workspace, by=None, commit=False):
    """Save the Book. Without `commit` everything is undone at the end, so the
    counts are exactly what a real run would make. With it, the manifest is
    kept in the media folder and its key returned."""
    token = events.start_batch()
    manifest_key = None
    try:
        with transaction.atomic():
            counts, made = save(book, workspace=workspace, by=by)
            if not commit:
                raise Rollback
            stamp = timezone.localtime().strftime('%Y%m%d-%H%M%S')
            body = json.dumps({'workspace': workspace.slug, 'made': made}, indent=1)
            manifest_key = default_storage.save(f'imports/b2b-sheets-{stamp}.json', ContentFile(body.encode()))
    except Rollback:
        pass
    finally:
        events.flush_batch(token)
    return counts, manifest_key


UNDO_ORDER = [
    ('expense', Expense), ('mentor_cost', MentorCost), ('payment', TrainingPayment), ('visit', Visit),
    ('training', Training), ('call', LeadCall), ('contact', LeadContact), ('mentor', Mentor), ('lead', Lead),
]


def undo(manifest_key):
    """Delete what one import made (its manifest). Fields it filled on
    organizations that were already in B2B stay."""
    with default_storage.open(manifest_key, 'rb') as f:
        made = json.loads(f.read())['made']
    counts = Counter()
    token = events.start_batch()
    try:
        with transaction.atomic():
            for kind, model in UNDO_ORDER:
                ids = made.get(kind) or []
                if ids:
                    counts[kind] = model._base_manager.filter(pk__in=ids).delete()[1].get(model._meta.label, 0)
    finally:
        events.flush_batch(token)
    return counts


def users_for_matching():
    return get_user_model().objects.filter(is_active=True).only('id', 'name')
