"""The calls log as a CSV file (GET /api/calls/export/)."""
import csv

from django.http import HttpResponse
from django.utils import timezone

from apps.callminutes.utils import format_duration
from apps.lead.followup_time import NEPAL
from apps.lead.models import VoiceNote

HEADER = [
    'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller', 'Logged by',
    'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
]
# A cell starting with one of these is run as a formula by Excel and Sheets.
FORMULA_STARTS = ('=', '+', '-', '@', '\t', '\r')


def safe_cell(value):
    text = '' if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


def _recording(call):
    if call.recording_url:
        return call.recording_url
    try:
        call.recording
    except VoiceNote.DoesNotExist:
        return ''
    return 'Uploaded in CRM'


def calls_csv(calls):
    """`calls` must have lead, created_by and recording selected."""
    today = timezone.localtime(timezone=NEPAL).date().isoformat()
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="calls-{today}.csv"'
    # The BOM makes Excel read the file as UTF-8 (Devanagari names).
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(HEADER)
    for call in calls.iterator(chunk_size=2000):
        lead = call.lead
        writer.writerow([safe_cell(v) for v in (
            timezone.localtime(call.call_timestamp, NEPAL).strftime('%Y-%m-%d %H:%M'),
            call.get_direction_display(),
            lead.display_name,
            lead.reference_number,
            call.phone_number,
            call.caller,
            call.created_by.name if call.created_by else '',
            format_duration(call.duration_seconds),
            call.duration_seconds,
            call.outcome,
            call.notes,
            _recording(call),
        )])
    return response
