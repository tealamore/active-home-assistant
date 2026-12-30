"""Key/value preferences stored in the `settings` table as JSON."""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any

from psycopg.types.json import Jsonb

from .timeutil import parse_clock

# Every number that can be changed without touching code: a row in the settings table with
# the same key replaces the default here.
NUMBERS = {
    "rain_percent": 50,                  # a chance of rain from here on keeps chores outside from being suggested
    "undo_seconds": 30,                  # to take back a completion before Asana hears of it
    "running_minutes": 120,              # how long a machine you started is left alone, before asking about it
    "explore_percent": 10,               # how often the rules do something else on purpose
    "nudges": 1,                         # 0 turns them off
    # Nothing crossed off (nudge.py), in minutes.
    "first_look_minutes": 45,            # the first decision; the rules wait
    "nudge_minutes": 90,                 # the rules nudge from here on
    "look_again_minutes": 60,            # and then decide again this often
    "nudge_gap_minutes": 45,             # at least this long between two
    "nudge_lasts_minutes": 60,           # unanswered, it goes away
    # What's next (whats_next.py), in minutes.
    "nudge_again_minutes": 15,           # unanswered, it asks again. Also how long after Stop for now it offers something
    "next_within_minutes": 30,           # finished longer ago than this, say in Asana with the PC off, and nothing's offered for it
    "apart_minutes": 5,                  # between a reminder and a nudge, unless you just finished something
    # Coming home (nudge.py), in minutes.
    "out_minutes_that_count": 60,        # out for less, like a walk to the mailbox, and nothing's offered
    "settle_in_minutes": 10,             # from the door until it offers something
    "home_offer_minutes": 60,            # and after this it's too late to
    "home_task_minutes": 15,             # the longest it offers
    # In the car (ride.py), in minutes.
    "ride_longest_minutes": 240,         # without word that it's over, it is after this
    "after_ride_minutes": 10,            # from when you stop until a nudge
    # The start of the day (new_day.py). It writes to Asana by itself, so it's off until you turn it on.
    "new_day": 0,
    "done_share_percent": 66,            # of a task's estimate counts as done: two thirds, so 80 of 120 minutes
    "bump_without_asking": 10,           # more tasks than this at once, and it asks first
    # Adding up the day (morning.py).
    "add_up_hour": 11,
    "add_up_until_hour": 15,             # not after this, if the PC was off
    "day_limit_minutes": 600,
    # What the app's questions do, in minutes unless they say otherwise.
    "snooze_minutes": 15,
    "second_snooze_minutes": 5,
    "blocked_by_seconds": 60,            # "What's blocking you?" ignored this long counts as Not today
    "hungry_minutes": 30,
    "tired_minutes": 180,
    "not_today_minutes": 90,             # until it checks in again
    "out_minutes": 120,
    "tiny_minutes": 5,                   # the longest tiny task
    "in_progress_minutes": 60,           # a shower, say: the note goes away after this
    # "Still on it?", in minutes. It's asked half as long again after the estimate.
    "over_estimate_minutes": 5,          # but at least this much later
    "no_estimate_minutes": 30,           # after starting, without an estimate
    "longest_unasked_minutes": 240,      # after starting, whatever the estimate says
    "ask_again_minutes": 15,             # no answer: it asks once more, and gives up as long after that
    # Videos (sessions.py), in minutes. The rest is as for games.
    "video_minutes": 15,                 # of watching before asking
    "video_idle_minutes": 5,             # no typing or clicking this long: you're watching, on any screen
    "video_away_minutes": 5,             # using something else this long: you've stopped watching
    "working_minutes": 60,               # "I'm working": no questions about videos
    "working_nudge_minutes": 30,         # and no nudges for this long
    "overnight_videos": 0,               # 1: one left on overnight counts in the morning, before you touch the PC
    # Games (sessions.py), in minutes unless they say otherwise.
    "game_seconds": 20,                  # in a game before asking
    "how_long_lasts_minutes": 5,         # "How long?" ignored this long counts as No plan
    "pick_chore_lasts_minutes": 5,       # the first on the list is used if you don't pick
    "check_in_minutes": 90,              # without a plan, or after Not today
    "heads_up_minutes": 10,
    "ring_minutes": 5,                   # ringing unanswered this long counts as a snooze
    "ignored_rings": 3,                  # so many in a row without an answer, and it stops for that game
    "ring_again_minutes": 15,            # once the snoozes are used up
    "closed_seconds": 20,                # another program in front this long: the game is closed
    "session_gap_minutes": 10,           # a break shorter than this is still the same session
}


async def number(conn, key: str) -> int:
    """A setting from NUMBERS. A value that isn't a sensible number counts as not set."""
    value = await get(conn, key)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1_000_000:
        return NUMBERS[key]
    return int(value)


async def get(conn, key: str, default: Any = None) -> Any:
    cur = await conn.execute("SELECT value FROM settings WHERE key = %s", (key,))
    row = await cur.fetchone()
    return default if row is None else row["value"]


async def put(conn, key: str, value: Any) -> None:
    await conn.execute(
        "INSERT INTO settings (key, value) VALUES (%s, %s)"
        " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
        (key, Jsonb(value)),
    )


async def quiet_hours(conn) -> tuple[time, time]:
    q = await get(conn, "quiet_hours") or {}
    start = parse_clock(q.get("start", "")) or time(22, 30)
    end = parse_clock(q.get("end", "")) or time(8, 30)
    return start, end


async def rest_until(conn):
    raw = await get(conn, "rest_until")
    return datetime.fromisoformat(raw) if raw else None


async def hold(conn, until: datetime, reason: str) -> None:
    """No nudges until then: you're hungry, tired, out, or said Not today. A shorter one never
    cuts a longer one short."""
    current = await held_until(conn)
    if current is None or until > current:
        await put(conn, "nudge_hold", {"until": until.isoformat(), "reason": reason})


async def let_go(conn, reason: str) -> None:
    """End a hold, if this is what it's for."""
    await conn.execute("DELETE FROM settings WHERE key = 'nudge_hold' AND value->>'reason' = %s", (reason,))


async def held_until(conn) -> datetime | None:
    raw = await get(conn, "nudge_hold")
    return datetime.fromisoformat(raw["until"]) if raw else None


async def waits_until(conn, now: datetime) -> datetime | None:
    """When something else may ask for your attention again, or None for now. Until then you're doing a
    chore, taking a shower first, being asked what's in the way, or hungry, tired, out or done for today."""
    cur = await conn.execute(
        "SELECT max(expires_at) AS until FROM questions WHERE status = 'open' AND NOT reminder AND show_at <= %s"
        " AND kind IN ('in_progress', 'blocked_by', 'after_blocker', 'tiny_task')", (now,))
    until = max(filter(None, ((await cur.fetchone())["until"], await held_until(conn))), default=None)
    return until if until is not None and until > now else None


async def said_working(conn, now: datetime, key: str) -> bool:
    """Whether you said "I'm working" about a video less than this many minutes ago. Games don't care."""
    at = await get(conn, "working_since")
    return at is not None and now - datetime.fromisoformat(at) < timedelta(minutes=await number(conn, key))


async def resting(conn, now) -> bool:
    until = await rest_until(conn)
    return until is not None and until > now
