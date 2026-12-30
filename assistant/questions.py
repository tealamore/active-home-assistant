"""What the app asks, and what each answer does.

A nudge suggests a chore. Doing it shows a quiet note until it's done, and asks "Still on it?"
if that takes much longer than it should. Not this asks what's
blocking you, once, and the answer decides what comes next: a shower or another chore first
with this one after it, some quiet time, or nothing until tomorrow. Finishing something brings the next
one (whats_next.py). Every question can be dismissed: that closes it, and says nothing about the chore.

`ask` opens a question, `answer` handles an answer, and `settle` does what happens when you
don't answer. Nothing here sends anything: the app reads the current question, and
`settle` runs with the 30-second timer loop, so all of it survives a restart.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from psycopg import sql
from psycopg.types.json import Jsonb

from . import completion, crossed, morning, pick, ride, rules, scheduler, settings, tasks, views, watcher, workflows
from .chore import NUDGES, Chore
from .possible import Possible
from .sessions import Sessions
from .asana.parse import parse_subtask_estimate
from .timeutil import clock_time, is_quiet, quiet_end
from .whats_next import WhatsNext
from .workflows import WORKFLOWS

log = logging.getLogger(__name__)

MESSAGES = ["timer", "notice"]   # each of these stands by itself: a new one never replaces another
ABOUT_A_TASK = [*NUDGES[:1], *NUDGES[2:], "deadline"]   # these go away once their task is done
GAME = ["how_long", "pick_chore", "time_up"]
CLOCKS = timedelta(minutes=1)   # your phone's clock and this one can differ
STILL_ON_TIME = timedelta(minutes=5)
LOUDNESS = {"ring": 0, "normal": 1, "silent": 2}
LABELS = {
    "nudge": {"doing": "Doing it", "snooze": "Snooze", "not_this": "Not this", "another": "Something else"},
    "blocked_by": {"shower": "I want to shower", "hungry": "I'm hungry", "tired": "I'm tired", "other": "Other",
                   "not_today": "Not today", "out": "I'm out"},
    "after_blocker": {"now": "Now", "60": "In 1 hour", "120": "In 2 hours"},
    "tiny_task": {"doing": "Doing it", "no": "Dismiss"},
    "morning": {"move": "Move to tomorrow", "bump": "Move them to today", "undo": "Undo", "keep": "Keep the plan"},
    "deadline": {"completed": "Completed", "snooze": "Snooze 1 hour", "dismiss": "Dismiss"},
    "timer": {"ok": "Dismiss"}, "brief": {"ok": "Dismiss"}, "notice": {"ok": "Dismiss"},
    "how_long": {"60": "1 hour", "120": "2 hours", "no_plan": "No plan", "working": "I'm working"},
    "pick_chore": {"task": "This one"},
    # Your phone offers "stopped" by itself, when it rings and can't reach us.
    "time_up": {"doing": "Doing it", "snooze": "Snooze", "not_this": "Not this", "stopped": "I've stopped"},
    "in_progress": {"completed": "Done", "going": "Still going", "stop": "Stop for now", "running": "It's running",
                    "done": "Done"},
}
# "Next: Litter for 5 minutes?" A notification has room for the first three.
NEXT = {"doing": "Start", "another": "Something else", "not_this": "Not this", "snooze": "Snooze"}


@dataclass(frozen=True)
class Answer:
    id: UUID
    option: str
    answered_at: datetime
    gid: str | None = None
    subtask: str | None = None
    text: str | None = None
    gids: tuple[str, ...] = ()          # for a morning question: the tasks to move
    change_ids: tuple[UUID, ...] = ()   # and what to undo
    via: str = "app"                    # or "plugin": Obsidian, so your phone hasn't heard what follows from it


class BadAnswer(Exception):
    """This answer can't be given to this question. Sending it again won't help."""


class NoQuestion(Exception):
    pass


class NotStarted(Exception):
    """This task can't be started, or it was started too long ago to still be going."""


def labels(q: dict) -> dict[str, str]:
    if q["kind"] == "workflow":   # each step has its own
        own = workflows.choices(q["workflow_state"])
    else:
        own = NEXT if q["is_next"] else LABELS[q["kind"]]
    # There's a way out of every question, also of one that's added later.
    return own if "Dismiss" in own.values() else {**own, "dismiss": "Dismiss"}


def options(q: dict) -> list[str]:
    """What can be answered. A morning question's depend on the day, so `view` narrows them down."""
    ids = list(labels(q))
    if q["kind"] == "time_up":
        ids.remove("stopped")
    if q["kind"] == "how_long":
        ids.remove("no_plan" if q["about_video"] else "working")
    if q["kind"] in ("nudge", "time_up") and not q["snoozes_left"]:
        ids.remove("snooze")
    if q["kind"] == "nudge" and not (q["asked_for"] or q["is_next"]):
        ids.remove("another")
    if q["kind"] == "in_progress":
        # Something that isn't on your list can't be completed in Asana, only finished.
        ids = ["done", "dismiss"] if q["gid"] is None else ["completed", "going", "stop", "running", "dismiss"]
        if q["gid"] is not None and not q["checks"]:
            ids.remove("going")
        if q["reminder"]:
            ids.remove("running")   # it asks about one that was running
    return ids


def _chore(q: dict, prefix: str = "") -> Chore | None:
    if q[prefix + "name"] is None:
        return None
    return Chore(q[prefix + "gid"], q[prefix + "name"], q[prefix + "subtask"],
                 q["then_block" if prefix else "block_minutes"])


def _called(kind: str, id: UUID) -> str:
    """What the log calls a question: "nudge 1f0c9a2e". Never its text, which names your tasks."""
    return f"{kind} {str(id)[:8]}"


class Asker:
    """Puts a question in the app. The parts that only ask need no more than this."""

    def __init__(self, phone, tz=None):
        self.phone, self.tz = phone, tz

    async def ask(self, conn, kind: str, chore: Chore | None, text: str, now: datetime, *, alert: str = "normal",
                  then: Chore | None = None, show_at: datetime | None = None, lasts: timedelta | None = None,
                  id: UUID | None = None, reasons: tuple[str, ...] = (), task_gids: tuple[str, ...] = (),
                  why: str | None = None, **more) -> UUID:
        """Open a question. `why` is for the log. One that shows now takes the place of an earlier one about the same thing,
        but not of the reminder that another chore should be done by now: nothing else would tell you.
        `more` is for columns that only some kinds use."""
        id, show_at = id or uuid4(), show_at or now
        chore, after = chore or Chore(None, ""), then or Chore(None, None)
        row = {"id": id, "kind": kind, "alert": alert, "text": text, "created_at": now, "show_at": show_at,
               "expires_at": show_at + lasts if lasts else None, **more,
               "gid": chore.gid, "name": chore.name, "subtask": chore.subtask, "block_minutes": chore.block_minutes,
               "then_gid": after.gid, "then_name": after.name, "then_subtask": after.subtask, "then_block": after.block_minutes}
        if show_at <= now and more.get("session_id") is not None:   # a game's questions come before a nudge
            await conn.execute(
                "UPDATE questions SET status = 'replaced' WHERE status = 'open' AND show_at <= %s AND (session_id = %s"
                " OR (session_id IS NULL AND kind = ANY(%s) AND (NOT reminder OR gid = %s)))",
                (now, more["session_id"], NUDGES, chore.gid))
        elif show_at <= now and kind not in MESSAGES:
            await conn.execute(
                "UPDATE questions SET status = 'replaced' WHERE status = 'open' AND session_id IS NULL AND show_at <= %(now)s"
                " AND kind = ANY(%(kinds)s) AND workflow_id IS NOT DISTINCT FROM %(workflow)s"
                " AND ((kind <> 'deadline' AND NOT reminder) OR gid = %(gid)s)",
                {"now": now, "kinds": NUDGES if kind in NUDGES else [kind], "workflow": more.get("workflow_id"), "gid": chore.gid})
        await conn.execute(sql.SQL("INSERT INTO questions ({}) VALUES ({})").format(
            sql.SQL(", ").join(map(sql.Identifier, row)), sql.SQL(", ").join(map(sql.Placeholder, row))), row)
        for i, reason in enumerate(reasons):
            await conn.execute("INSERT INTO question_reasons VALUES (%s, %s, %s)", (id, i, reason))
        for i, gid in enumerate(task_gids):
            await conn.execute("INSERT INTO question_tasks VALUES (%s, %s, %s)", (id, i, gid))
        log.info("%s asked%s%s%s", _called(kind, id), f" about task {chore.gid}" if chore.gid else "",
                 f", to show at {clock_time(show_at)}" if show_at > now else "", f": {why}" if why else "")
        return id

    async def timer(self, conn, event: dict, late: bool, now: datetime) -> None:
        """Scheduler handler: a timer went off."""
        text = f"Timer: {event['payload'].get('label', 'Timer')}"
        if scheduler.waited(event):
            text += f". It went off {views.at_time(event['due_at'], now, self.tz)}."
        await self.ask(conn, "timer", None, (scheduler.LATE_PREFIX if late else "") + text, now)

    async def waiting_on(self, conn, workflow_id: int) -> UUID | None:
        """The open question about this workflow, if any."""
        cur = await conn.execute("SELECT q.id FROM questions q JOIN workflows w ON w.id = q.workflow_id WHERE w.id = %s"
                                 " AND q.status = 'open' AND q.workflow_seq = (w.data->>'seq')::int ORDER BY q.show_at DESC LIMIT 1",
                                 (workflow_id,))
        row = await cur.fetchone()
        return row and row["id"]


class Questions(Asker):
    """What becomes of the questions: which one shows, what you answer, and what follows from that."""

    def __init__(self, tz, phone, engine, bandit, morning):
        super().__init__(phone, tz)
        self.workflows, self.bandit, self.morning = engine, bandit, morning
        self.sessions = Sessions(self, tz)   # games and videos
        self.next = WhatsNext(self, tz)

    @asynccontextmanager
    async def alone(self, conn):
        """One change at a time: an answer, the timer loop and a second phone can all arrive at once."""
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext('questions'))")
            yield

    # ---------- asking ----------

    async def nudge(self, conn, unit: pick.Unit, text: str, now: datetime, *, suggestion_id: int | None = None,
                    reasons: tuple[str, ...] = (), lasts: timedelta | None = None, why: str | None = None) -> UUID:
        async with self.alone(conn):
            return await self.ask(conn, "nudge", Chore.of(unit), text, now, snoozes_left=2,
                                  suggestion_id=suggestion_id, reasons=reasons, lasts=lasts, why=why)

    async def free(self, conn, now: datetime, kind: str = "free") -> UUID | None:
        """You're free: suggest something now. None if there's nothing to suggest. You asked, so quiet
        hours, rest and the other limits don't apply, but what you turned down today is left out."""
        async with self.alone(conn):
            return await self.suggest(conn, now, kind, asked_for=True, why="you're free")

    async def suggest(self, conn, now: datetime, kind: str, *, rule: str = "free", lead: str = "", **more) -> UUID | None:
        """The choice between everything you can do now, by the model if it's live. None if there's nothing.
        `rule` is what the suggestion is filed under, and `more` is for `ask`."""
        found = await rules.suggestion(conn, now, self.tz, self.bandit, kind)
        if found is None:
            return None
        unit, text = found.extra["unit"], lead + views.phrase(found.extra["unit"])
        if found.extra["getting_ahead"]:
            text += views.getting_ahead(unit)
        cur = await conn.execute(
            "INSERT INTO suggestions (rule, subject_key, sent_at, text, task_id, url) VALUES (%s, %s, %s, %s, %s, %s)"
            " RETURNING id", (rule, found.subject_key, now, text, unit.task["id"], unit.task["url"]))
        suggestion = (await cur.fetchone())["id"]
        await self.bandit.log_choice(conn, found, suggestion, now, kind)
        return await self.ask(conn, "nudge", Chore.of(unit), text, now, snoozes_left=2, suggestion_id=suggestion,
                              lasts=await self._time(conn, "nudge_lasts_minutes"), **more)

    async def start(self, conn, id: UUID, gid: str, subtask: str | None, block_minutes: int | None, at: datetime,
                    now: datetime) -> None:
        """You start a task yourself, at `at`. From then on it's the same as tapping "Doing it" on a nudge: it
        takes the place of what you were doing, and of a game's ring. The phone makes the id, so sending one
        twice starts it once."""
        async with self.alone(conn):
            cur = await conn.execute("SELECT 1 FROM questions WHERE id = %s", (id,))
            if await cur.fetchone() is None:
                chore, at = await self._to_start(conn, gid, subtask, block_minutes, now), min(at, now)
                if at + (await self._doing_time(conn, chore))[1] <= now:
                    raise NotStarted("That was too long ago to still be going.")
                await self._start(conn, {"session_id": None, "suggestion_id": None}, chore, now, id=id, since=at,
                                  why="you started it yourself")

    async def about_load(self, conn, workflow_id: int, now: datetime) -> UUID | None:
        """You want to say how far a load is, without being asked. None if there's no such load any more."""
        async with self.alone(conn):
            return await self.workflows.early(conn, workflow_id, now)

    async def _chores_done(self, conn, now: datetime) -> None:
        """Completing "Switch laundry" or "Put away laundry" says the same as the laundry's own buttons, wherever you
        complete it. The time counts from then."""
        await self.workflows.take_back(conn, now)
        cur = await conn.execute(
            "SELECT c.id, c.kind AS part, c.name, c.crossed_at, COALESCE(t.name, c.name) AS task, array_agg(w.id) AS loads"
            " FROM workflows w JOIN crossed_off c ON c.kind IN ('task', 'subtask', 'pomodoro') AND c.crossed_at >= w.started_at"
            # The second is for a load from before it kept that.
            "  AND CASE WHEN w.data ? 'heard' THEN c.id > (w.data->>'heard')::bigint ELSE c.noticed_at > w.updated_at END"
            " LEFT JOIN tasks t ON t.source = c.source AND t.external_id = c.external_id"
            " WHERE w.closed_at IS NULL GROUP BY c.id, t.id ORDER BY c.crossed_at, c.id")
        chores = await cur.fetchall()
        if not chores:
            return
        machines = await pick.Machines.load(conn, now)
        for c in chores:
            said = machines.chore(pick.Unit({"name": c["task"]}, "", 0.0, subtask=None if c["part"] == "task" else c["name"]))
            if said and said[0] in WORKFLOWS:
                await self.workflows.chore_done(conn, *said, c, now)
        await self.workflows.heard(conn, max(c["id"] for c in chores))

    async def doing(self, conn, now: datetime) -> dict | None:
        """The question about the task you're doing now. Never a shower, or a machine that runs by itself."""
        cur = await conn.execute("SELECT * FROM questions WHERE status = 'open' AND kind = 'in_progress' AND NOT reminder"
                                 " AND gid IS NOT NULL AND show_at <= %s ORDER BY show_at DESC, created_at DESC LIMIT 1", (now,))
        return await cur.fetchone()

    async def _to_start(self, conn, gid: str, subtask: str | None, block_minutes: int | None, now: datetime) -> Chore:
        task = await tasks.by_gid(conn, gid)
        if task is None or not await self.still_open(conn, Chore(gid, "", subtask)):
            raise NotStarted("That isn't on the list any more.")
        for unit in pick.units(task, now.astimezone(self.tz).date()):
            if (unit.subtask, unit.block_minutes) == (subtask, block_minutes):
                return Chore.of(unit)
        if block_minutes is not None:
            raise NotStarted("That task has no such block.")
        return Chore(gid, pick.name_of(task, subtask), subtask)   # with no estimate, say

    async def _again(self, conn, q: dict, chore: Chore, at: datetime, now: datetime, snoozes_left: int = 2) -> UUID:
        """The chore comes back later (or now), after a snooze or once what was blocking it is out of the way.
        In a game it rings then."""
        s = await self.sessions.of(conn, q)
        if s is not None:
            return await self.sessions.later(conn, s, chore, at, now)
        asked = q["asked_already"] or q["kind"] != "nudge"
        return await self.ask(conn, "nudge", chore, f"{chore.name}?", now, show_at=max(at, now),
                              snoozes_left=snoozes_left, asked_already=asked, suggestion_id=q["suggestion_id"], is_next=q["is_next"],
                              lasts=await self._time(conn, "nudge_lasts_minutes"))

    async def _start(self, conn, q: dict, chore: Chore, now: datetime, then: Chore | None = None, *, id: UUID | None = None,
                     since: datetime | None = None, began: datetime | None = None, why: str | None = None) -> UUID:
        """You're doing it, `since` then or now: a quiet note until you say how it went. If you've been at it
        for longer, `began` is when you started."""
        s = (await self.sessions.of(conn, q)
             # You tapped "I'm free" or Start in a game: during a break, or before the next one.
             or await self.sessions.on_a_break(conn) or await self.sessions.ringing(conn))
        if s is not None:
            await self.sessions.pause(conn, s)
        text = f"{chore.name} first." if then else f"Paused for {chore.name}" if s else f"Doing: {chore.name}"
        since = since or now
        check, lasts = await self._doing_time(conn, chore)
        return await self.ask(conn, "in_progress", chore, text, now, alert="silent", then=then, session_id=s and s["id"],
                              lasts=lasts, suggestion_id=q["suggestion_id"], id=id, show_at=since, why=why,
                              check_at=check and since + check, doing_since=began or since)

    async def _doing_time(self, conn, chore: Chore) -> tuple[timedelta | None, timedelta]:
        """How long after you start a chore it asks whether you're still on it, and how long until its note goes
        away and something else may ask. A mistyped estimate can't keep everything quiet for days."""
        task = chore.gid and await tasks.by_gid(conn, chore.gid)
        if not task:   # a shower, say
            return None, await self._time(conn, "in_progress_minutes")
        minutes = chore.block_minutes or (parse_subtask_estimate(chore.subtask)[0] if chore.subtask else task["minutes"])
        check = await self._time(conn, "no_estimate_minutes")
        if minutes:
            estimate = min(timedelta(minutes=minutes), most := await self._time(conn, "longest_unasked_minutes"))
            check = min(estimate + max(estimate / 2, await self._time(conn, "over_estimate_minutes")), most)
        return check, check + 2 * await self._time(conn, "ask_again_minutes")

    async def over_time(self, conn, now: datetime) -> bool:
        """Whether it's time to ask if you're still on something."""
        cur = await conn.execute("SELECT 1 FROM questions WHERE status = 'open' AND check_at <= %s", (now,))
        return await cur.fetchone() is not None

    async def still_on_it(self, conn, now: datetime) -> None:
        """Ask about what's taking long, and once more if you don't answer. In quiet hours or a rest it only
        shows, without a sound, and isn't asked again."""
        async with self.alone(conn):
            cur = await conn.execute("SELECT * FROM questions WHERE status = 'open' AND check_at <= %s", (now,))
            for q in await cur.fetchall():
                if not await self.still_open(conn, _chore(q)):
                    continue   # `settle` closes it
                quiet = await self._not_before(conn, now, "in_progress") is not None
                wait, last = await self._time(conn, "ask_again_minutes"), quiet or q["checks"] == 1
                since = q["check_at"] if now - q["check_at"] <= STILL_ON_TIME else now   # the PC may have been off
                await self.ask(conn, "in_progress", _chore(q), f"Still on {q['name']}?", now,
                               alert="silent" if quiet else "normal", then=_chore(q, "then_"),
                               show_at=since, lasts=wait if last else 2 * wait, check_at=None if last else since + wait,
                               checks=q["checks"] + 1, doing_since=q["doing_since"], session_id=q["session_id"],
                               suggestion_id=q["suggestion_id"], why="it's taking longer than its estimate")

    async def _time(self, conn, key: str) -> timedelta:
        return timedelta(minutes=await settings.number(conn, key))

    # ---------- reading ----------

    async def _due(self, conn, now: datetime, untold: bool = False, nudges: bool = True) -> dict | None:
        """What to show now: the loudest question that's due, then the newest."""
        cur = await conn.execute("SELECT * FROM questions WHERE status = 'open' AND show_at <= %s"
                                 " AND (told_at IS NULL OR NOT %s) AND (kind <> 'nudge' OR %s)", (now, untold, nudges))
        return min(await cur.fetchall(), key=lambda q: (LOUDNESS[q["alert"]], -q["show_at"].timestamp()), default=None)

    async def current(self, conn, now: datetime) -> dict | None:
        q = await self._due(conn, now)
        return q and await self.view(conn, q, now)

    async def untold(self, conn, now: datetime) -> dict | None:
        """The next question to push: one that's due and that the app doesn't know about yet. A nudge that
        couldn't be pushed in time isn't tried again in quiet hours, or once you're resting. None in a car."""
        if await ride.holding(conn):
            return None
        nudges = await self._not_before(conn, now, "nudge") is None
        return await self._due(conn, now, untold=True, nudges=nudges)

    async def after_ride(self, conn, now: datetime) -> None:
        """What waited comes all at once, so one of them makes a sound, and nothing rings. Nudges come later."""
        waiting = "status = 'open' AND told_at IS NULL AND kind <> 'nudge' AND show_at <= %(now)s AND alert"
        await conn.execute(
            f"UPDATE questions SET alert = 'silent' WHERE {waiting} <> 'silent' AND id IS DISTINCT FROM"
            f" (SELECT id FROM questions WHERE {waiting} = 'normal' ORDER BY show_at DESC, created_at DESC, id LIMIT 1)", {"now": now})

    async def told(self, conn, id: UUID, now: datetime) -> None:
        await conn.execute("UPDATE questions SET told_at = %s WHERE id = %s AND told_at IS NULL", (now, id))

    async def get(self, conn, id: UUID, now: datetime) -> dict:
        cur = await conn.execute("SELECT * FROM questions WHERE id = %s", (id,))
        q = await cur.fetchone()
        if q is None:
            raise NoQuestion
        return await self.view(conn, q, now)

    async def listing(self, conn, now: datetime, recent: bool) -> list[dict]:
        """The open ones that are due, or the last 50 whatever became of them, newest first."""
        cur = await conn.execute("SELECT * FROM questions WHERE show_at <= %s AND (%s OR status = 'open')"
                                 " ORDER BY show_at DESC, created_at DESC LIMIT 50", (now, recent))
        return [await self.view(conn, q, now) for q in await cur.fetchall()]

    async def view(self, conn, q: dict, now: datetime) -> dict:
        """A question as the app gets it. If it's due, it needs no push after this."""
        if q["show_at"] <= now:
            await self.told(conn, q["id"], now)
        cur = await conn.execute("SELECT text FROM question_reasons WHERE question_id = %s ORDER BY position", (q["id"],))
        reasons = [r["text"] for r in await cur.fetchall()]
        chore, shown, changed, offered = _chore(q), [], [], options(q)
        if q["kind"] == "morning":
            day = q["created_at"].astimezone(self.tz).date()
            shown, changed = await self._asked_about(conn, q["id"], now), await morning.changes(conn, day)
            offered = morning.offered(offered, shown, changed, day)
        elif q["kind"] == "brief":
            shown = await self._asked_about(conn, q["id"], now)
        elif q["kind"] in ("blocked_by", "pick_chore"):   # for blocked_by, the ones that could have to come first
            s = await self.sessions.of(conn, q) if q["kind"] == "pick_chore" else None
            possible = s and await Possible.load(conn, now, self.bandit.location, s["ring_at"])
            shown = [t for t in await views.choices(conn, now, self.tz, possible=possible)
                     if (t["gid"], t["pick"]["subtask"]) != (chore.gid, chore.subtask)]
        elif q["kind"] != "after_blocker" and chore.gid is not None:
            shown = await views.one(conn, chore.gid, now, self.tz, chore.subtask, chore.block_minutes)
        return {"id": str(q["id"]), "kind": q["kind"], "status": q["status"],
                "session_id": q["session_id"] and str(q["session_id"]),
                "alert": q["alert"], "text": q["text"],
                "options": [{"id": o, "label": labels(q)[o]} for o in offered],
                "tasks": shown, "changes": changed, "allow_text": q["kind"] in ("blocked_by", "pick_chore"), "reasons": reasons,
                "created_at": views.utc(q["created_at"]), "expires_at": views.utc(q["expires_at"])}

    async def _asked_about(self, conn, id: UUID, now: datetime) -> list[dict]:
        cur = await conn.execute("SELECT gid FROM question_tasks WHERE question_id = %s ORDER BY position", (id,))
        return [t for r in await cur.fetchall() for t in await views.one(conn, r["gid"], now, self.tz, None, None)]

    # ---------- answering ----------

    async def answer_morning(self, conn, id: UUID, a: Answer, now: datetime) -> str | None:
        """Do what you answered to a morning question, before `answer` records it: Asana can take a
        while, and nothing else should wait for that. Safe to do again if it fails halfway."""
        cur = await conn.execute(
            "SELECT ARRAY(SELECT gid FROM question_tasks WHERE question_id = q.id) AS shown FROM questions q"
            " WHERE id = %s AND kind = 'morning' AND status = 'open'"
            " AND NOT EXISTS (SELECT 1 FROM answers WHERE id = %s)", (id, a.id))
        q = await cur.fetchone()
        if q is None:
            return None
        if (a.option in ("bump", "move") and not a.gids) or (a.option == "undo" and not a.change_ids):
            raise BadAnswer("bump and move need task_gids, and undo needs change_ids.")
        await conn.commit()   # let go of everything first
        # Late tasks move only if you saw them: more can have turned up since.
        gids = tuple(g for g in a.gids if g in q["shown"]) if a.option == "bump" else a.gids
        return await self.morning.act(a.option, gids, a.change_ids, now)

    async def answer(self, conn, id: UUID, a: Answer, now: datetime, told: str | None = None) -> dict:
        """Handle an answer and return the reply. The same answer again gets the same reply, and an
        answer to an old question is ignored, with three exceptions: something you completed, a step of
        the laundry that hasn't moved on, and one that you gave before the question ran out. It's also
        ignored if what you completed couldn't be saved."""
        async with self.alone(conn):
            cur = await conn.execute("SELECT * FROM questions WHERE id = %s", (id,))
            q = await cur.fetchone()
            if q is None:
                raise NoQuestion
            cur = await conn.execute("SELECT reply FROM answers WHERE id = %s", (a.id,))
            before = await cur.fetchone()
            if before is not None:
                return before["reply"]
            if a.option not in labels(q):
                raise BadAnswer(f"{q['kind']} has no such option.")
            # Your phone may have been offline: what counts is when you tapped.
            at = min(max(a.answered_at, q["show_at"]), now)
            if q["kind"] == "workflow" and q["status"] == "replaced":   # reminded since you tapped
                cur = await conn.execute(
                    "SELECT * FROM questions WHERE status = 'open' AND workflow_id = %s AND workflow_seq = %s"
                    " AND workflow_state = %s", (q["workflow_id"], q["workflow_seq"], q["workflow_state"]))
                q = await cur.fetchone() or q
            if q["kind"] == "in_progress" and q["status"] == "replaced":   # asked whether you're still on it since
                cur = await conn.execute("SELECT * FROM questions WHERE gid = %s AND doing_since = %s"
                                         " ORDER BY show_at DESC, created_at DESC LIMIT 1", (q["gid"], q["doing_since"]))
                q = await cur.fetchone() or q
            if q["kind"] == "nudge" and q["status"] == "replaced":   # asked again since
                cur = await conn.execute(
                    "SELECT * FROM questions WHERE status = 'open' AND kind = 'nudge' AND asked_again > %s AND gid = %s"
                    " AND (subtask, block_minutes, suggestion_id) IS NOT DISTINCT FROM (%s, %s::int, %s::bigint)",
                    (q["asked_again"], q["gid"], q["subtask"], q["block_minutes"], q["suggestion_id"]))
                q = await cur.fetchone() or q
            if q["status"] == "open" or await self._in_time(conn, q, a, now):
                if a.option not in options(q) and a.option != "stopped":
                    raise BadAnswer("That option isn't offered on this question.")
                named = await self._named(conn, a, now) if a.option in ("other", "task") else None
                accepted = a.option != "completed" or await self._complete(conn, q, a, at, now)
                await conn.execute("UPDATE questions SET status = 'answered' WHERE id = %s", (q["id"],))
                if q["kind"] == "morning":
                    next_id = None if a.option in ("keep", "dismiss") else await self.morning.after(conn, now, told)
                elif a.option == "dismiss":
                    next_id = await self._dismissed(conn, q, at, now)
                else:
                    next_id = await getattr(self, f"_on_{q['kind']}")(conn, q, a, at, now, named)
                if a.option == "stop" and next_id is None and q["session_id"] is None:
                    await self.next.soon(conn, at)
            else:
                named = next_id = None
                accepted = a.option == "completed" and q["gid"] is not None and await self._complete(conn, q, a, at, now)
            if accepted and a.option == "completed":
                next_id = next_id or await self.whats_next(conn, now)
            # Reading it here would count as your phone having it.
            following = await self.get(conn, next_id, now) if next_id and a.via == "app" else None
            reply = {"status": "accepted" if accepted else "ignored", "session": await self.sessions.current(conn),
                     "question": following}
            await conn.execute(
                "INSERT INTO answers (id, question_id, option, gid, name, answered_at, received_at, accepted, reply)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (a.id, id, a.option, named.gid if named else None, named.name if named else None, a.answered_at, now,
                 accepted, Jsonb(reply)))
            until = await settings.waits_until(conn, now)
            log.info("%s answered: %s%s%s", _called(q["kind"], id), a.option, "" if accepted else ", but it was too late",
                     f". Nothing else asks before {clock_time(until)}" if until else "")
            return reply

    async def whats_next(self, conn, now: datetime) -> UUID | None:
        """You've completed something. Whatever goes wrong here, that still counts."""
        try:
            async with self.alone(conn):
                return await self.next.offer(conn, now)
        except Exception:
            log.exception("couldn't offer what's next")
            return None

    async def _in_time(self, conn, q: dict, a: Answer, now: datetime) -> bool:
        """Whether you answered before this ran out, and it still fits. If so, what followed from your
        silence is taken back. A time from before it was asked, or from the future, is a wrong clock and
        doesn't count: the answer came after the end, and nothing says that you gave it earlier."""
        if q["status"] == "expired" and q["kind"] == "workflow":
            return await self.workflows.still_there(conn, q)
        if q["status"] != "expired" or q["expires_at"] is None or q["kind"] not in [*NUDGES, *GAME]:
            return False
        if a.option not in [*options(q), "stopped"]:
            return False
        if not (q["doing_since"] or q["show_at"]) - CLOCKS <= a.answered_at <= min(q["expires_at"] + CLOCKS, now):
            return False
        if now - a.answered_at > await self._time(conn, "in_progress_minutes"):
            return False   # whatever you started is over by now, and a ring could come at night
        cur = await conn.execute(   # you've said something else since
            "SELECT 1 FROM answers a JOIN questions o ON o.id = a.question_id WHERE a.accepted AND o.kind = ANY(%s)"
            " AND o.session_id IS NOT DISTINCT FROM %s AND LEAST(a.answered_at, a.received_at) > %s LIMIT 1",
            ([*NUDGES, *GAME], q["session_id"], a.answered_at))
        if await cur.fetchone() is not None or not await self.still_open(conn, _chore(q)):
            return False
        if q["session_id"] is not None:
            return await self.sessions.unanswered(conn, q)
        if q["kind"] == "blocked_by":
            await settings.let_go(conn, "not_today")
        return True

    async def _named(self, conn, a: Answer, now: datetime) -> Chore:
        """The chore you picked, or said has to come first."""
        if a.gid is None:
            if not a.text:
                raise BadAnswer(f"{a.option} needs a task_gid or text.")
            return Chore(None, a.text)
        task = await tasks.by_gid(conn, a.gid)
        if task is None:
            raise BadAnswer("There's no such task.")
        for unit in pick.units(task, now.astimezone(self.tz).date()):   # it may have lost its due date by now
            if unit.subtask == a.subtask:
                return Chore.of(unit)
        return Chore(a.gid, pick.name_of(task, a.subtask), a.subtask)

    async def _respond(self, conn, q: dict, response: str, outcome: str | None, now: datetime,
                       until: datetime | None = None) -> None:
        """Note on the suggestion behind this question how it went: `response` decides whether the task
        is suggested again, and `outcome` is what the models learn from."""
        sid = q["suggestion_id"]
        task = await tasks.by_gid(conn, q["gid"]) if sid is None and q["gid"] is not None else None
        if task is not None:   # a game's ring
            cur = await conn.execute(
                "INSERT INTO suggestions (rule, subject_key, sent_at, text, task_id) VALUES ('app', %s, %s, %s, %s) RETURNING id",
                (pick.subject(task), now, q["text"], task["id"]))
            sid = (await cur.fetchone())["id"]
        if sid is None:
            return
        await conn.execute("UPDATE suggestions SET response = %s, responded_at = %s, snooze_until = %s WHERE id = %s",
                           (response, now, until, sid))
        if outcome is not None:
            await self.bandit.resolve_suggestion(conn, sid, outcome, now)

    async def _on_nudge(self, conn, q, a, at, now, named) -> UUID | None:
        chore = _chore(q)
        if a.option == "doing":
            return await self._start(conn, q, chore, now)
        if a.option == "another":
            await self._respond(conn, q, "rerolled", "rerolled", now)
            lead = "Next: " if q["is_next"] else ""
            return (await self.suggest(conn, now, "another", lead=lead, why="you asked for something else",
                                       **{key: q[key] for key in ("asked_for", "is_next", "finished_id")})
                    or await self.next.nothing_left(conn, now))
        if a.option == "snooze":
            key = "snooze_minutes" if q["snoozes_left"] == 2 else "second_snooze_minutes"
            until = at + await self._time(conn, key)
            await self._respond(conn, q, "snoozed", "snoozed", now, until)
            await self._again(conn, q, chore, until, now, q["snoozes_left"] - 1)
            return None   # it comes back by itself; there's nothing to show now
        return await self._not_this(conn, q, at, now)

    async def _not_this(self, conn, q, at, now) -> UUID | None:
        chore = _chore(q)
        if q["asked_already"]:   # one question a time: this just keeps it for later
            return await self._for_later(conn, q, at, now)
        return await self.ask(conn, "blocked_by", chore, "What's blocking you?", now, suggestion_id=q["suggestion_id"],
                              session_id=q["session_id"],
                              lasts=timedelta(seconds=await settings.number(conn, "blocked_by_seconds")))

    async def _for_later(self, conn, q, at, now) -> None:
        """The chore stays on your list, and isn't suggested for a while. In a game it's for the next break."""
        await self._respond(conn, q, "snoozed", None, now, now + await self._time(conn, "not_today_minutes"))
        await self._next_break(conn, q, _chore(q), at, now)

    async def _next_break(self, conn, q, chore: Chore | None, at, now) -> None:
        s = await self.sessions.of(conn, q)
        if s is not None and s["paused"]:   # back to the game, without asking how long
            await self.sessions.resume(conn, s, now, ask=False)
            s = await self.sessions.of(conn, q)
        if s is not None:
            await self.sessions.next_break(conn, s, chore, at, now)

    async def _dismissed(self, conn, q, at, now) -> None:
        """You closed it. That isn't an answer: nothing counts as done, moved or turned down, and nothing is asked
        in its place. To the models it's one that you left unanswered."""
        if q["kind"] in ("nudge", "time_up", "blocked_by", "after_blocker"):
            await self._for_later(conn, q, at, now)
        elif q["kind"] == "in_progress":   # in a game, what was to come after it is for the next break
            await self._next_break(conn, q, _chore(q, "then_"), at, now)
        elif q["kind"] == "how_long" and (s := await self.sessions.of(conn, q)) is not None:
            await self.sessions.how_long(conn, s, "no_plan", at, now)
        elif q["kind"] == "deadline":
            await self._respond(conn, q, "dismissed", None, now)
        elif q["kind"] == "workflow":
            await self.workflows.dismissed(conn, q, at)
        # With "pick_chore" the break keeps the first one on the list.

    async def _on_blocked_by(self, conn, q, a, at, now, named) -> UUID | None:
        chore = _chore(q)
        if a.option == "not_today":
            await self._not_today(conn, q, at, now)
            return None
        # The task was fine and the moment wasn't, or the other way round for "other".
        outcome = "rerolled" if a.option == "other" else "snoozed"
        if a.option in ("shower", "other"):
            await self._respond(conn, q, "snoozed", outcome, now, now + await self._time(conn, "in_progress_minutes"))
            return await self._start(conn, q, named or Chore(None, "Shower"), now, then=chore)
        until, s = at + await self._time(conn, f"{a.option}_minutes"), await self.sessions.of(conn, q)
        await self._respond(conn, q, "snoozed", outcome, now, until)
        await settings.hold(conn, until, a.option)
        if s is None:
            await self.sessions.hold_ring(conn, until, now)   # of a game that this wasn't about
        elif a.option != "hungry":
            await self.sessions.mute(conn, s)   # for the rest of the game
        if a.option == "hungry":
            await self._again(conn, q, chore, until, now)
        if a.option == "tired":
            return await self._offer_tiny(conn, q, now)
        return None

    async def _not_today(self, conn, q: dict, at: datetime, now: datetime) -> None:
        await self._respond(conn, q, "dismissed", "dismissed", now)
        s = await self.sessions.of(conn, q)
        if s is not None:
            await self.sessions.next_break(conn, s, None, at, now)   # with another chore
        else:
            await settings.hold(conn, at + await self._time(conn, "not_today_minutes"), "not_today")

    async def _offer_tiny(self, conn, q: dict, now: datetime) -> UUID | None:
        longest = await settings.number(conn, "tiny_minutes")
        units, _ = await pick.candidates(conn, now, self.tz, self.bandit.location)
        tiny = pick.choose([u for u in units if u.minutes and u.minutes <= longest])
        if tiny is None:
            return None
        return await self.ask(conn, "tiny_task", Chore.of(tiny), f"Resting is fine. If you want something tiny: {tiny.name}?",
                              now, alert="silent", lasts=await self._time(conn, "in_progress_minutes"),
                              suggestion_id=q["suggestion_id"], session_id=q["session_id"])

    async def _on_tiny_task(self, conn, q, a, at, now, named) -> UUID | None:
        return await self._start(conn, {**q, "suggestion_id": None}, _chore(q), now) if a.option == "doing" else None

    async def _on_after_blocker(self, conn, q, a, at, now, named) -> UUID | None:
        if a.option == "now":
            return await self._start(conn, q, _chore(q), now)
        s = await self.sessions.of(conn, q)
        if s is not None:
            await self.sessions.resume(conn, s, now, ask=False)
        await self._again(conn, q, _chore(q), at + timedelta(minutes=int(a.option)), now)
        return None

    async def _on_how_long(self, conn, q, a, at, now, named) -> UUID | None:
        s = await self.sessions.of(conn, q)
        return s and await self.sessions.how_long(conn, s, a.option, at, now)

    async def _on_pick_chore(self, conn, q, a, at, now, named) -> None:
        s = await self.sessions.of(conn, q)
        if s is not None:
            await self.sessions.chosen(conn, s, named, now)

    async def _on_time_up(self, conn, q, a, at, now, named) -> UUID | None:
        s, chore = await self.sessions.of(conn, q), _chore(q)
        if s is None or a.option == "stopped":
            return s and await self.sessions.stopped(conn, s, now)
        if a.option == "doing":
            return await self._start(conn, q, chore, now)
        if a.option == "snooze":
            return await self.sessions.snooze(conn, s, q, chore, at, now)
        return await self._not_this(conn, q, at, now)

    async def _on_in_progress(self, conn, q, a, at, now, named) -> UUID | None:
        if a.option == "going":
            return await self._start(conn, q, _chore(q), now, then=_chore(q, "then_"), since=at, began=q["doing_since"])
        if a.option == "running":
            return await self._running(conn, q, now)
        return await self._then(conn, q, now)

    async def _then(self, conn, q: dict, now: datetime) -> UUID | None:
        """What came first is out of the way, so ask about the chore that was waiting on it."""
        then = _chore(q, "then_")
        s = await self.sessions.of(conn, q)
        if then is None or not await self.still_open(conn, then):
            return s and await self.sessions.resume(conn, s, now)
        return await self.ask(conn, "after_blocker", then, f"{then.name} now, or in 1 or 2 hours?", now, asked_already=True,
                              session_id=q["session_id"],
                              lasts=await self._time(conn, "in_progress_minutes"), suggestion_id=q["suggestion_id"])

    async def _complete(self, conn, q: dict, a: Answer, at: datetime, now: datetime) -> bool:
        """Whether it's completed now. The answer's id becomes the completion's, so the app can undo it."""
        cur = await conn.execute(
            "SELECT 1 FROM answers a JOIN questions o ON o.id = a.question_id WHERE a.option = 'completed' AND a.accepted"
            " AND (o.id = %s OR (o.gid = %s AND o.doing_since = %s))"
            " AND NOT EXISTS (SELECT 1 FROM completions c WHERE c.id = a.id AND c.state = 'undone') LIMIT 1",
            (q["id"], q["gid"], q["doing_since"]))
        if await cur.fetchone() is not None:
            return True   # tapped on two phones, or on the note and on "Still on it?": a block would count twice
        try:
            saved = await completion.save(conn, id=a.id, via=a.via, gid=q["gid"], subtask=q["subtask"],
                                          block_minutes=q["block_minutes"], completed_at=at, now=now)
        except completion.NotCompleted:
            return False   # the task left your list, or changed, while you were doing it
        return saved != completion.NOT_FOUND

    async def _running(self, conn, q: dict, now: datetime) -> UUID | None:
        """It runs by itself: remember that about it, ask again when it should be done, and offer
        something that needs you meanwhile."""
        task = await tasks.by_gid(conn, q["gid"])
        if task is not None:
            machines = await pick.Machines.load(conn, now)
            until = now + await self._time(conn, "running_minutes")
            unit = pick.Unit(task, "", 0.0, subtask=q["subtask"])
            machine = await machines.start(conn, unit, now, until, WORKFLOWS)
            machines.place(unit)   # marks what a machine does
            if machine in WORKFLOWS and unit.later_step:   # "Switch laundry": it's the dryer that runs
                load, said = await self.workflows.open_one(conn, machine), machines.chore(unit)
                if load is not None and said and (option := workflows.says(*said, load["state"])):
                    await self.workflows.press(conn, load["id"], load["data"]["seq"], option, now)
            elif machine in WORKFLOWS:
                await self.workflows.begin(conn, machine, now)   # its own reminders take it from here
            else:
                await crossed.record_step(conn, q["gid"], f"{q['name']}: started", now)
                await self.ask(conn, "in_progress", _chore(q), f"{q['name']} should be done by now.", now, show_at=until,
                               reminder=True)
        s = await self.sessions.of(conn, q)
        if s is not None:   # back to the game
            return await self.sessions.resume(conn, s, now)
        units, ahead = await pick.candidates(conn, now, self.tz, self.bandit.location)
        needs_you = pick.choose([u for u in units if not u.self_running and u.task["external_id"] != q["gid"]])
        if needs_you is None or ahead:
            return None
        return await self.ask(conn, "nudge", Chore.of(needs_you), f"While that runs: {views.phrase(needs_you)}", now,
                              asked_already=True)

    async def _on_workflow(self, conn, q, a, at, now, named) -> UUID | None:
        """The step's own timers count from when you tapped."""
        return await self.workflows.answer(conn, q, a.option, at, now)

    async def _on_message(self, conn, q, a, at, now, named) -> None:
        """You've seen it."""

    _on_timer = _on_brief = _on_notice = _on_message

    async def _on_deadline(self, conn, q, a, at, now, named) -> None:
        if a.option == "completed":
            await self._respond(conn, q, "done", None, now)
        else:
            until = at + timedelta(hours=1)
            await self._respond(conn, q, "snoozed", None, now, until)
            await scheduler.schedule(conn, "nudge_again", until, {"suggestion_id": q["suggestion_id"], "follow_up": True})

    async def still_open(self, conn, chore: Chore) -> bool:
        if chore.gid is None:
            return True
        task = await tasks.by_gid(conn, chore.gid)
        if task is None or task["completed_at"] is not None:
            return False
        return chore.subtask is None or any(s["text"] == chore.subtask and not s["done"] for s in task["subtasks"])

    async def why_not(self, conn, chore: Chore | None, now: datetime, at: datetime | None = None) -> str | None:
        """Why this chore can't be done now (or at `at`), or None if it can. What you typed yourself always can."""
        unit = await views.part(conn, chore.gid, now, self.tz, chore.subtask, chore.block_minutes) if chore and chore.gid else None
        return unit and (await Possible.load(conn, now, self.bandit.location, at)).why_not(unit)

    # ---------- when nobody answers ----------

    async def reported(self, conn, device: str, report, now: datetime) -> None:
        """A watcher says what's in front."""
        async with self.alone(conn):
            if await watcher.save(conn, device, report, now):
                await self.sessions.check(conn, now, last_words=device if report.stopping else None)
                await self.sessions.keep_going(conn, now)

    async def settle(self, conn, now: datetime) -> None:
        """Close what ran out or no longer applies, and keep back what shouldn't show now. Safe to
        run any number of times."""
        async with self.alone(conn):
            await self.sessions.check(conn, now)   # first: after the PC was off, nothing old should ring
            cur = await conn.execute(
                "UPDATE questions SET status = 'expired' WHERE status = 'open' AND expires_at <= %s RETURNING *", (now,))
            for q in await cur.fetchall():
                log.info("%s ran out without an answer", _called(q["kind"], q["id"]))
                if q["kind"] == "blocked_by":
                    await self._not_today(conn, q, q["expires_at"], now)
                else:
                    await self.sessions.ran_out(conn, q, now)
            await self._chores_done(conn, now)
            await conn.execute(   # it moved on some other way
                "UPDATE questions q SET status = 'expired' FROM workflows w WHERE q.status = 'open' AND w.id = q.workflow_id"
                " AND (w.closed_at IS NOT NULL OR (w.data->>'seq')::int <> q.workflow_seq)")
            cur = await conn.execute(   # you hadn't finished that after all
                "UPDATE questions q SET status = 'expired' WHERE status = 'open' AND finished_id IS NOT NULL"
                " AND NOT EXISTS (SELECT 1 FROM crossed_off c WHERE c.id = q.finished_id) RETURNING id")
            if await cur.fetchone() is not None:
                await self.next.soon(conn, now)
            cur = await conn.execute("SELECT * FROM questions WHERE status = 'open' AND show_at <= %s"
                                     " ORDER BY show_at, created_at", (now,))
            for q in await cur.fetchall():
                came_back = q["show_at"] > q["created_at"]
                if q["kind"] in ABOUT_A_TASK and not await self.still_open(conn, _chore(q)):
                    # You crossed it off somewhere else.
                    await conn.execute("UPDATE questions SET status = 'expired' WHERE id = %s", (q["id"],))
                    if q["kind"] == "in_progress":
                        await self._then(conn, q, now)
                elif q["kind"] not in NUDGES or q["session_id"] is not None:
                    pass   # a reminder has its own times, and so does a game
                elif came_back and (later := await self._not_before(conn, now, q["kind"])) is not None:
                    await conn.execute("UPDATE questions SET show_at = %s, expires_at = expires_at + (%s - show_at)"
                                       " WHERE id = %s", (later, later, q["id"]))
                elif came_back and q["kind"] == "nudge" and (why := await self.why_not(conn, _chore(q), now)):
                    # Let go of, not kept for later: one that waits would hold back the nudges that you can do.
                    log.info("%s didn't come back: %s", _called(q["kind"], q["id"]), why)
                    await conn.execute("UPDATE questions SET status = 'expired' WHERE id = %s", (q["id"],))
                elif came_back and q["kind"] == "nudge":   # it replaces what was showing, as a new one does
                    # Of several that come back at once, the one you put off last stays.
                    await conn.execute("UPDATE questions SET status = 'replaced' WHERE status = 'open'"
                                       " AND session_id IS NULL AND kind = ANY(%s) AND kind <> 'in_progress'"
                                       " AND (show_at, created_at, id) < (%s, %s, %s)",
                                       (NUDGES, q["show_at"], q["created_at"], q["id"]))
            await self.sessions.keep_going(conn, now)

    async def _not_before(self, conn, now: datetime, kind: str) -> datetime | None:
        """When quiet hours or rest end, if it's either now. For a nudge, also when you're done with what
        you're doing, or no longer hungry, tired, out or in a car, or it's no longer Not today."""
        start, end = await settings.quiet_hours(conn)
        if is_quiet(now, start, end, self.tz):
            return quiet_end(now, start, end, self.tz)
        if await settings.resting(conn, now):
            return await settings.rest_until(conn)
        if kind != "nudge":
            return None
        return max(filter(None, (await settings.waits_until(conn, now), await ride.quiet_until(conn, now))), default=None)
