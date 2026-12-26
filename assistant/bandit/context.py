"""Build a decision's raw context from the database and the clock.

The raw context is what gets logged (bandit_context) and what the encoder
reads. Keys follow features.RAW_FIELDS. A value that can't be known is left
out rather than guessed, so it encodes to 0 (features.py, the missing-data rule).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from .. import crossed, weather
from .sun import daylight

# What counts as having been nudged: nudges, and the reminders that aren't the brief or the evening's, which come
# once a day whatever else does. Each rule is explained in docs/bandit.md, "The engine rules".
COUNTED_RULES = ("nudge", "r1", "r5")


async def base_context(conn, now: datetime, tz, location: tuple[float, float] | None,
                       exclude_suggestion: int | None = None) -> dict:
    """Time, fatigue, weather and daylight: everything that doesn't depend on the task.
    `exclude_suggestion` is the nudge being decided about, already recorded when this runs:
    it must not count as its own fatigue."""
    local = now.astimezone(tz)
    day_start = datetime.combine(local.date(), datetime.min.time(), tzinfo=tz)
    cur = await conn.execute(
        "SELECT max(sent_at) AS last,"
        " count(*) FILTER (WHERE sent_at >= %s) AS today"
        " FROM suggestions WHERE NOT critical AND split_part(rule, ':', 1) = ANY(%s) AND sent_at <= %s"
        " AND id IS DISTINCT FROM %s",
        (day_start, list(COUNTED_RULES), now, exclude_suggestion))
    row = await cur.fetchone()
    cur = await conn.execute(
        "SELECT (SELECT count(*) FROM suggestions WHERE response = 'dismissed' AND responded_at > %s)"
        " + (SELECT count(*) FROM bandit_decisions WHERE model = 'timing' AND outcome = 'ignored'"
        "    AND resolved_at > %s) AS n", (now - timedelta(hours=24), now - timedelta(hours=24)))
    negative = (await cur.fetchone())["n"]

    raw = {
        "local_hour": local.hour + local.minute / 60,
        "weekday": local.weekday(),
        "nudges_today": row["today"],
        "recent_negative": negative,
    }
    # Only nudges sent today count as recent; none today reads as "no recent nudge" (absent = 0).
    if row["last"] is not None and row["last"] >= day_start:
        raw["minutes_since_nudge"] = (now - row["last"]).total_seconds() / 60

    last = await crossed.last(conn)
    if last is not None:   # logged for later, like self_running
        raw["minutes_since_crossed_off"] = max((now - last["crossed_at"]).total_seconds() / 60, 0)

    outlook = await weather.outlook(conn, now)
    raw["forecast_fresh"] = outlook.fresh
    if outlook.fresh:
        raw["precip_prob_3h"] = outlook.precip_prob

    if location is not None:
        light = daylight(now, *location)
        raw["daylight_known"] = True
        raw["dark"] = light.dark
        # None means the sun doesn't set (polar day) or has set; dark covers the second case.
        raw["minutes_to_sunset"] = light.minutes_to_sunset
    return raw


def unit_context(unit, day: date, getting_ahead: bool, rerolled: bool = False) -> dict:
    """The task side: a pick.Unit's category, size and situation."""
    task = unit.task
    raw = {
        "category": task.get("category") or task.get("guessed_category"),
        "trackable": bool(task.get("trackable")),
        "has_subtasks": any(not s.get("done") for s in task.get("subtasks") or []),
        "getting_ahead": bool(getting_ahead),
        "overdue": task.get("due_on") is not None and task["due_on"] < day,
        "rerolled": rerolled,
    }
    if unit.minutes:
        raw["minutes"] = unit.minutes
    raw["self_running"] = unit.self_running   # logged for later: the encoder doesn't read it yet
    return raw
