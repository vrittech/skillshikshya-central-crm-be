"""The calls list as a CSV file."""
from django.utils import timezone

from apps.callminutes.utils import format_duration
from apps.global_config.csv_stream import csv_response, safe_text
from apps.lead.followup_time import NEPAL
from apps.workspace.context import current_workspace_id

HEADERS = [
    'Date & time (NPT)', 'Direction', 'Lead', 'Reference', 'Phone', 'Caller', 'Logged by',
    'Duration (MM:SS)', 'Seconds', 'Outcome', 'Notes', 'Recording',
]


def export_calls(calls):
    """Every one of these calls, in their order. Their lead, created_by and
    recording must be selected with them, or each row makes its own queries."""
    # The file is made after the request has left its workspace, and the manager
    # would then let every workspace's calls through. So the workspace is fixed here.
    calls = calls.filter(lead__workspace_id=current_workspace_id())
    day = timezone.localdate(timezone=NEPAL)
    return csv_response(HEADERS, map(_row, calls.iterator(chunk_size=1000)), f'calls-{day}.csv')


def _row(call):
    return [
        call.call_timestamp.astimezone(NEPAL).strftime('%Y-%m-%d %H:%M'),
        call.get_direction_display(),
        safe_text(call.lead.display_name),
        safe_text(call.lead.reference_number),
        safe_text(call.phone_number),
        safe_text(call.caller),
        safe_text(call.created_by.name if call.created_by else ''),
        format_duration(call.duration_seconds),
        call.duration_seconds,
        safe_text(call.outcome),
        safe_text(call.notes),
        safe_text(_recording(call)),
    ]


def _recording(call):
    """The recording's link. An uploaded one has no public link: it plays in the CRM."""
    if call.recording_url:
        return call.recording_url
    return 'Uploaded in the CRM' if hasattr(call, 'recording') else ''
