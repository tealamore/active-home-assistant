"""Nothing crossed off for a while: nudge you back to your list, in the app.

The clock starts when you cross something off, get a nudge, or when quiet hours, a rest or a game end.
There's a decision 45 minutes later, at 90 minutes, and then every hour. The rules wait at the
first and nudge from the second on; decide.py makes the choice, so the learned models can take
over without anything here changing. Quiet hours, rest and the other limits below come first, for
the rules and the models alike. That's for when you start the day, or come back from something:
once you're going, whats_next.py offers the next task and asks again if you don't answer.

Coming home after a good while, you're offered one short at-home task instead, once you've settled in.
It counts as a nudge, so it has the same limits and the next one comes as long after it. The models
have no say in it, and don't learn from it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from . import crossed, pick, possible, ride, settings, views
from .chore import NUDGES
from .decide import decide
from .pick import Unit
from .timeutil import clock_time, is_quiet, last_quiet_end

log = logging.getLogger(__name__)

RULE = "nudge"   # in the suggestions table


@dataclass(frozen=True)
class Clock:
    """When nothing getting crossed off began to count."""
    started: datetime
    last: datetime | None    # when you last crossed something off, if that's what it counts from

    def step(self, now: datetime, first: int, wanted: int, every: int) -> int | None:
        """The decision that's due, in minutes since the start, or None before the first."""
        waited = (now - self.started).total_seconds() / 60
        if waited < wanted:
            return first if waited >= first else None
        return wanted + int((waited - wanted) // every) * every


async def clock(conn, now: datetime, tz) -> Clock:
    last = await crossed.last(conn)
    done = min(last["crossed_at"], now) if last else None
    nudged = await last_one(conn)
    woke = last_quiet_end(now, (await settings.quiet_hours(conn))[1], tz)
    rested = await settings.rest_until(conn)
    cur = await conn.execute(   # a game ends, or a video that was long enough to ask about
        "SELECT max(ended_at) AS at FROM sessions WHERE kind = 'game' OR ((asked OR version > 0) AND NOT background)")
    played = (await cur.fetchone())["at"]
    starts = [t for t in (done, nudged, woke, rested, played) if t is not None and t <= now]
    started = max(starts)
    return Clock(started, done if done == started else None)


async def last_one(conn) -> datetime | None:
    """When you were last nudged. Asking again counts."""
    cur = await conn.execute("SELECT GREATEST((SELECT max(sent_at) FROM suggestions WHERE rule = %s),"
                             " (SELECT max(created_at) FROM questions WHERE asked_again > 0)) AS at", (RULE,))
    return (await cur.fetchone())["at"]


async def limits(conn, now: datetime, tz) -> str | None:
    """The hard limits, and which one it is: nothing gets past these, not even trying something on purpose."""
    if not await settings.number(conn, "nudges"):
        return "nudges to be turned on again"
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz) or await settings.resting(conn, now):
        return "quiet hours or a rest"
    if await ride.riding(conn, now):
        return "you're in a car"
    until = await settings.waits_until(conn, now)   # a chore you're doing, or hungry, tired, out or Not today
    if until is not None:
        return f"your last answer, until {clock_time(until)}"
    if await settings.said_working(conn, now, "working_nudge_minutes"):
        return "you're working"
    # A game or a video has its own questions, if your app can show them.
    cur = await conn.execute("SELECT 1 FROM sessions, phone_kinds p WHERE ended_at IS NULL AND p.kind = 'how_long'")
    if await cur.fetchone() is not None:
        return "a game or a video"
    return None


async def just_reminded(conn, now: datetime, after: datetime | None = None) -> bool:
    """Whether something else came a moment ago, like the evening reminder, so that two don't land together. With
    `after`, only what came since then counts."""
    since = now - timedelta(minutes=await settings.number(conn, "apart_minutes"))
    cur = await conn.execute("SELECT 1 FROM questions WHERE kind <> ALL(%s) AND alert = 'normal' AND show_at <= %s AND show_at > %s"
                             " LIMIT 1", (NUDGES, now, max(since, after or since)))
    return await cur.fetchone() is not None


async def held_back(conn, now: datetime, tz, gap: str = "nudge_gap_minutes") -> str | None:
    """The hard limits, and what else makes a nudge wait that nothing you did asks for. `gap` is the setting for how
    long it is since the last one."""
    if why := await limits(conn, now, tz):
        return why
    if await ride.quiet_until(conn, now) is not None:
        return "you've just got out of a car"
    # One that will come back by itself.
    cur = await conn.execute("SELECT 1 FROM questions WHERE status = 'open' AND kind = 'nudge' AND show_at > created_at LIMIT 1")
    if await cur.fetchone() is not None:
        return "the one you put off"
    space = timedelta(minutes=await settings.number(conn, gap))
    last = await last_one(conn)
    if last is not None and now - last < space:
        return "too soon after the last one"
    cur = await conn.execute("SELECT 1 FROM answers a JOIN questions q ON q.id = a.question_id WHERE a.option = 'dismiss'"
                             " AND a.accepted AND q.kind = ANY(%s) AND a.answered_at > %s LIMIT 1", (NUDGES, now - space))
    if await cur.fetchone() is not None:
        return "you've just dismissed one"
    soon = await settings.get(conn, "next_at")   # you've stopped, or turned everything down (whats_next.py)
    if soon and now < datetime.fromisoformat(soon):
        return "a while after you stopped"
    return "something else that just came" if await just_reminded(conn, now) else None


async def sent_today(conn, now: datetime, tz) -> int:
    day_start = datetime.combine(now.astimezone(tz).date(), time(), tzinfo=tz)
    cur = await conn.execute("SELECT (SELECT count(*) FROM suggestions WHERE rule = %s AND sent_at >= %s)"
                             " + (SELECT count(*) FROM questions WHERE asked_again > 0 AND created_at >= %s) AS n",
                             (RULE, day_start, day_start))
    return (await cur.fetchone())["n"]


def _clock_time(moment: datetime, tz) -> str:
    local = moment.astimezone(tz)
    return f"{local.hour % 12 or 12}:{local.minute:02}"


def _since(minutes: int) -> str:
    if minutes < 55:
        return f"{minutes} minutes"
    hours = round(minutes / 30) / 2   # to the half hour
    return "an hour" if hours == 1 else f"{hours:g} hours"


def words(unit: Unit, first: bool, counted: Clock, now: datetime, tz) -> tuple[str, list[str]]:
    """The nudge, and why this one: the strongest reason first. `first` is whether the rules put it first."""
    waited = int((now - counted.started).total_seconds() // 60)
    if counted.last is not None:
        text, why = f"Nothing crossed off since {_clock_time(counted.last, tz)}.", "Nothing crossed off for"
    else:
        text, why = "Nothing crossed off for a while.", "Nothing crossed off for at least"
    reasons = [f"{why} {_since(waited)}"]
    if unit.self_running:
        reasons.append("The machine is waiting for it" if unit.later_step else f"{unit.name} runs by itself once it's started")
    elif not first:
        reasons.append("Something else for a change, to learn what works for you")
    elif unit.minutes and unit.minutes <= 15:
        reasons.append(f"It only takes {unit.minutes} minutes")
    return f"{text} {views.phrase(unit)}", reasons


class Nudger:
    """`copy_asana` brings our copy of Asana up to date. Runs with the 30-second loop."""

    def __init__(self, pool, tz, questions, bandit, copy_asana):
        self.pool, self.tz, self.questions = pool, tz, questions
        self.bandit, self.copy_asana = bandit, copy_asana
        self._waiting: str | None = None   # what holds a nudge back, once it's in the log

    async def run(self, now: datetime) -> bool:
        """Decide, if it's time to. True if it nudged."""
        async with self.pool.connection() as conn:
            if not await self.questions.phone.shows(conn, "nudge") or not (
                    await self._home(conn, now) or await self.questions.next.due(conn, now) or await self._due(conn, now)):
                return False
        # You may have just crossed something off in Asana itself.
        await self.copy_asana(now)
        async with self.pool.connection() as conn:
            await self.questions.settle(conn, now)
            home = await self._home(conn, now)
            if home is not None and await self._welcome(conn, now):
                return True
            if await self.questions.next.run(conn, now):
                return True
            due = await self._due(conn, now)
            return due is not None and await self._decide(conn, now, *due)

    async def _home(self, conn, now: datetime) -> datetime | None:
        """When you came home, if it's time to offer something and nothing holds nudges back."""
        home = await possible.came_home(conn, now)
        # One you didn't answer would be asked again by now. This takes its place.
        return home if home is not None and await held_back(conn, now, self.tz, "nudge_again_minutes") is None else None

    async def _welcome(self, conn, now: datetime) -> bool:
        """The shortest at-home task due today, if it's a short one."""
        await possible.welcomed(conn)
        units, ahead = await pick.candidates(conn, now, self.tz, self.bandit.location)
        longest = await settings.number(conn, "home_task_minutes")
        short = [u for u in units if possible.at_home(u) and u.minutes and u.minutes <= longest]
        if ahead or not short:
            log.info("you came home, but nothing short on today's list is done there")
            return False
        unit = min(short, key=lambda u: (u.minutes, u.name))
        await self._nudge(conn, now, unit, f"Welcome home. {views.phrase(unit)}",
                          ["You came home a little while ago", f"It only takes {unit.minutes} minutes"], "you came home")
        return True

    async def _nudge(self, conn, now: datetime, unit: Unit, text: str, reasons: list[str], why: str) -> int:
        """Put it in the app. Returns the suggestion's id."""
        cur = await conn.execute(
            "INSERT INTO suggestions (rule, subject_key, sent_at, text, task_id, url)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (RULE, unit.subject_key, now, text, unit.task["id"], unit.task["url"]))
        suggestion = (await cur.fetchone())["id"]
        await self.questions.nudge(conn, unit, text, now, suggestion_id=suggestion, reasons=tuple(reasons),
                                   lasts=timedelta(minutes=await settings.number(conn, "nudge_lasts_minutes")),
                                   why=f"{why}, and it's number {await sent_today(conn, now, self.tz)} today")
        return suggestion

    async def _due(self, conn, now: datetime) -> tuple[Clock, int] | None:
        """The clock and the step to decide at, unless something holds nudges back or it's been decided."""
        counted = await clock(conn, now, self.tz)
        step = counted.step(now, *[await settings.number(conn, k) for k in (
            "first_look_minutes", "nudge_minutes", "look_again_minutes")])
        waiting = None if step is None else await held_back(conn, now, self.tz)
        if step is not None and waiting is None and await self.questions.next.showing(conn, now):
            waiting = "your answer to the last one"
        if waiting != self._waiting:   # once, not every 30 seconds
            self._waiting = waiting
            if waiting:
                log.info("a nudge is due, but it waits for: %s", waiting)
        if step is None or waiting:
            return None
        if await settings.get(conn, "nudge_decided") == [counted.started.isoformat(), step]:
            return None
        return counted, step

    async def _decide(self, conn, now: datetime, counted: Clock, step: int) -> bool:
        await settings.put(conn, "nudge_decided", [counted.started.isoformat(), step])
        units, ahead = await pick.candidates(conn, now, self.tz, self.bandit.location)
        if not units:
            log.info("no nudge now, because nothing on the list can be done")
            return False   # so there was nothing to decide
        decision = await decide(conn, now, units, ahead, step >= await settings.number(conn, "nudge_minutes"),
                                bandit=self.bandit,
                                extra={"nudge_clock_minutes": (now - counted.started).total_seconds() / 60})
        suggestion = None
        if decision.nudge:
            unit = decision.unit
            text, reasons = words(unit, any(unit is u for u in pick.first_choice(units)), counted, now, self.tz)
            if ahead:
                text += views.getting_ahead(unit)
            suggestion = await self._nudge(conn, now, unit, text, reasons, f"nothing crossed off for {_since(step)}")
        else:
            log.info("no nudge now, though nothing's been crossed off for %s", _since(step))
        await self.bandit.log_nudge(conn, decision, now, suggestion)
        return decision.nudge
