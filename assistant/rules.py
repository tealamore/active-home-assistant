"""Reminders, and one suggestion when you're free.

Every 5 minutes the rules propose reminders, the guardrails filter them, and at most one goes to the app:
  R1 deadlines   timed tasks ~24h (normal), 3h and 1h (critical) before;
                 date-only tasks 09:00 and 18:00 (critical) on the day; 19:00 heads-up the day before
  R3 brief       end of quiet hours, today's tasks and open workflows (exempt from the cap)
  R5 stale       a workflow open more than 24h gets one reminder
Guardrails, in order: rest mode (critical only), quiet hours (nothing), daily cap
(critical and brief exempt), 45 min spacing between non-critical, dedup/snooze/dismiss.
When nothing's getting crossed off, nudge.py decides.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import pick, settings, tasks
from .asana.parse import display_name
from .chore import Chore
from .timeutil import is_quiet
from .workflows import STALE

SPACING = timedelta(minutes=45)
STALE_AFTER = timedelta(hours=24)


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
    local = now.astimezone(tz)
    day = local.date()
    out = []
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND due_on BETWEEN %s AND %s",
        (day - timedelta(days=1), day + timedelta(days=2)))
    for t in await cur.fetchall():
        if t["due_at"]:
            left = t["due_at"] - now
            if left <= timedelta():
                continue
            for window, limit, critical in (("1h", 1, True), ("3h", 3, True), ("24h", 24, False)):
                if left <= timedelta(hours=limit):
                    when = t["due_at"].astimezone(tz)
                    out.append(Candidate(f"r1:{window}", _key(t), f"Due at {when:%a %H:%M}: {t['name']}",
                                         critical, t))
                    break
        elif t["due_on"] == day:
            if local >= _at(day, time(18), tz):
                out.append(Candidate("r1:18", _key(t), f"Still open, due today: {t['name']}", True, t))
            elif local >= _at(day, time(9), tz):
                out.append(Candidate("r1:9", _key(t), f"Due today: {t['name']}", False, t))
        elif t["due_on"] == day + timedelta(days=1) and local >= _at(day, time(19), tz):
            out.append(Candidate("r1:eve", _key(t), f"Heads-up, due tomorrow: {t['name']}", False, t))
    return out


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
    cur = await conn.execute("SELECT count(*) AS n FROM task_list WHERE completed_at IS NULL AND due_on < %s", (day,))
    if late := (await cur.fetchone())["n"]:   # only the number: they aren't today's
        text += f" {late} {'is' if late == 1 else 'are'} past due."
    return [Candidate("r3", f"brief:{day}", " ".join([text, *workflow_lines]), extra={"tasks": items})]


async def r5_stale(conn, now, tz) -> list[Candidate]:
    cur = await conn.execute(
        "SELECT * FROM workflows WHERE closed_at IS NULL AND started_at < %s", (now - STALE_AFTER,))
    return [Candidate("r5", f"workflow:{w['id']}:stale",
                      f"Your {w['kind']} has been open for over a day. Still going?", extra={"workflow": w})
            for w in await cur.fetchall()]


# ---------- guardrails ----------

async def _held_back(conn, now, tz) -> bool:
    """The daily cap is reached, or the last one was too recent. Critical ones and the brief don't count."""
    cur = await conn.execute(
        "SELECT max(sent_at) AS last, count(*) FILTER (WHERE sent_at >= %s) AS today FROM suggestions"
        " WHERE split_part(rule, ':', 1) IN ('r1', 'r5') AND NOT critical", (_at(now.astimezone(tz).date(), time(), tz),))
    sent = await cur.fetchone()
    return (sent["today"] >= int(await settings.get(conn, "daily_cap", 6))
            or (sent["last"] is not None and now - sent["last"] < SPACING))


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
    if await _held_back(conn, now, tz):
        cands = [c for c in cands if c.critical or c.family == "r3"]
    return [c for c in cands if not await _blocked_by_history(conn, c, now)]


PRIORITY = {"r3": 1, "r1": 2, "r5": 3}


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
                        suggestion_id=sid, lasts=timedelta(days=1))
    elif c.family == "r5":
        wf = c.extra["workflow"]
        await asker.ask(conn, "workflow", None, c.text, now, suggestion_id=sid, workflow_id=wf["id"],
                        workflow_seq=wf["data"]["seq"], workflow_state=STALE)
    else:
        await asker.ask(conn, "brief", None, c.text, now, suggestion_id=sid, lasts=timedelta(hours=16),
                        task_gids=tuple(t["external_id"] for t in c.extra["tasks"] if t["source"] == "asana"))


async def run_once(conn, asker, now, tz, workflow_lines: list[str] | None = None) -> Candidate | None:
    cands = (await r1_deadlines(conn, now, tz) + await r3_brief(conn, now, tz, workflow_lines or [])
             + await r5_stale(conn, now, tz))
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
        if task is not None and task["completed_at"] is None:
            await ask(conn, asker, Candidate(s["rule"], s["subject_key"], s["text"], s["critical"], task), now)
    return handle


# ---------- I'm free ----------

async def suggestion(conn, now, tz, bandit, kind: str = "free", rng=None) -> Candidate | None:
    """One pick for when you say you're free, by the model if it's live."""
    units, ahead = await pick.candidates(conn, now, tz)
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
