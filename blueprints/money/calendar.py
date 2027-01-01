"""Next NYSE session a call can still lock for. money_machine_ui_spec.md §7.

The next session whose 9:30 ET open is more than 2 minutes after now. The two
minutes are a buffer so a confirm can't race the deadline. Manila is 13 hours
ahead of New York in winter and 12 in summer, so the deadline is 10:30 PM or
9:30 PM Manila.
"""
import datetime as dt
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MANILA = ZoneInfo("Asia/Manila")
BUFFER = dt.timedelta(minutes=2)

_CAL = None


def xnsy():
    global _CAL
    if _CAL is None:
        import exchange_calendars as xcals
        _CAL = xcals.get_calendar("XNYS")
    return _CAL


def _aware(now):
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=ET)
    return now


def _as_date(value):
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return value.date()


def _stamp(value):
    """exchange_calendars returns a UTC pandas Timestamp."""
    py = value.to_pydatetime() if hasattr(value, "to_pydatetime") else value
    if py.tzinfo is None:
        py = py.replace(tzinfo=dt.timezone.utc)
    return py.astimezone(dt.timezone.utc)


def is_session(day):
    return bool(xnsy().is_session(str(_as_date(day))))


def session_open(day):
    """That session's official open, as an aware UTC datetime."""
    return _stamp(xnsy().session_open(str(_as_date(day))))


def session_close(day):
    """That session's official close, as an aware UTC datetime. Early closes included."""
    return _stamp(xnsy().session_close(str(_as_date(day))))


def sessions_in_range(start, end):
    if _as_date(end) < _as_date(start):
        return []
    return [_as_date(s) for s in xnsy().sessions_in_range(str(_as_date(start)), str(_as_date(end)))]


def next_entry_session(now=None):
    """First session whose open is more than BUFFER after now."""
    now = _aware(now)
    now_utc = now.astimezone(dt.timezone.utc)
    start = now.astimezone(ET).date() - dt.timedelta(days=1)
    end = start + dt.timedelta(days=21)
    for day in sessions_in_range(start, end):
        if session_open(day) > now_utc + BUFFER:
            return day
    raise RuntimeError("no NYSE session in the next three weeks")


def previous_session(day):
    """The session on day, or the most recent session before it."""
    day = _as_date(day)
    if is_session(day):
        return day
    start = day - dt.timedelta(days=14)
    found = sessions_in_range(start, day - dt.timedelta(days=1))
    if not found:
        raise RuntimeError(f"no NYSE session on or before {day}")
    return found[-1]


def session_closed_by(now=None):
    """The session a post-close job should cover. None before the cash close."""
    now = _aware(now)
    et = now.astimezone(ET)
    if is_session(et.date()) and et.time() >= dt.time(16, 0):
        return et.date()
    return previous_session(et.date() - dt.timedelta(days=1))


def add_sessions(day, n):
    """The session n sessions after day. n = 0 returns day when day is a session."""
    day = _as_date(day)
    if n < 0:
        raise ValueError("n must be >= 0")
    end = day + dt.timedelta(days=n * 3 + 14)
    rows = sessions_in_range(day, end)
    if not rows or rows[0] != day:
        raise ValueError(f"{day} is not an NYSE session")
    if n >= len(rows):
        raise RuntimeError("calendar range too short")
    return rows[n]


def exit_session(entry, horizon):
    """Close of session entry + horizon - 1. horizon is 5 or 20."""
    return add_sessions(entry, int(horizon) - 1)


def sessions_after(start, end):
    """How many sessions are strictly after start and on or before end."""
    start, end = _as_date(start), _as_date(end)
    if end <= start:
        return 0
    return len(sessions_in_range(start + dt.timedelta(days=1), end))


def deadline_manila(day):
    """That session's open, as a Manila datetime. 10:30 PM in winter, 9:30 PM in summer."""
    return session_open(day).astimezone(MANILA)


def deadline_label(moment):
    """'10:30 PM' — the clock time in Manila."""
    text = moment.strftime("%I:%M %p")
    return text[1:] if text.startswith("0") else text


def countdown(moment, now=None):
    """'in 2h 14m' / 'in 3d 4h' / 'passed'."""
    now = _aware(now)
    seconds = int((moment - now.astimezone(moment.tzinfo)).total_seconds())
    if seconds <= 0:
        return "passed"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"in {days}d {hours}h"
    if hours:
        return f"in {hours}h {minutes}m"
    return f"in {minutes}m"


def session_label(day):
    """'Mon Nov 23'."""
    day = _as_date(day)
    return day.strftime("%a %b ") + str(day.day)
