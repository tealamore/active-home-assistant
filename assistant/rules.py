"""The proactive part: every 5 minutes, rules propose nudges, guardrails filter
them, and at most one is sent.

Rules (spec section 8):
  R1 deadlines   timed tasks ~24h (normal), 3h and 1h (critical) before;
                 date-only tasks 09:00 and 18:00 (critical) on the day; 19:00 heads-up the day before
  R2 digest      10:00, one message listing overdue tasks
  R3 brief       end of quiet hours, today's tasks and open workflows (exempt from the cap)
  R4 suggestion  13:00-21:00, nothing sent for 2h, max 2/day: one weighted-random pick
  R5 stale       a workflow open more than 24h gets one nudge
Guardrails, in order: rest mode (critical only), quiet hours (nothing), daily cap
(critical and brief exempt), 45 min spacing between non-critical, dedup/snooze/dismiss.
"""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from . import crossed, pick, scheduler, settings, tasks
from .asana.parse import display_name
from .chore import Chore
from .notify import Button, SendError
from .timeutil import is_quiet, quiet_end
from .workflows import STALE, WORKFLOWS

log = logging.getLogger(__name__)

SPACING = timedelta(minutes=45)
R4_GAP = timedelta(hours=2)
R4_MAX = 2
R4_HOURS = (time(13), time(21))
STALE_AFTER = timedelta(hours=24)
# Rules whose messages count toward the cap, spacing and the 2h gap. /free replies don't.
ENGINE_RULES = ("r1", "r2", "r3", "r4", "r5")


@dataclass
class Candidate:
    rule: str            # "r1:3h", "r4", ...
    subject_key: str
    text: str
    critical: bool = False
    task: dict | None = None
    task_buttons: bool = True   # Done / Snooze / Dismiss (+ Open in Asana)
    pick_another: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def family(self) -> str:
        return self.rule.split(":")[0]


def _day_start(now: datetime, tz) -> datetime:
    return datetime.combine(now.astimezone(tz).date(), time(), tzinfo=tz)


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


async def r2_digest(conn, now, tz) -> list[Candidate]:
    local = now.astimezone(tz)
    if local.time() < time(10):
        return []
    cur = await conn.execute(
        "SELECT name FROM tasks WHERE completed_at IS NULL AND due_on < %s ORDER BY due_on, name", (local.date(),))
    names = [r["name"] for r in await cur.fetchall()]
    if not names:
        return []
    text = "Overdue:\n" + "\n".join(f"  • {n}" for n in names[:30])
    return [Candidate("r2", f"digest:{local.date()}", text, task_buttons=False)]


async def r3_brief(conn, now, tz, workflow_lines: list[str]) -> list[Candidate]:
    start, end = await settings.quiet_hours(conn)
    local = now.astimezone(tz)
    begins = _at(local.date(), end, tz)
    if is_quiet(now, start, end, tz) or not begins <= local < begins + timedelta(hours=4):
        return []
    day = local.date()
    items = await tasks.open_due_by(conn, day)
    body = tasks.format_today(items, day)
    text = "Good morning. Today:\n" + body + ("\n\n" + "\n".join(workflow_lines) if workflow_lines else "")
    return [Candidate("r3", f"brief:{day}", text, task_buttons=False,
                      extra={"tasks": items, "day": day, "workflows": workflow_lines})]


async def r4_suggest(conn, now, tz, rng=None, ignore_limits=False, chooser=None) -> list[Candidate]:
    """chooser(units, ahead) -> (unit, live info) replaces the weighted pick when the learned
    engine is live; the pool (and every exclusion in it) is the same either way."""
    local = now.astimezone(tz)
    if not ignore_limits:
        if not R4_HOURS[0] <= local.time() < R4_HOURS[1]:
            return []
        last = await _last_sent(conn, ENGINE_RULES)
        if last and now - last < R4_GAP:
            return []
        if await _count_today(conn, now, tz, ("r4",)) >= R4_MAX:
            return []
    units, ahead = await pick.candidates(conn, now, tz)
    if not units:
        return []
    live = None
    if chooser is not None:
        unit, live = await chooser(pick.first_choice(units), ahead)
    else:
        unit = pick.choose(units, rng)
    text = f"Got a few minutes? {unit.label}"
    if ahead:
        text += f"\nGetting ahead: due {unit.task['due_on']:%a}."
    # What the learned engine needs to log this pick (see bandit/shadow.py).
    extra = {"unit": unit, "getting_ahead": ahead, "live": live, "options": pick.chances(units),
             "propensity": live["propensity"] if live else pick.chance(units, unit)}
    return [Candidate("r4", unit.subject_key, text, task=unit.task, pick_another=True, extra=extra)]


async def r5_stale(conn, now, tz) -> list[Candidate]:
    cur = await conn.execute(
        "SELECT * FROM workflows WHERE closed_at IS NULL AND started_at < %s", (now - STALE_AFTER,))
    return [Candidate("r5", f"workflow:{w['id']}:stale",
                      f"Your {w['kind']} has been open for over a day. Still going?", task_buttons=False, extra={"workflow": w})
            for w in await cur.fetchall()]


# ---------- guardrails ----------

async def _last_sent(conn, rules, critical: bool | None = None) -> datetime | None:
    cur = await conn.execute(
        "SELECT max(sent_at) AS t FROM suggestions WHERE split_part(rule, ':', 1) = ANY(%s)"
        " AND (%s::boolean IS NULL OR critical = %s)", (list(rules), critical, critical))
    return (await cur.fetchone())["t"]


async def _count_today(conn, now, tz, rules, critical: bool | None = None) -> int:
    cur = await conn.execute(
        "SELECT count(*) AS n FROM suggestions WHERE sent_at >= %s AND split_part(rule, ':', 1) = ANY(%s)"
        " AND (%s::boolean IS NULL OR critical = %s)",
        (_day_start(now, tz), list(rules), critical, critical))
    return (await cur.fetchone())["n"]


async def _blocked_by_history(conn, c: Candidate, now) -> bool:
    """Dedup, snooze and dismiss/done for this subject."""
    cur = await conn.execute(
        "SELECT rule, response, snooze_until, sent_at FROM suggestions WHERE subject_key = %s", (c.subject_key,))
    for r in await cur.fetchall():
        if r["rule"] == c.rule:
            return True  # already sent this one
        if r["response"] in ("done", "dismissed") and c.task_buttons:
            return True
        if r["response"] == "snoozed" and r["snooze_until"] and r["snooze_until"] > now:
            return True
    return False


async def filter_candidates(conn, cands: list[Candidate], now, tz) -> list[Candidate]:
    from .settings import resting

    if await resting(conn, now):
        cands = [c for c in cands if c.critical]
    start, end = await settings.quiet_hours(conn)
    if is_quiet(now, start, end, tz):
        return []
    cap = int(await settings.get(conn, "daily_cap", 6))
    capped = await _count_today(conn, now, tz, ENGINE_RULES, critical=False) - \
        await _count_today(conn, now, tz, ("r3",))
    if capped >= cap:
        cands = [c for c in cands if c.critical or c.family == "r3"]
    last = await _last_sent(conn, [r for r in ENGINE_RULES if r != "r3"], critical=False)
    if last and now - last < SPACING:
        cands = [c for c in cands if c.critical or c.family == "r3"]
    return [c for c in cands if not await _blocked_by_history(conn, c, now)]


PRIORITY = {"r3": 1, "r1": 2, "r2": 3, "r5": 4, "r4": 5}


def best(cands: list[Candidate]) -> Candidate | None:
    if not cands:
        return None
    return min(cands, key=lambda c: (not c.critical, PRIORITY.get(c.family, 9)))


# ---------- sending ----------

def buttons_for(c: Candidate, sid: int) -> list[list[Button]] | None:
    rows: list[list[Button]] = []
    if c.task_buttons:
        rows.append([("Done", f"sdone:{sid}"), ("Snooze 1h", f"ssnz:{sid}"), ("Dismiss", f"sdis:{sid}")])
    extra = []
    if c.pick_another:
        extra.append(("Pick another", f"another:{sid}"))
    url = (c.task or {}).get("url")
    if url and url.startswith("https://app.asana.com/"):
        extra.append(("Open in Asana", {"url": url}))
    if extra:
        rows.append(extra)
    unit = c.extra.get("unit")
    if unit is not None and unit.self_running and not unit.later_step:
        rows.append([("It's running", f"srun:{sid}")])
    return rows or None


def _short_brief(c: Candidate) -> str:
    """In the app the tasks are listed below it."""
    items, day = c.extra["tasks"], c.extra["day"]
    late = sum(t["due_on"] < day for t in items)
    if not items:
        text = "Good morning. Nothing is due today."
    else:
        text = f"Good morning. {len(items)} task{'s' if len(items) > 1 else ''} today" + (f", {late} of them late." if late else ".")
    return " ".join([text, *c.extra["workflows"]])


async def _deliver(conn, notifier, app, c: Candidate, sid: int, now) -> None:
    """To the app if it can show this kind of reminder, and to Telegram if not. Never both."""
    if c.family == "r1" and app is not None and await app.shown_by_app(conn, "deadline"):
        chore = Chore(c.task["external_id"], display_name(c.task["name"]))
        await app.ask(conn, "deadline", chore, c.text.replace(c.task["name"], chore.name), now,
                      suggestion_id=sid, lasts=timedelta(days=1))
    elif c.family == "r5" and app is not None and await app.shown_by_app(conn, "workflow"):
        wf = c.extra["workflow"]
        await app.ask(conn, "workflow", None, c.text, now, suggestion_id=sid, workflow_id=wf["id"],
                      workflow_seq=wf["data"]["seq"], workflow_state=STALE)
    elif c.family == "r3" and app is not None and await app.shown_by_app(conn, "brief"):
        await app.ask(conn, "brief", None, _short_brief(c), now, suggestion_id=sid, lasts=timedelta(hours=16),
                      task_gids=tuple(t["external_id"] for t in c.extra["tasks"] if t["source"] == "asana"))
    else:
        msg_id = await notifier.send(c.text, buttons_for(c, sid))
        await conn.execute("UPDATE suggestions SET tg_message_id = %s WHERE id = %s", (msg_id, sid))


async def send(conn, notifier, c: Candidate, now, on_sent=None, app=None) -> bool:
    """Record and send one nudge. Returns False (and records nothing) if Telegram is down.
    on_sent(conn, suggestion_id) runs in the same transaction after the send (the learned
    engine's log); it handles its own errors."""
    try:
        async with conn.transaction():
            cur = await conn.execute(
                "INSERT INTO suggestions (rule, subject_key, critical, sent_at, text, task_id, url)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (c.rule, c.subject_key, c.critical, now, c.text, (c.task or {}).get("id"),
                 (c.task or {}).get("url")))
            sid = (await cur.fetchone())["id"]
            await _deliver(conn, notifier, app, c, sid, now)
            if on_sent is not None:
                await on_sent(conn, sid)
    except SendError as e:
        log.warning("couldn't send nudge: %s", e)
        return False
    return True


async def _r4(conn, now, tz, rng, bandit) -> list[Candidate]:
    """R4 by the rules, or, when the learned engine is live, by the choice model with R4's
    window, gap and daily limit left to the timing model (once per 30-minute slot)."""
    if bandit is not None and await bandit.live(conn):
        if await bandit.slot_decided(conn, now):
            return []
        cands = await bandit.guarded(conn, "choosing a task", r4_suggest(
            conn, now, tz, rng, ignore_limits=True, chooser=bandit.chooser(conn, now, "r4")))
        if cands is not None:
            return cands
    return await r4_suggest(conn, now, tz, rng)


async def run_once(conn, notifier, now, tz, workflow_lines: list[str] | None = None, rng=None,
                   bandit=None, suggest: bool = True, app=None) -> Candidate | None:
    """`suggest` is whether R4 may: "Got a few minutes?". `app` is the app's questions."""
    # The app's brief has the overdue tasks already.
    in_brief = app is not None and await app.shown_by_app(conn, "brief")
    cands = (await r1_deadlines(conn, now, tz) + ([] if in_brief else await r2_digest(conn, now, tz))
             + await r3_brief(conn, now, tz, workflow_lines or []) + await r5_stale(conn, now, tz)
             + (await _r4(conn, now, tz, rng, bandit) if suggest else []))
    chosen = best(await filter_candidates(conn, cands, now, tz))
    if chosen is not None and chosen.family == "r4" and chosen.extra.get("live"):
        # It passed every hard limit; now the timing model decides whether this moment is worth it.
        if not await bandit.guarded(conn, "deciding the timing", bandit.timing_gate(conn, chosen, now)):
            return None
    on_sent = bandit.on_sent(chosen, now, "r4") if bandit is not None and chosen and chosen.family == "r4" else None
    if chosen and await send(conn, notifier, chosen, now, on_sent, app):
        return chosen
    return None


async def suggestion(conn, now, tz, bandit=None, kind: str = "free", rng=None) -> Candidate | None:
    """One pick for when you say you're free, by the models if they're live."""
    cands = None
    if bandit is not None and await bandit.live(conn):
        cands = await bandit.guarded(conn, "choosing a task", r4_suggest(
            conn, now, tz, rng, ignore_limits=True, chooser=bandit.chooser(conn, now, kind)))
    if cands is None:
        cands = await r4_suggest(conn, now, tz, rng, ignore_limits=True)
    if not cands:
        return None
    cands[0].rule = "free"
    return cands[0]


async def free(conn, notifier, now, tz, rng=None, bandit=None, kind: str = "free") -> str | None:
    """'I'm free': suggest something now. A direct reply, so the engine's limits don't apply,
    but done, dismissed, snoozed and passed-over tasks are still skipped."""
    c = await suggestion(conn, now, tz, bandit, kind, rng)
    if c is None:
        return "Nothing to suggest right now. Enjoy the free time!"
    on_sent = bandit.on_sent(c, now, kind) if bandit is not None else None
    if not await send(conn, notifier, c, now, on_sent):
        return "I couldn't send that, Telegram seems to be down."
    return None


# ---------- responses to nudge buttons ----------

async def respond(conn, sid: int, action: str, now, tz, bandit=None) -> str:
    cur = await conn.execute("SELECT * FROM suggestions WHERE id = %s FOR UPDATE", (sid,))
    s = await cur.fetchone()
    if s is None:
        return "That nudge is gone."
    if action not in ("done", "dismiss", "snooze"):
        raise ValueError(action)
    if bandit is not None:
        await bandit.resolve_suggestion(conn, sid, {"done": "done", "dismiss": "dismissed",
                                                    "snooze": "snoozed"}[action], now)
    if action == "done":
        await _set_response(conn, sid, "done", now)
        return f"Nice. {s['text']}\n(Marked done here. Asana is unchanged; use /today to complete it there.)"
    if action == "dismiss":
        await _set_response(conn, sid, "dismissed", now)
        return f"Dismissed. I won't bring this up again.\n{s['text']}"
    until = now + timedelta(hours=1)  # snooze, the only action left
    await _set_response(conn, sid, "snoozed", now, until)
    await scheduler.schedule(conn, "nudge_again", until, {"suggestion_id": sid, "follow_up": True})
    return f"Snoozed until {until.astimezone(tz):%H:%M}.\n{s['text']}"


async def running(conn, engine, sid: int, now, tz, bandit=None) -> str:
    """You started a chore that runs by itself. A workflow follows it if there is one, and otherwise
    nothing on that machine is suggested until it should be done."""
    cur = await conn.execute("SELECT * FROM suggestions WHERE id = %s FOR UPDATE", (sid,))
    s = await cur.fetchone()
    cur = await conn.execute("SELECT * FROM task_list WHERE id = %s", (s and s["task_id"],))
    task, machines = await cur.fetchone(), await pick.Machines.load(conn, now)
    # The suggestion ends with what it's about: "Got a few minutes? Dishes (15)".
    unit = task and next((u for u in pick.units(task, s["sent_at"].astimezone(tz).date())
                          if u.label in s["text"] and machines.of(u)), None)
    if unit is None:
        return "That nudge is gone."
    if bandit is not None:
        await bandit.resolve_suggestion(conn, sid, "done", now)
    until = now + timedelta(minutes=await settings.number(conn, "running_minutes"))
    machine = await machines.start(conn, unit, now, until, WORKFLOWS)
    if machine in WORKFLOWS:
        # Not marked done: the same task can hold the later steps, like folding.
        await _set_response(conn, sid, "snoozed", now, now)
        text, _ = await engine.start(conn, machine, now)
        return text
    await _set_response(conn, sid, "done", now)
    await crossed.record_step(conn, machine, f"{machine}: started", now)
    return f"Got it. I'll leave the {machine} alone until {until.astimezone(tz):%H:%M}.\n{s['text']}"


async def _set_response(conn, sid, response, now, snooze_until=None):
    await conn.execute(
        "UPDATE suggestions SET response = %s, responded_at = %s, snooze_until = %s WHERE id = %s",
        (response, now, snooze_until, sid))


async def pick_another(conn, notifier, sid: int, now, tz, rng=None, bandit=None) -> str:
    cur = await conn.execute("SELECT * FROM suggestions WHERE id = %s FOR UPDATE", (sid,))
    s = await cur.fetchone()
    if s is None:
        return "That nudge is gone."
    await _set_response(conn, sid, "rerolled", now)
    if bandit is not None:
        await bandit.resolve_suggestion(conn, sid, "rerolled", now)
    result = await free(conn, notifier, now, tz, rng, bandit, kind="another")
    return f"Skipped: {s['text']}" + (f"\n{result}" if result else "")


def nudge_again_handler(notifier, app=None):
    """Snoozed nudges come back as a fresh message with the same buttons."""
    async def handle(conn, ev, late, now):
        cur = await conn.execute("SELECT * FROM suggestions WHERE id = %s", (ev["payload"]["suggestion_id"],))
        s = await cur.fetchone()
        if s is None or s["response"] != "snoozed":
            return
        task = None
        if s["task_id"]:
            task = await tasks.get(conn, s["task_id"])
            if task is None or task["completed_at"] is not None:
                return  # finished meanwhile
        c = Candidate(s["rule"], s["subject_key"], s["text"], s["critical"], task or {"url": s["url"]})
        cur = await conn.execute(
            "INSERT INTO suggestions (rule, subject_key, critical, sent_at, text, task_id, url)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (s["rule"], s["subject_key"], s["critical"], now, s["text"], s["task_id"], s["url"]))
        sid = (await cur.fetchone())["id"]
        await _deliver(conn, notifier, app, c, sid, now)   # SendError -> scheduler retries
    return handle
