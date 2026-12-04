"""Follow-ups with a day but no time.

A follow-up (or a call's next follow-up) can be set for a day without a time.
It is saved at 23:59:59 Nepal time on that day, so it counts as due all day
and is overdue only once the day is over. The web app sends that time when
no time is picked, and shows such a follow-up by its date alone. A time
picked on screen never has seconds, so 23:59:59 only means "any time".
"""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

NEPAL = ZoneInfo('Asia/Kathmandu')
ANY_TIME = time(23, 59, 59)
# The reminder for an any-time follow-up comes in the morning of its day.
MORNING = time(9, 0)
# A timed reminder comes this long before the follow-up.
REMINDER_BEFORE = timedelta(hours=1)
# Saturday (date.weekday() 5), the office's day off. A follow-up the system
# sets for it moves to Sunday, as the web app's day chips do.
DAY_OFF = 5


def is_any_time(when):
    return when is not None and when.astimezone(NEPAL).timetz().replace(tzinfo=None) == ANY_TIME


def skip_day_off(when):
    """`when`, or the same time on Sunday when it falls on a Saturday in Nepal."""
    if when.astimezone(NEPAL).weekday() == DAY_OFF:
        return when + timedelta(days=1)
    return when


def reminder_for(when):
    """When to remind about a follow-up due at `when`."""
    if is_any_time(when):
        return datetime.combine(when.astimezone(NEPAL).date(), MORNING, tzinfo=NEPAL)
    return when - REMINDER_BEFORE


def describe_due(when):
    """'3 Dec 2026' for an any-time follow-up, else '3 Dec 2026, 3:00 PM' (Nepal time)."""
    local = when.astimezone(NEPAL)
    day = f'{local.day} {local:%b %Y}'
    if is_any_time(when):
        return day
    return f'{day}, {local:%I:%M %p}'.replace(', 0', ', ')
