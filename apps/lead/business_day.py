"""The working day ends at 6 PM Nepal time.

A lead that comes in after 6 PM counts for the next day: on the Today counts,
the day filters and the by-day reports. A follow-up still open at 6 PM on its
day is missed and moves to the next working day (apps/lead/missed.py).
Saturday is the office's day off.
"""
from datetime import datetime, timedelta

from django.db.models import F
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.lead.followup_time import DAY_OFF, NEPAL

DAY_END = datetime.strptime('18:00', '%H:%M').time()
# Moving a time this much later puts it on its working day by the calendar.
SHIFT = timedelta(hours=24 - DAY_END.hour)


def day_of(when):
    """The working day a moment counts for: after 6 PM it is the next day."""
    return (when.astimezone(NEPAL) + SHIFT).date()


def today(now=None):
    return day_of(now or timezone.now())


def bounds(day):
    """From 6 PM the evening before `day` to 6 PM on `day`, Nepal time."""
    end = datetime.combine(day, DAY_END, tzinfo=NEPAL)
    return end - timedelta(days=1), end


def today_bounds(now=None):
    return bounds(today(now))


def start_of(day):
    return bounds(day)[0]


def end_of(day):
    return bounds(day)[1]


def trunc_day(field):
    """A query expression: the working day of a date-time field."""
    return TruncDate(F(field) + SHIFT, tzinfo=NEPAL)


def next_working_day(day):
    """`day`, or Sunday when it is a Saturday."""
    return day + timedelta(days=1) if day.weekday() == DAY_OFF else day
