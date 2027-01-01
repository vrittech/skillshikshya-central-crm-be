"""The call log as CSV (GET /api/calls/export/)."""
import csv

from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpResponse
from django.utils import timezone

from apps.callminutes.utils import format_duration
from apps.lead.followup_time import NEPAL

HEADERS = [
    'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller',
    'Logged by', 'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
]
# A spreadsheet reads a cell starting with one of these as a formula.
FORMULA_STARTS = ('=', '+', '-', '@', '\t', '\r', '\n')


def safe_cell(value):
    """Typed-in text, never run as a formula: a leading quote keeps it text."""
    text = '' if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


def _recording(call):
    if call.recording_url:
        return call.recording_url
    try:
        call.recording  # uploaded in the CRM (select_related, so no query)
    except ObjectDoesNotExist:
        return ''
    return 'In CRM'


def _row(call):
    return [
        timezone.localtime(call.call_timestamp, NEPAL).strftime('%Y-%m-%d %H:%M:%S'),
        call.get_direction_display(),
        safe_cell(call.lead.display_name),
        safe_cell(call.lead.reference_number),
        safe_cell(call.phone_number),
        safe_cell(call.caller),
        safe_cell(call.created_by.name if call.created_by else ''),
        format_duration(call.duration_seconds),
        call.duration_seconds,
        safe_cell(call.outcome),
        safe_cell(call.notes),
        safe_cell(_recording(call)),
    ]


def csv_response(calls):
    # Built here, not streamed: the workspace the queryset is scoped to ends with the request.
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    stamp = timezone.localtime(timezone.now(), NEPAL).strftime('%Y-%m-%d')
    response['Content-Disposition'] = f'attachment; filename="calls-{stamp}.csv"'
    # The byte order mark tells Excel the file is UTF-8, so Nepali text shows.
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(HEADERS)
    writer.writerows(_row(call) for call in calls.iterator(chunk_size=1000))
    return response
