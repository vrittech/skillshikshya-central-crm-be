"""Ledger: the enquiries from the old Google Sheet, brought into the CRM.

Each sheet row is kept as a LeadSheetRow with every column. Rows are grouped
by phone number (else email) into people:

- A person whose number is already on a lead: the rows are added to that
  lead, which stays where it is.
- Anyone else becomes a new lead on Ledger (Lead.ledger_at), not New. The
  first sheet date is its created date; ledger_at is the last one.

A lead leaves Ledger for Responded when someone answers it (a call, a
follow-up, an enquiry added by staff: Lead.mark_responded), and for New when
the person enquires again through the website or Orbit (back_to_new).
Importing the same file again skips the rows already in (row_key).

The Ledger page (ledger_leads) also lists the members of completed OTJ
batches (apps.otj), whether or not they became students. Only the page: the
reports and the leads list's filters go by ON_LEDGER, the sheet leads.
"""
import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import DateTimeField, F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.lead.models import Lead, LeadSheetRow
from apps.lead.phones import MIN_DIGITS, phone_key

NEPAL = ZoneInfo('Asia/Kathmandu')

# On Ledger: from the sheet, and nobody has answered it, closed it or enrolled it yet.
ON_LEDGER = Q(
    ledger_at__isnull=False, responded_at__isnull=True,
    dead_at__isnull=True, parked_as='', is_converted=False,
)

# Columns read into lead fields, found by how the sheet's header starts.
FIELDS = {
    'date': 'date',
    'email': 'email address',
    'course': 'interested course',
    'name': 'name',
    'phone': 'phone',
    'address': 'address',
    'mode': 'how do you wish to take this course',
    'laptop': 'do you have a laptop',
    'grade': 'in which grade do you study',
    'found': 'how did you find about us',
    'call_status': 'call status',
    'highlight': 'highlight status',
    'enrollment': 'enrollment status',
}
# The sheet's own email and chat automation: not about the person.
LEFT_OUT = (
    'sent automatic app script email', 'emailed time stamp',
    'sent notification in chats', 'chat sent time stamp',
)


def _completed_otj_members():
    from apps.otj.models import OtjBatch, OtjMember

    return OtjMember._base_manager.filter(otj_batch__status=OtjBatch.Status.COMPLETED)


# Members of completed OTJ batches, not closed as dead or parked.
def otj_on_ledger():
    return Q(pk__in=_completed_otj_members().values('lead_id'), dead_at__isnull=True, parked_as='')


def ledger_leads(leads, source=None, *, hide_students=True):
    """The leads the Ledger page lists: sheet leads (ON_LEDGER) and completed OTJ students.

    source 'sheet' or 'otj' keeps one kind. Sheet leads that are students are
    left out (as on every leads list) unless hide_students is False; OTJ
    students stay, since most were given a course. Each lead gets
    ledger_date: the sheet date, or when its OTJ batch was completed. Order
    by it (LEDGER_ORDER), newest first.
    """
    from apps.lead.students import student_q

    sheet = ON_LEDGER & ~student_q() if hide_students else ON_LEDGER
    if source == 'sheet':
        leads = leads.filter(sheet)
    elif source == 'otj':
        leads = leads.filter(otj_on_ledger())
    else:
        leads = leads.filter(sheet | otj_on_ledger())
    completed = (
        _completed_otj_members().filter(lead=OuterRef('pk'))
        .order_by('-otj_batch__completed_at').values('otj_batch__completed_at')[:1]
    )
    return leads.annotate(
        ledger_date=Coalesce('ledger_at', Subquery(completed, output_field=DateTimeField())),
    )


LEDGER_ORDER = (F('ledger_date').desc(nulls_last=True), '-id')


def completed_otj(lead):
    """The lead's newest completed OTJ membership as {partner, otj_batch, completed_at}, or None.

    Uses the prefetched otj_memberships (with otj_batch__partner).
    """
    from apps.otj.models import OtjBatch

    done = [m for m in lead.otj_memberships.all() if m.otj_batch.status == OtjBatch.Status.COMPLETED]
    if not done:
        return None
    m = max(done, key=lambda m: (m.otj_batch.completed_at is not None, m.otj_batch.completed_at, m.pk))
    return {
        'member': m.pk, 'otj_batch': m.otj_batch_id, 'otj_batch_name': m.otj_batch.name,
        'partner': m.otj_batch.partner_id, 'partner_name': m.otj_batch.partner.name,
        'completed_at': m.otj_batch.completed_at,
    }


def on_ledger(lead):
    return (
        lead.ledger_at is not None and lead.responded_at is None and lead.dead_at is None
        and not lead.parked_as and not lead.is_converted
    )


def back_to_new(lead):
    """The person enquired again (website, Orbit): off Ledger, onto New, as of now."""
    if not on_ledger(lead):
        return
    now = timezone.now()
    Lead._base_manager.filter(pk=lead.pk).update(ledger_at=None, created_at=now)
    lead.ledger_at, lead.created_at = None, now


# --------------------------------------------------------------- reading


def _header(text):
    return re.sub(r'\s+', ' ', text or '').strip()


def _label(header):
    """The header without its long notes in brackets."""
    return re.sub(r'\s*\((note|in case|if not)[^)]*\)', '', header, flags=re.I).strip()


def _when(text):
    """A sheet date, day first: 06/03/2023 18:05:48 (Nepal time)."""
    m = re.match(r'^\s*(\d{1,2})/(\d{1,2})/(\d{4})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?', text or '')
    if not m:
        return None
    day, month, year, hour, minute, second = (int(v) if v else 0 for v in m.groups())
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=NEPAL)
    except ValueError:
        return None


def _phones(text):
    """The numbers in a phone cell ("98.../98..." holds two)."""
    parts = [p.strip() for p in re.split(r'[/,;]|\bor\b', text or '') if p.strip()]
    return [p for p in parts if len(phone_key(p)) >= MIN_DIGITS]


def _email(text):
    text = (text or '').strip()
    try:
        validate_email(text)
    except ValidationError:
        return None
    return text[:254]


@dataclass
class SheetRow:
    key: str
    submitted_at: datetime | None
    values: dict
    columns: list

    def get(self, name):
        return self.values.get(name, '').strip()


def read_rows(text, sheet):
    """The rows of a sheet tab saved as CSV: (rows, missing headers)."""
    reader = csv.reader(io.StringIO(text))
    headers = [_header(h) for h in next(reader, [])]
    lower = [h.lower() for h in headers]
    where = {}
    for name, start in FIELDS.items():
        where[name] = next((i for i, h in enumerate(lower) if h.startswith(start)), None)
    missing = [FIELDS[n] for n in ('name', 'phone', 'date') if where[n] is None]
    rows = []
    for cells in reader:
        if not any(c.strip() for c in cells):
            continue
        cells = cells + [''] * (len(headers) - len(cells))
        values = {n: cells[i] for n, i in where.items() if i is not None}
        columns = [
            [_label(h), cells[i].strip()] for i, h in enumerate(headers)
            if h and cells[i].strip() and not lower[i].startswith(LEFT_OUT)
        ]
        raw = '|'.join([sheet, *(values.get(n, '').strip() for n in ('date', 'phone', 'email', 'course', 'name'))])
        rows.append(SheetRow(
            key=hashlib.sha1(raw.encode()).hexdigest(),
            submitted_at=_when(values.get('date')),
            values=values,
            columns=columns,
        ))
    return rows, missing


# --------------------------------------------------------------- importing


@dataclass
class Person:
    rows: list = field(default_factory=list)

    def latest(self, name):
        """The value from the newest row that has one."""
        for row in sorted(self.rows, key=_row_order, reverse=True):
            if row.get(name):
                return row.get(name)
        return ''

    def dates(self):
        return [r.submitted_at for r in self.rows if r.submitted_at]


def _row_order(row):
    return row.submitted_at or datetime.min.replace(tzinfo=NEPAL)


def _person_key(row):
    phones = _phones(row.get('phone'))
    if phones:
        return 'phone:' + phone_key(phones[0])
    email = _email(row.get('email'))
    if email:
        return 'email:' + email.lower()
    return 'row:' + row.key


def _existing_leads():
    """Lead ids (not deleted) by phone key and by email, the newest winning."""
    found = {}
    rows = Lead.objects.filter(is_deleted=False).order_by('created_at').values_list(
        'id', 'phone', 'secondary_phone', 'email',
    )
    for lead_id, phone, secondary, email in rows:
        for number in (phone, secondary):
            key = phone_key(number)
            if len(key) >= MIN_DIGITS:
                found['phone:' + key] = lead_id
        if email:
            found['email:' + email.lower()] = lead_id
    return found


_courses = {}


def _course(name):
    """The CRM course for a sheet course name; the import never adds courses."""
    from apps.course.matching import match_existing_course

    if name not in _courses:
        _courses[name] = match_existing_course(name)
    return _courses[name]


def _yes_no(text):
    text = (text or '').strip().lower()
    return True if text == 'yes' else False if text == 'no' else None


def _new_lead(person):
    phones = _phones(person.latest('phone'))
    custom = {}
    if person.latest('mode'):
        custom['preferred_learning_mode'] = person.latest('mode')
    if _yes_no(person.latest('laptop')) is not None:
        custom['has_laptop'] = _yes_no(person.latest('laptop'))
    if person.latest('grade'):
        custom['education_level'] = person.latest('grade')
    lead = Lead.objects.create(
        full_name=person.latest('name')[:255],
        phone=phones[0][:20] if phones else None,
        secondary_phone=phones[1][:20] if len(phones) > 1 else None,
        email=_email(person.latest('email')),
        address=person.latest('address') or None,
        heard_from=person.latest('found')[:500] or None,
        primary_course=_course(person.latest('course')),
        custom_data=custom,
    )
    dates = person.dates()
    first = min(dates) if dates else timezone.now()
    last = max(dates) if dates else first
    Lead._base_manager.filter(pk=lead.pk).update(created_at=first, ledger_at=last)
    return lead


def _sheet_row(lead, row, sheet):
    return LeadSheetRow(
        lead=lead,
        sheet=sheet[:100],
        row_key=row.key,
        submitted_at=row.submitted_at,
        course_name=row.get('course')[:255],
        call_status=row.get('call_status')[:100],
        highlight=row.get('highlight')[:100],
        enrollment_status=row.get('enrollment')[:50],
        columns=row.columns,
    )


def import_rows(rows, *, sheet, dry_run=False):
    """Bring sheet rows in (in the current workspace). Returns what happened, as counts."""
    _courses.clear()
    done = set(LeadSheetRow._base_manager.filter(
        row_key__in=[r.key for r in rows],
    ).values_list('row_key', flat=True))
    people = {}
    seen = set()
    skipped = 0
    for row in rows:
        if row.key in done or row.key in seen:
            skipped += 1
            continue
        seen.add(row.key)
        people.setdefault(_person_key(row), Person()).rows.append(row)

    found = _existing_leads()
    existing = Lead.objects.in_bulk([found[k] for k in people if k in found])
    counts = {'rows': len(rows), 'already_in': skipped, 'new_leads': 0, 'added_to_existing': 0, 'rows_added': 0}
    with transaction.atomic():
        new_rows = []
        for key, person in people.items():
            counts['rows_added'] += len(person.rows)
            lead = existing.get(found.get(key))
            if lead is None:
                counts['new_leads'] += 1
                if dry_run:
                    continue
                lead = _new_lead(person)
            else:
                counts['added_to_existing'] += 1
                newest = max(person.dates(), default=None)
                if not dry_run and on_ledger(lead) and newest and newest > lead.ledger_at:
                    Lead._base_manager.filter(pk=lead.pk).update(ledger_at=newest)
            if not dry_run:
                new_rows += [_sheet_row(lead, row, sheet) for row in person.rows]
        if not dry_run:
            LeadSheetRow.objects.bulk_create(new_rows, batch_size=500)
    return counts


# --------------------------------------------------------------- edit

# What Ledger › Edit sets as the enrollment status ('' clears it). "Enrolled"
# lets the lead repeat a batch with no payment (services.ledger_enrolled).
ENROLLMENT_STATUSES = ('Enrolled', 'Not Enrolled', '')
# Each editable field, the header it is kept under in `columns`, and how a
# sheet header for it starts (FIELDS) or what it contains (remarks).
EDITABLE = {
    'course_name': ('Interested Course', lambda name: name.startswith(FIELDS['course'])),
    'call_status': ('Call Status', lambda name: name.startswith(FIELDS['call_status'])),
    'enrollment_status': ('Enrollment Status', lambda name: name.startswith(FIELDS['enrollment'])),
    'remarks': ('Remarks', lambda name: 'remarks' in name),
}


def _set_column(columns, field, value):
    """The row's columns with the field's column set to value: changed in place,
    added at the end when missing, left out when blank (as the import keeps them)."""
    label, matches = EDITABLE[field]
    out, found = [], False
    for name, old in columns:
        if not found and matches((name or '').strip().lower()):
            found = True
            if value:
                out.append([name, value])
            continue
        out.append([name, old])
    if not found and value:
        out.append([label, value])
    return out


def edit_sheet_row(row, *, data, user):
    """Change a sheet row's course, call status, enrollment status or remarks.

    The Ledger filters, counts and Repeat batch read these fields, so they
    follow. Each change is kept in `edits` with who and when.
    """
    with transaction.atomic():
        row = LeadSheetRow._base_manager.select_for_update().get(pk=row.pk)
        changes = {}
        for field, value in data.items():
            value = (value or '').strip()
            old = _remarks(row) if field == 'remarks' else getattr(row, field)
            if value == (old or ''):
                continue
            changes[field] = [old or '', value]
            if field != 'remarks':
                setattr(row, field, value)
            row.columns = _set_column(row.columns, field, value)
        if not changes:
            return row
        now = timezone.now()
        row.edited_by, row.edited_at = user, now
        row.edits = [*row.edits, {
            'at': now.isoformat(), 'by': user.pk, 'by_name': user.name, 'changes': changes,
        }]
        row.save()
    return row


# --------------------------------------------------------------- export

EXPORT_HEADERS = (
    'Date', 'Name', 'Phone', 'Email', 'Course', 'Call status', 'Remarks', 'Enrollment',
    'Highlight', 'Address', 'Counselor', 'Reference', 'Sheet rows',
)
WIDTHS = (12, 24, 16, 28, 24, 16, 40, 14, 14, 28, 18, 14, 10)


def _remarks(row):
    for name, value in (row.columns if row else []):
        if re.search('remarks', name or '', re.I):
            return value
    return ''


def export_rows(leads):
    """One row per lead on Ledger, as the page shows it (sheet_rows prefetched newest first,
    otj_memberships with otj_batch__partner, ledger_date annotated by ledger_leads)."""
    for lead in leads:
        rows = list(lead.sheet_rows.all())
        row = rows[0] if rows else None
        when = getattr(lead, 'ledger_date', None) or lead.ledger_at
        otj = completed_otj(lead) if row is None else None
        yield (
            when.astimezone(NEPAL).date() if when else None,
            lead.full_name or '',
            lead.phone or '',
            lead.email or '',
            (row.course_name if row else '') or (lead.primary_course.name if lead.primary_course_id else ''),
            row.call_status if row else '',
            _remarks(row) if row else (f"OTJ: {otj['partner_name']} · {otj['otj_batch_name']} (completed)" if otj else ''),
            row.enrollment_status if row else '',
            row.highlight if row else '',
            lead.address or '',
            lead.assigned_counselor.name if lead.assigned_counselor_id else '',
            lead.reference_number or '',
            len(rows),
        )


def export_xlsx(leads):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    from apps.lead.imports import _xlsx_response

    book = Workbook(write_only=True)
    sheet = book.create_sheet('Ledger')
    sheet.freeze_panes = 'A2'
    for i, width in enumerate(WIDTHS, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = width
    header = []
    for name in EXPORT_HEADERS:
        cell = WriteOnlyCell(sheet, value=name)
        cell.font = Font(bold=True)
        header.append(cell)
    sheet.append(header)
    for values in export_rows(leads):
        cells = []
        for value in values:
            cell = WriteOnlyCell(sheet, value=value)
            # Text from the sheet stays text: "=..." is not run as a formula.
            if isinstance(value, str) and value.startswith('='):
                cell.data_type = 's'
            elif value is not None and not isinstance(value, (str, int)):
                cell.number_format = 'yyyy-mm-dd'
            cells.append(cell)
        sheet.append(cells)
    stamp = timezone.now().astimezone(NEPAL).strftime('%Y-%m-%d')
    return _xlsx_response(book, f'ledger-{stamp}.xlsx')
