"""Durations and quiet hours."""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

_UNIT = r"(?:h|hr|hrs|hours?|m|min|mins|minutes?|s|secs?|seconds?)"
_UNIT_ONLY = re.compile(_UNIT, re.I)
_PARTS = re.compile(rf"(?:\d{{1,4}}{_UNIT})+", re.I)
_PART = re.compile(rf"(\d{{1,4}})({_UNIT})", re.I)
MAX_DURATION = timedelta(days=7)


def _amount(n: int, unit: str) -> timedelta:
    u = unit[0].lower()
    return timedelta(hours=n) if u == "h" else timedelta(seconds=n) if u == "s" else timedelta(minutes=n)


def parse_duration(text: str) -> tuple[timedelta, str] | None:
    """`20m water the plants` -> (20 minutes, 'water the plants').

    Accepts `1h30m`, `1h 30m`, `2 h`, `45min`, and a bare leading number as minutes.
    Returns None if there's no leading duration, or it's zero or longer than a week.
    """
    tokens = text.split()
    total = timedelta()
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if _PARTS.fullmatch(tok):
            total += sum((_amount(int(n), u) for n, u in _PART.findall(tok)), timedelta())
            i += 1
        elif tok.isdigit() and len(tok) <= 4:
            if i + 1 < len(tokens) and _UNIT_ONLY.fullmatch(tokens[i + 1]):
                total += _amount(int(tok), tokens[i + 1])
                i += 2
            elif i == 0:
                total += timedelta(minutes=int(tok))
                i += 1
                break
            else:
                break
        else:
            break
    if i == 0 or total <= timedelta() or total > MAX_DURATION:
        return None
    return total, " ".join(tokens[i:])


def parse_clock(text: str) -> time | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return time(int(m.group(1)), int(m.group(2)))


def parse_range(text: str) -> tuple[time, time] | None:
    """`23:00-08:00` -> (23:00, 08:00)."""
    parts = text.replace(" ", "").split("-")
    if len(parts) != 2:
        return None
    start, end = parse_clock(parts[0]), parse_clock(parts[1])
    if start is None or end is None or start == end:
        return None
    return start, end


def is_quiet(now: datetime, start: time, end: time, tz: ZoneInfo) -> bool:
    t = now.astimezone(tz).time()
    if start < end:
        return start <= t < end
    return t >= start or t < end  # wraps past midnight


def quiet_end(now: datetime, start: time, end: time, tz: ZoneInfo) -> datetime:
    """The next end of quiet hours at or after `now` (assumes now is quiet)."""
    local = now.astimezone(tz)
    candidate = datetime.combine(local.date(), end, tzinfo=tz)
    if candidate <= local:
        candidate += timedelta(days=1)
    return candidate


def last_quiet_end(now: datetime, end: time, tz: ZoneInfo) -> datetime:
    """The last time quiet hours ended, at or before `now`."""
    today = datetime.combine(now.astimezone(tz).date(), end, tzinfo=tz)
    return today if today <= now else datetime.combine(today.date() - timedelta(days=1), end, tzinfo=tz)


def fmt_duration(d: timedelta) -> str:
    mins = int(d.total_seconds() // 60)
    h, m = divmod(mins, 60)
    if h and m:
        return f"{h}h {m}m"
    return f"{h}h" if h else f"{m}m"
