"""The Calls page's CSV export."""
import csv

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone

from apps.callminutes.utils import format_duration
from apps.lead.filters import NEPAL
from apps.lead.models import VoiceNote

HEADERS = [
    'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller',
    'Logged by', 'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
]


def safe_text(value):
    """Stop Excel from running typed text as a formula."""
    text = value or ''
    if text.startswith(('=', '+', '-', '@', '\t', '\r')):
        return "'" + text
    return text


def recording_link(call, request):
    if call.recording_url:
        return call.recording_url
    try:
        call.recording
    except VoiceNote.DoesNotExist:
        return ''
    path = reverse('lead-call-recording', kwargs={'lead_pk': call.lead_id, 'pk': call.pk})
    return request.build_absolute_uri(path)


def caller_names(calls):
    """The Log call form saves the caller as a user id. One query for all their names."""
    values = calls.order_by().values_list('caller', flat=True).distinct()
    ids = [int(value) for value in values if value and value.isdecimal()]
    users = get_user_model().objects.filter(pk__in=ids)
    return {str(user.pk): user.name for user in users}


def calls_csv_response(calls, request):
    today = timezone.localtime(timezone.now(), NEPAL).strftime('%Y-%m-%d')
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="calls-{today}.csv"'
    # Byte order mark: tells Excel the file is UTF-8, so Nepali text shows.
    response.write('\ufeff')
    writer = csv.writer(response)
    writer.writerow(HEADERS)
    names = caller_names(calls)
    for call in calls.iterator(chunk_size=500):
        seconds = call.duration_seconds or 0
        writer.writerow([
            timezone.localtime(call.call_timestamp, NEPAL).strftime('%Y-%m-%d %H:%M'),
            call.get_direction_display(),
            safe_text(call.lead.display_name),
            safe_text(call.lead.reference_number),
            safe_text(call.phone_number),
            safe_text(names.get(call.caller, call.caller)),
            safe_text(call.created_by.name if call.created_by else ''),
            format_duration(seconds),
            seconds,
            safe_text(call.outcome),
            safe_text(call.notes),
            safe_text(recording_link(call, request)),
        ])
    return response
