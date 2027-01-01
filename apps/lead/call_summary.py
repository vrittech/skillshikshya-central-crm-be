"""Totals for a set of calls: the cards and charts above the calls list.

The caller picks the calls (workspace, filters, search), so the totals are
always for the same calls as the list. All the counting is done by the
database, in three queries however many calls there are.
"""
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import Coalesce, TruncDate

from apps.callminutes.utils import format_clock
from apps.lead.followup_time import NEPAL
from apps.lead.models import LeadCall

TOP_CALLERS = 10
# Calls whose user was deleted have no created_by.
UNKNOWN_CALLER = 'Unknown'

CALLS = Count('id')
SECONDS = Coalesce(Sum('duration_seconds'), 0)


def summarise(calls):
    # An ordering left on the queryset would be added to GROUP BY and split the groups.
    calls = calls.order_by()
    return {**_totals(calls), 'by_day': _by_day(calls), 'by_user': _by_user(calls)}


def _totals(calls):
    totals = calls.aggregate(
        total_calls=CALLS,
        inbound=Count('id', filter=Q(direction=LeadCall.Direction.INBOUND)),
        outbound=Count('id', filter=Q(direction=LeadCall.Direction.OUTBOUND)),
        whatsapp=Count('id', filter=Q(direction=LeadCall.Direction.WHATSAPP)),
        leads=Count('lead', distinct=True),
        total_seconds=SECONDS,
        connected_calls=Count('id', filter=Q(duration_seconds__gt=0)),
    )
    count, seconds = totals['total_calls'], totals['total_seconds']
    average = round(seconds / count) if count else 0
    return {
        **totals,
        'total_formatted': format_clock(seconds),
        'avg_seconds': average,
        'connect_rate': round(totals['connected_calls'] / count, 3) if count else 0,
        # The names used before the ones above were added; kept for clients that read them.
        'calls': count,
        'talk_seconds': seconds,
        'average_seconds': average,
    }


def _by_day(calls):
    """Calls on each Nepal day, oldest first. Days with no calls are left out."""
    return list(
        calls.annotate(date=TruncDate('call_timestamp', tzinfo=NEPAL))
        .values('date').annotate(calls=CALLS, seconds=SECONDS).order_by('date')
    )


def _by_user(calls):
    """The users who logged the most calls; talk time, then id, settles a tie."""
    rows = (
        calls.values(user_id=F('created_by'), name=F('created_by__name'))
        .annotate(calls=CALLS, seconds=SECONDS)
        .order_by('-calls', '-seconds', 'user_id')[:TOP_CALLERS]
    )
    return [{**row, 'name': row['name'] or UNKNOWN_CALLER} for row in rows]
