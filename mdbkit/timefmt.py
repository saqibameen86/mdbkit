"""Which clock mdbkit shows times in (--tz).

By default every log time is shown as the log wrote it, in the server's own
offset, so it matches what you grep for in the raw file; FTDC and index
exports are shown in UTC. --tz utc, --tz local, --tz +05:30 (or an IANA name
such as Asia/Kolkata on Python 3.9+) converts every time to one clock, which
is what you want when you compare a log with FTDC, or servers in different
time zones. Times are converted once, where they are read, so every command
and every output format agrees.
"""

import re
from datetime import timedelta, timezone

_LOCAL = object()
_target = None


def parse_tz(spec: str):
    """Turn a --tz value into a tzinfo (or the local-clock marker)."""
    s = (spec or "").strip()
    low = s.lower()
    if low in ("utc", "z", "gmt", "+00:00", "+0000", "0"):
        return timezone.utc
    if low == "local":
        return _LOCAL
    m = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", s)
    if m:
        hours, minutes = int(m.group(2)), int(m.group(3) or 0)
        if hours > 14 or minutes > 59:
            raise ValueError("offset out of range: %r" % spec)
        delta = timedelta(hours=hours, minutes=minutes)
        return timezone(-delta if m.group(1) == "-" else delta)
    try:
        from zoneinfo import ZoneInfo  # Python 3.9+
    except ImportError:
        raise ValueError("named time zones need Python 3.9 or newer; "
                         "use utc, local or an offset such as +05:30")
    try:
        return ZoneInfo(s)
    except Exception:
        raise ValueError("unknown time zone %r: use utc, local, an offset "
                         "such as +05:30, or a name such as Asia/Kolkata" % spec)


def set_target(spec) -> None:
    global _target
    _target = None if spec is None else parse_tz(spec)


def active() -> bool:
    return _target is not None


def convert(dt):
    """A timezone-aware datetime in the --tz clock; unchanged without --tz."""
    if _target is None or dt is None or getattr(dt, "tzinfo", None) is None:
        return dt
    if _target is _LOCAL:
        return dt.astimezone()
    return dt.astimezone(_target)


def assume(dt, default=timezone.utc):
    """Attach a zone to a time typed without one: the --tz clock if given."""
    if dt is None or dt.tzinfo is not None:
        return dt
    if _target is _LOCAL:
        return dt.astimezone()          # naive datetimes are local time
    return dt.replace(tzinfo=_target or default)


def zone(dt) -> str:
    """'UTC' or '+05:30' for an aware datetime, '' otherwise."""
    if dt is None or getattr(dt, "tzinfo", None) is None:
        return ""
    off = dt.utcoffset()
    if not off:
        return "UTC"
    total = int(off.total_seconds() // 60)
    sign = "-" if total < 0 else "+"
    total = abs(total)
    return "%s%02d:%02d" % (sign, total // 60, total % 60)
