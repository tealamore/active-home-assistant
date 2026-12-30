"""Reminders, and one suggestion when you're free.

Every 5 minutes the rules propose reminders, the guardrails filter them, and at most one goes to the app:
  R1 deadlines   tasks with a set time: ~24h (normal), 3h and 1h (critical) before
  R2 evening     18:00, once: how many of today's tasks are left
  R3 brief       end of quiet hours, today's tasks and open workflows
  R5 stale       a workflow open more than 24h gets one reminder
Guardrails, in order: rest mode (critical only), quiet hours (nothing), 45 min spacing
(critical, evening and brief exempt), dedup/snooze/dismiss.
In a car there are none. A deadline whose last reminder came up there is said once afterwards, also when it has passed.
While you're doing a chore, or said you're showering first, hungry, tired or out, only the brief and
the last hour before a deadline get through. The rest comes after it. Right after a nudge, only the brief
and what's critical do.
When nothing's getting crossed off, nudge.py decides.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import nudge, pick, scheduler, settings, tasks
from .asana.parse import display_name, open_subtasks
from .chore import Chore
from .morning import time_left
from .possible import OUT, Possible, is_home
from .timeutil import is_quiet
from .workflows import STALE

SPACING = timedelta(minutes=45)
STALE_AFTER = timedelta(hours=24)
EVENING = time(18)
LAST_REMINDER = "r1:1h"


@dataclass
class Candidate:
    rule: str            # "r1:3h", "r3", ...
    subject_key: str
    text: str
    critical: bool = False
    task: dict | None = None
    extra: dict = field(default_factory=dict)

    @property
    def family(self) -> str:
        return self.rule.split(":")[0]


def _at(day: date, t: time, tz) -> datetime:
    return datetime.combine(day, t, tzinfo=tz)


def _key(task: dict) -> str:
    return f"{task['source']}:{task['external_id']}:{task['due_on']}"


# ---------- rules ----------

async def r1_deadlines(conn, now, tz) -> list[Candidate]:
    day = now.astimezone(tz).date()
    out = []
    cur = await conn.execute("SELECT subject_key FROM held_deadlines")
    held = {row["subject_key"] for row in await cur.fetchall()}
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND due_at IS NOT NULL AND due_on BETWEEN %s AND %s",
        (day - timedelta(days=1), day + timedelta(days=2)))
    for t in await cur.fetchall():
        left = t["due_at"] - now
        when = t["due_at"].astimezone(tz)
        if left <= timedelta():
            if _key(t) in held:   # as its last reminder, so not if you've had that one
                out.append(Candidate(LAST_REMINDER, _key(t), f"Was due at {when:%a %H:%M}: {t['name']}", True, t))
            continue
        for window, limit, critical in (("1h", 1, True), ("3h", 3, True), ("24h", 24, False)):
            if left <= timedelta(hours=limit):
                out.append(Candidate(f"r1:{window}", _key(t), f"Due at {when:%a %H:%M}: {t['name']}",
                                     critical, t))
                break
    return out


def _last_reminders(cands: list[Candidate]) -> list[str]:
    return [c.subject_key for c in cands if c.rule == LAST_REMINDER]


async def hold_deadlines(conn, now, tz) -> None:
    """You're in a car. What you'd be reminded of now for the last time isn't forgotten, however the ride ends."""
    start, end = await settings.quiet_hours(conn)
    if not is_quiet(now, start, end, tz):
        await conn.execute("INSERT INTO held_deadlines SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING",
                           (_last_reminders(await r1_deadlines(conn, now, tz)),))


async def _let_go_of_deadlines(conn, cands: list[Candidate]) -> None:
    """You've had the reminder, or done it, or moved it, or it's from two days ago."""
    await conn.execute(
        "DELETE FROM held_deadlines h WHERE subject_key <> ALL(%s::text[]) OR EXISTS"
        " (SELECT 1 FROM suggestions s WHERE s.subject_key = h.subject_key AND s.rule = %s)",
        (_last_reminders(cands), LAST_REMINDER))


async def r2_evening(conn, now, tz, location=None) -> list[Candidate]:
    """"4 tasks are left today (95 minutes). 1 has no estimate." Blocked ones don't count, as in the
    Obsidian plugin. Its Static Day tasks do, and don't need an estimate. It's about what you can do now, where
    you are, and says how many more there are. With nothing to do now it waits until there's something."""
    day = now.astimezone(tz).date()
    if now < _at(day, EVENING, tz):
        return []
    possible, machines = await Possible.load(conn, now, location), await pick.Machines.load(conn, now)
    items, not_now = [], []
    for t in await time_left(conn, now, tz):
        unit = pick.Unit(t, "", 0.0, t["left"])
        machines.place(unit)   # marks what a machine does
        if t["blocked"]:
            continue
        why = possible.why_not(unit)
        if why:
            not_now.append(why)
        else:
            items.append(t)
    if not items:
        return []
    minutes = sum(t["left"] for t in items)
    text = f"{len(items)} task{'s are' if len(items) > 1 else ' is'} left today" + (f" ({minutes} minutes)." if minutes else ".")
    unknown = sum(not (t["minutes"] or tasks.is_pinned(t) or any(s["minutes"] for s in open_subtasks(t["subtasks"])))
                  for t in items)
    if unknown:
        text += f" {unknown} {'has' if unknown == 1 else 'have'} no estimate."
    for why, n in Counter(not_now).items():
        text += f" {n} more {'is' if n == 1 else 'are'} " + ("for when you're home." if why == OUT else f"outside, and {why}.")
    return [Candidate("r2", f"evening:{day}", text, extra={"tasks": items, "until": _at(day + timedelta(days=1), time(), tz)})]


async def r3_brief(conn, now, tz, workflow_lines: list[str]) -> list[Candidate]:
    start, end = await settings.quiet_hours(conn)
    local = now.astimezone(tz)
    begins = _at(local.date(), end, tz)
    if is_quiet(now, start, end, tz) or not begins <= local < begins + timedelta(hours=4):
        return []
    day = local.date()
    items = await tasks.open_due(conn, day)
    text = "Good morning. Nothing is due today."   # the app lists the tasks below it
    if items:
        text = f"Good morning. {len(items)} task{'s' if len(items) > 1 else ''} today."
    # Only how many: they aren't today's. Anything older is ignored.
    if left := len(await tasks.open_due(conn, day - timedelta(days=1))):
        text += f" {left} {'is' if left == 1 else 'are'} left from yesterday."
    return [Candidate("r3", f"brief:{day}", " ".join([text, *workflow_lines]),
                      extra={"tasks": items, "until": now + timedelta(hours=16)})]


async def r5_stale(conn, now, tz) -> list[Candidate]:
    out = await is_home(conn, now) is False
    cur = await conn.execute(
        "SELECT * FROM workflows WHERE closed_at IS NULL AND started_at < %s"
        " AND NOT (%s AND data ? %s)",   # out, you can't do anything about it, so it waits like its reminders
        (now - STALE_AFTER, out, scheduler.FROM_HOME))
    return [Candidate("r5", f"workflow:{w['id']}:stale",
                      f"Your {w['kind']} has been open for over a day. Still going?", extra={"workflow": w})
            for w in await cur.fetchall()]


# ---------- guardrails ----------

async def _too_soon(conn, now) -> bool:
    """The last one was too recent. Critical ones, the evening's and the brief don't count."""
    cur = await conn.execute(
        "SELECT max(sent_at) AS last FROM suggestions WHERE split_part(rule, ':', 1) IN ('r1', 'r5') AND NOT critical")
    last = (await cur.fetchone())["last"]
    return last is not None and now - last < SPACING


async def _blocked_by_history(conn, c: Candidate, now) -> bool:
    """Dedup, snooze and dismiss/done for this subject."""
    cur = await conn.execute(
        "SELECT rule, response, snooze_until, sent_at FROM suggestions WHERE subject_key = %s", (c.subject_key,))
    for r in await cur.fetchall():
        if r["rule"] == c.rule:
            return True  # already sent this one
        if r["response"] in ("done", "dismissed") and c.task is not None:
            return True
        if r["response"] == "snoozed" and r["snooze_until"] and r["snooze_until"] > now:
            return True
    return False


async def filter_candidates(conn, cands: list[Candidate], now, tz) -> list[Candidate]:
    if await settings.resting(conn, now):
        cands = [c for c in cands if c.critical]
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz):
        return []
    if await settings.waits_until(conn, now) is not None:
        cands = [c for c in cands if c.rule in ("r1:1h", "r3")]
    nudged = await nudge.last_one(conn)
    if nudged is not None and now - nudged < timedelta(minutes=await settings.number(conn, "apart_minutes")):
        cands = [c for c in cands if c.critical or c.family == "r3"]   # the next look is in 5 minutes
    if await _too_soon(conn, now):
        cands = [c for c in cands if c.critical or c.family in ("r2", "r3")]
    return [c for c in cands if not await _blocked_by_history(conn, c, now)]


PRIORITY = {"r3": 1, "r1": 2, "r2": 3, "r5": 4}


def best(cands: list[Candidate]) -> Candidate | None:
    if not cands:
        return None
    return min(cands, key=lambda c: (not c.critical, PRIORITY[c.family]))


# ---------- asking ----------

async def ask(conn, asker, c: Candidate, now) -> None:
    """Record it and put it in the app."""
    cur = await conn.execute(
        "INSERT INTO suggestions (rule, subject_key, critical, sent_at, text, task_id, url)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (c.rule, c.subject_key, c.critical, now, c.text, (c.task or {}).get("id"), (c.task or {}).get("url")))
    sid = (await cur.fetchone())["id"]
    if c.family == "r1":
        chore = Chore(c.task["external_id"], display_name(c.task["name"]))
        await asker.ask(conn, "deadline", chore, c.text.replace(c.task["name"], chore.name), now,
                        suggestion_id=sid, lasts=timedelta(days=1), why=c.rule)
    elif c.family == "r5":
        wf = c.extra["workflow"]
        await asker.ask(conn, "workflow", None, c.text, now, suggestion_id=sid, workflow_id=wf["id"],
                        workflow_seq=wf["data"]["seq"], workflow_state=STALE)
    else:   # the evening's takes the place of the morning's
        await asker.ask(conn, "brief", None, c.text, now, suggestion_id=sid, lasts=c.extra["until"] - now,
                        task_gids=tuple(t["external_id"] for t in c.extra["tasks"] if t["source"] == "asana"))


async def run_once(conn, asker, now, tz, workflow_lines: list[str] | None = None, location=None) -> Candidate | None:
    cands = (await r1_deadlines(conn, now, tz) + await r2_evening(conn, now, tz, location)
             + await r3_brief(conn, now, tz, workflow_lines or []) + await r5_stale(conn, now, tz))
    await _let_go_of_deadlines(conn, cands)
    chosen = best(await filter_candidates(conn, cands, now, tz))
    if chosen is not None:
        async with conn.transaction():
            await ask(conn, asker, chosen, now)
    return chosen


def again_handler(asker):
    """Scheduler handler: a deadline you snoozed comes back."""
    async def handle(conn, ev, late, now):
        cur = await conn.execute("SELECT * FROM suggestions WHERE id = %s", (ev["payload"]["suggestion_id"],))
        s = await cur.fetchone()
        if s is None or s["response"] != "snoozed" or not s["rule"].startswith("r1") or s["task_id"] is None:
            return
        task = await tasks.get(conn, s["task_id"])
        last = s["rule"] == "r1:1h"   # snoozed for an hour, so it always comes after the time
        if task is None or task["completed_at"] is not None:
            return
        if not last and (task["due_at"] is None or task["due_at"] <= now):
            return
        cur = await conn.execute("SELECT 1 FROM suggestions WHERE subject_key = %s AND rule LIKE 'r1%%' AND id > %s LIMIT 1",
                                 (s["subject_key"], s["id"]))
        if await cur.fetchone() is not None:
            return   # a later one has been sent since
        if (until := await settings.waits_until(conn, now)) is not None and not last:
            await scheduler.schedule(conn, "nudge_again", until, ev["payload"])
        else:
            await ask(conn, asker, Candidate(s["rule"], s["subject_key"], s["text"], s["critical"], task), now)
    return handle


# ---------- I'm free ----------

async def suggestion(conn, now, tz, bandit, kind: str = "free", rng=None) -> Candidate | None:
    """One pick for when you say you're free, by the model if it's live."""
    units, ahead = await pick.candidates(conn, now, tz, bandit.location)
    if not units:
        return None
    chosen = None
    if await bandit.live(conn):
        chosen = await bandit.guarded(conn, "choosing a task",
                                      bandit.chooser(conn, now, kind)(pick.first_choice(units), ahead))
    unit, live = chosen or (pick.choose(units, rng), None)
    # What the learned models need to log this pick (see bandit/shadow.py).
    extra = {"unit": unit, "getting_ahead": ahead, "live": live, "options": pick.chances(units),
             "propensity": live["propensity"] if live else pick.chance(units, unit)}
    return Candidate("free", unit.subject_key, unit.label, task=unit.task, extra=extra)
