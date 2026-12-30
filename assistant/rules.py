"""One reminder that comes by itself, and one suggestion when you're free.

The reminder is about a load of laundry that's been open for more than a day. It's looked for every 5 minutes, and each
load gets it once. It waits for quiet hours and a rest to end, and until you're done with a chore, no longer hungry,
tired or out.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import pick, scheduler, settings
from .possible import is_home
from .timeutil import is_quiet
from .workflows import STALE

STALE_AFTER = timedelta(hours=24)
STALE_RULE = "r5"   # in the suggestions table


# ---------- a load that's been open too long ----------

async def remind(conn, asker, now: datetime, tz) -> dict | None:
    """Ask about the load that's been open the longest, if it hasn't been asked about. Returns that load."""
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz) or await settings.resting(conn, now) or await settings.waits_until(conn, now) is not None:
        return None
    out = await is_home(conn, now) is False
    cur = await conn.execute(
        "SELECT w.*, 'workflow:' || w.id || ':stale' AS subject_key FROM workflows w WHERE closed_at IS NULL AND started_at < %s"
        " AND NOT (%s AND data ? %s)"   # out, you can't do anything about it, so it waits like its reminders
        " AND NOT EXISTS (SELECT 1 FROM suggestions s WHERE s.rule = %s AND s.subject_key = 'workflow:' || w.id || ':stale')"
        " ORDER BY started_at LIMIT 1", (now - STALE_AFTER, out, scheduler.FROM_HOME, STALE_RULE))
    load = await cur.fetchone()
    if load is None:
        return None
    text = f"Your {load['kind']} has been open for over a day. Still going?"
    async with conn.transaction():
        cur = await conn.execute("INSERT INTO suggestions (rule, subject_key, sent_at, text) VALUES (%s, %s, %s, %s) RETURNING id",
                                 (STALE_RULE, load["subject_key"], now, text))
        await asker.ask(conn, "workflow", None, text, now, suggestion_id=(await cur.fetchone())["id"], workflow_id=load["id"],
                        workflow_seq=load["data"]["seq"], workflow_state=STALE)
    return load


# ---------- I'm free ----------

@dataclass
class Candidate:
    subject_key: str
    extra: dict = field(default_factory=dict)


async def suggestion(conn, now, tz, bandit, kind: str = "free", rng=None) -> Candidate | None:
    """One pick for when you say you're free, or are in a game or video, by the model if it's live."""
    units, ahead = await pick.candidates(conn, now, tz, bandit.location)
    if not units:
        return None
    chosen = None
    if await bandit.live(conn):
        chosen = await bandit.guarded(conn, "choosing a task",
                                      bandit.chooser(conn, now, kind)(pick.first_choice(units), ahead))
    unit, live = chosen or (pick.choose(units, rng), None)
    # What the learned models need to log this pick (see bandit/shadow.py).
    return Candidate(unit.subject_key, {"unit": unit, "getting_ahead": ahead, "live": live, "options": pick.chances(units),
                                        "propensity": live["propensity"] if live else pick.chance(units, unit)})
