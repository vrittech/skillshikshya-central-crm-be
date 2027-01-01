"""The Calls page as a CSV file (GET /api/calls/export/).

The rows are written as they are read from the database, so a long export
neither waits for the whole file nor holds it in memory.
"""
import csv

from django.http import StreamingHttpResponse
from django.utils import timezone

from apps.callminutes.utils import format_duration
from apps.lead.followup_time import NEPAL
from apps.lead.models import VoiceNote

HEADERS = [
    'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller', 'Logged by',
    'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
]

# The byte order mark tells Excel the file is UTF-8, so Nepali text shows.
BOM = '\ufeff'

# A cell that starts with one of these is run as a formula by Excel and Sheets.
FORMULA_STARTS = ('=', '+', '-', '@', '\t', '\r')

# Rows fetched from the database at a time.
CHUNK = 2000


def plain(value):
    """The text for a cell, never a formula: a leading = + - @ gets a ' in front."""
    text = '' if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


def caller_name(call):
    """Who made the call. The Log call form saves the user's id as the caller: give their name."""
    if call.created_by_id and call.caller == str(call.created_by_id):
        return call.created_by.name
    return call.caller


def recording_link(call, request):
    """The recording's address: the link typed on the call, else the uploaded file's (needs sign-in)."""
    if call.recording_url:
        return call.recording_url
    try:
        call.recording
    except VoiceNote.DoesNotExist:
        return ''
    return request.build_absolute_uri(f'/api/leads/{call.lead_id}/calls/{call.pk}/recording/')


def row(call, request):
    return [
        call.call_timestamp.astimezone(NEPAL).strftime('%Y-%m-%d %H:%M:%S'),
        call.get_direction_display(),
        plain(call.lead.display_name),
        plain(call.lead.reference_number),
        plain(call.phone_number),
        plain(caller_name(call)),
        plain(call.created_by.name if call.created_by_id else ''),
        format_duration(call.duration_seconds),
        call.duration_seconds,
        plain(call.outcome),
        plain(call.notes),
        plain(recording_link(call, request)),
    ]


class Echo:
    """A file for csv.writer that hands each line back instead of keeping it."""

    def write(self, value):
        return value


class Lines:
    """The file's lines, one call at a time. Closing it (the download ended or was
    dropped) closes the database cursor too, even if no line was read."""

    def __init__(self, calls, request):
        self.request = request
        self.rows = calls.iterator(chunk_size=CHUNK)
        # Read the first row now, while the request's workspace is still set:
        # the query is built when it first runs, and the rest of the file is
        # written after the view has returned (apps.workspace.middleware).
        self.first = next(self.rows, None)

    def __iter__(self):
        writer = csv.writer(Echo())
        yield BOM + writer.writerow(HEADERS)
        if self.first is not None:
            yield writer.writerow(row(self.first, self.request))
        for call in self.rows:
            yield writer.writerow(row(call, self.request))

    def close(self):
        self.rows.close()


def csv_response(calls, request):
    """`calls` as a streamed CSV download named calls-YYYY-MM-DD.csv (today in Nepal).

    `calls` needs select_related('lead', 'created_by', 'recording'): one query
    for the whole file, however many rows.
    """
    stamp = timezone.now().astimezone(NEPAL).strftime('%Y-%m-%d')
    response = StreamingHttpResponse(Lines(calls, request), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="calls-{stamp}.csv"'
    return response
