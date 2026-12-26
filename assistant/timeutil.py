"""Quiet hours."""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo


def parse_clock(text: str) -> time | None:
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", text)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return None
    return time(int(m.group(1)), int(m.group(2)))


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


def clock_time(moment: datetime) -> str:
    """For the log, in the same time zone as its own times."""
    return f"{moment.astimezone():%H:%M}"
