"""Multi-step activities, defined as data.

A workflow is a dict of states. A state either waits (a timer) and then moves
on, or prompts: it sends a message with buttons, and each button moves to
another state, snoozes, or pushes the prompt to tomorrow. Dismissing one moves
nothing on: it comes back once, later. While a state waits, you can still say that
it's over (`early`), with the buttons of the state after it. Adding a dishwasher is
a copy of LAUNDRY with different words.

The machine takes one load at a time, but the one before can still be open: it's in
the dryer, say, or waits to be put away.

Every transition bumps `data.seq`. Buttons and timers carry the seq they were
made for, so a stale button press or an old re-nudge does nothing.
"""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from uuid import UUID

from psycopg.types.json import Jsonb

from . import crossed, possible, scheduler, settings, views
from .pick import IN_THE_MACHINE

log = logging.getLogger(__name__)

RENUDGE_MINUTES = 30
RENUDGE_MAX = 3
DISMISSED_MINUTES = 120
EARLY_LASTS = timedelta(minutes=10)

# Buttons: (id for the app, label, action). Actions: ("go", state) | ("snooze", minutes) | ("tomorrow", "HH:MM")
LAUNDRY = {
    "kind": "laundry",
    "start": "washing",
    "states": {
        # wait: minutes, or the name of a setting holding minutes.
        # explicit=True: a timer you started, so it fires even in quiet hours.
        "washing": {"wait": "wash_minutes", "then": "wash_done", "explicit": True,
                    "status": "Washing", "early": "Is the washer done already?"},
        "wash_done": {"say": "Washer's done.", "buttons": [
            ("dryer", "Moved to dryer", ("go", "drying")),
            ("hang", "Hanging to dry", ("go", "put_away")),
            ("snooze", "Snooze 15m", ("snooze", 15)),
        ]},
        "drying": {"wait": "dry_minutes", "then": "dry_done", "explicit": True,
                   "status": "Drying", "early": "Is the dryer done already?"},
        "dry_done": {"say": "Dryer's done.", "buttons": [
            ("out", "Got them out", ("go", "put_away")),
            ("put_away", "All put away", ("go", "closed")),
            ("snooze", "Snooze 15m", ("snooze", 15)),
        ]},
        "put_away": {"wait": 120, "then": "put_away_due", "status": "Waiting to be put away",
                     "early": "Is the laundry put away?"},
        "put_away_due": {"say": "Time to put the laundry away.", "buttons": [
            ("put_away", "Put away", ("go", "closed")),
            ("snooze", "Snooze 1h", ("snooze", 60)),
            ("not_today", "Not today", ("tomorrow", "10:00")),
        ]},
    },
    # A chore on your list that says so too, by the words in it (machine_steps has them all): the button that it
    # stands for, and where the load has to be. Without any of them, it's the whole chore.
    "chores": [
        ({"away"}, "put_away", {"dry_done", "put_away", "put_away_due"}),
        ({"hang"}, "hang", {"washing", "wash_done"}),
        ({"switch", "move", "transfer", "dryer", "dry"}, "dryer", {"washing", "wash_done"}),
        (set(), "put_away", {"put_away", "put_away_due"}),
    ],
}

WORKFLOWS = {"laundry": LAUNDRY}
TAKE_BACK = timedelta(minutes=30)   # how long undoing such a chore also takes back what it did to the load
# If you tapped the button for another load this long before completing the chore, the chore can be about that one.
SWITCHED_BEFORE, PUT_AWAY_BEFORE = timedelta(hours=12), timedelta(minutes=30)
STALE = "stale"   # asked in the app when one has been open for over a day
STALE_CHOICES = {"still_going": "Still going", "close": "Close it"}


def buttons(states: dict, state: str) -> list[tuple]:
    """What can be answered in a state. In one that waits, what moves on the state after it."""
    if "wait" in states[state]:
        return [b for b in states[states[state]["then"]]["buttons"] if b[2][0] == "go"]
    return states[state]["buttons"]


def says(kind: str, words: set[str], state: str) -> str | None:
    """The button that completing a chore with these words stands for, if a load is where that makes sense."""
    for about, option, states in WORKFLOWS[kind]["chores"]:
        if about & words or about == words:
            return option if state in states else None
    return None


def _state_at(wf: dict, at: datetime) -> str:
    """Where a load was then. One from before it kept that counts as being there already."""
    been = reversed(wf["data"].get("entered", []))
    return next((state for state, since in been if datetime.fromisoformat(since) <= at), wf["state"])


def choices(state: str) -> dict[str, str]:
    """The answers to a step's question in the app: {id: label}. States have their own names across workflows."""
    if state == STALE:
        return STALE_CHOICES
    (states,) = [w["states"] for w in WORKFLOWS.values() if state in w["states"]]
    return {id: label for id, label, _ in buttons(states, state)}


class Engine:
    def __init__(self, asker, tz, overrides: dict[str, int | None] | None = None):
        self.asker, self.tz = asker, tz
        self.overrides = {k: v for k, v in (overrides or {}).items() if v}

    # ----- reading -----

    async def get(self, conn, workflow_id: int, lock: bool = False) -> dict | None:
        q = "SELECT * FROM workflows WHERE id = %s" + (" FOR UPDATE" if lock else "")
        cur = await conn.execute(q, (workflow_id,))
        return await cur.fetchone()

    async def open_one(self, conn, kind: str) -> dict | None:
        """The newest. If the machine isn't free, that's the one in it."""
        cur = await conn.execute("SELECT * FROM workflows WHERE kind = %s AND closed_at IS NULL"
                                 " ORDER BY started_at DESC, id DESC LIMIT 1", (kind,))
        return await cur.fetchone()

    async def open_all(self, conn) -> list[dict]:
        cur = await conn.execute("SELECT * FROM workflows WHERE closed_at IS NULL ORDER BY started_at")
        return await cur.fetchall()

    async def minutes(self, conn, wait) -> int:
        if isinstance(wait, int):
            return wait
        return int(self.overrides.get(wait) or await settings.get(conn, wait, 60))

    def describe(self, wf: dict, now: datetime) -> str:
        state = WORKFLOWS[wf["kind"]]["states"].get(wf["state"], {})
        name = wf["kind"].capitalize()
        if "wait" in state:
            due = wf["data"].get("due_at") and datetime.fromisoformat(wf["data"]["due_at"])
            # Past that, it's waiting until you're home.
            when = f", {'next step' if due > now else 'done'} at {due.astimezone(self.tz):%H:%M}" if due else ""
            return f"{name}: {state['status']}{when}."
        return f"{name}: {state.get('say', wf['state'])} (waiting for you)"

    # ----- changing -----

    async def begin(self, conn, kind: str, now: datetime) -> bool:
        """Open a workflow. False if there's one in the machine. One that has got further doesn't matter."""
        cur = await conn.execute(
            "INSERT INTO workflows (kind, state, data, started_at, updated_at) VALUES (%s, 'new', jsonb_build_object('seq', 0,"
            "  'heard', (SELECT COALESCE(max(id), 0) FROM crossed_off)), %s, %s)"
            " ON CONFLICT (kind) WHERE closed_at IS NULL AND state IN ('new', 'washing', 'wash_done') DO NOTHING RETURNING *",
            (kind, now, now))
        wf = await cur.fetchone()
        if wf is None:
            return False
        wf = await self.enter(conn, wf, WORKFLOWS[kind]["start"], now)
        await crossed.record_step(conn, wf["id"], f"{kind}: started", now)
        return True

    async def enter(self, conn, wf: dict, state: str, now: datetime, late: bool = False,
                    finished: datetime | None = None) -> dict:
        seq = wf["data"].get("seq", 0) + 1
        data = {**{key: wf["data"][key] for key in ("heard",) if key in wf["data"]}, "seq": seq,
                "entered": [*wf["data"].get("entered", []), (state, now.isoformat())]}
        # Started at home, or you've been there with it since. Its reminders then wait while you're out.
        if scheduler.FROM_HOME in wf["data"] or await possible.is_home(conn, now):
            data[scheduler.FROM_HOME] = True
        if state == "closed":
            await conn.execute(
                "UPDATE scheduled_events SET status = 'cancelled' WHERE workflow_id = %s AND status = 'pending'",
                (wf["id"],))
            cur = await conn.execute(
                "UPDATE workflows SET state = 'closed', data = %s, updated_at = %s, closed_at = %s"
                " WHERE id = %s RETURNING *", (Jsonb(data), now, now, wf["id"]))
            return await cur.fetchone()
        spec = WORKFLOWS[wf["kind"]]["states"][state]
        if "wait" in spec:
            due = now + timedelta(minutes=await self.minutes(conn, spec["wait"]))
            data["due_at"] = due.isoformat()
            await self._later(conn, "wf_step", due, {**wf, "data": data}, follow_up=not spec.get("explicit"))
        cur = await conn.execute(
            "UPDATE workflows SET state = %s, data = %s, updated_at = %s WHERE id = %s RETURNING *",
            (state, Jsonb(data), now, wf["id"]))
        wf = await cur.fetchone()
        if "say" in spec:
            await self.prompt(conn, wf, now, late=late, finished=finished)
        return wf

    async def _later(self, conn, kind: str, due: datetime, wf: dict, **fields) -> None:
        """Something the workflow does later, unless it has moved on by then."""
        home = {key: True for key in wf["data"] if key == scheduler.FROM_HOME}
        await scheduler.schedule(conn, kind, due, {"workflow_id": wf["id"], "seq": wf["data"]["seq"], **home, **fields}, wf["id"])

    async def prompt(self, conn, wf: dict, now: datetime, count: int = 0, late: bool = False,
                     finished: datetime | None = None) -> None:
        spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
        text = spec["say"] if count == 0 else f"Reminder: {spec['say']}"
        if finished is not None:
            text += f" It finished {views.at_time(finished, now, self.tz)}."
        text += await self._which(conn, wf, now)
        if late:
            text = scheduler.LATE_PREFIX + text
        await self.asker.ask(conn, "workflow", None, text, now, workflow_id=wf["id"], workflow_seq=wf["data"]["seq"],
                             workflow_state=wf["state"])
        if count < RENUDGE_MAX:
            await self._later(conn, "wf_renudge", now + timedelta(minutes=RENUDGE_MINUTES), wf, count=count + 1, follow_up=True)

    async def _which(self, conn, wf: dict, now: datetime) -> str:
        """Says which load this is, if there are more."""
        others = [w for w in await self.open_all(conn) if w["kind"] == wf["kind"] and w["id"] != wf["id"]]
        return f" That's the load you started {views.at_time(wf['started_at'], now, self.tz)}." if others else ""

    async def early(self, conn, workflow_id: int, now: datetime) -> UUID | None:
        """You want to say something about it before it asks. Returns the question to answer, or None if it's closed.
        If you don't answer, or dismiss it, nothing changes."""
        wf = await self.get(conn, workflow_id, lock=True)
        if wf is None or wf["closed_at"] is not None:
            return None
        waiting = await self.asker.waiting_on(conn, wf["id"])
        if waiting is not None:
            return waiting
        spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
        return await self.asker.ask(conn, "workflow", None, spec.get("early", spec.get("say")) + await self._which(conn, wf, now), now,
                                    workflow_id=wf["id"], workflow_seq=wf["data"]["seq"], workflow_state=wf["state"],
                                    lasts=EARLY_LASTS)

    async def still_there(self, conn, q: dict) -> bool:
        """Whether nothing has moved since this was asked."""
        wf = await self.get(conn, q["workflow_id"])
        return wf["closed_at"] is None and wf["data"]["seq"] == q["workflow_seq"]

    async def press(self, conn, workflow_id: int, seq: int, option: str, now: datetime, *, chore: int | None = None,
                    told: datetime | None = None) -> bool:
        """An answer to a step's question. False if it's no longer waiting for that. Or you completed a `chore`
        that says it (a row of crossed_off), which you `told` us just now."""
        wf = await self.get(conn, workflow_id, lock=True)
        if wf is None or wf["closed_at"] is not None or wf["data"].get("seq") != seq:
            return False
        offered = buttons(WORKFLOWS[wf["kind"]]["states"], wf["state"])
        found = next(((label, *does) for id, label, does in offered if id == option), None)
        if found is None:
            return False
        label, action, arg = found
        if action == "go":
            if chore is None:   # that's crossed off itself
                await crossed.record_step(conn, wf["id"], f"{wf['kind']}: {label.lower()}", now)
            moved = await self.enter(conn, wf, arg, now)
            if chore is not None:
                await conn.execute("UPDATE workflows SET data = data || %s WHERE id = %s", (Jsonb({"before": {
                    "chore": chore, "state": wf["state"], "due_at": wf["data"].get("due_at"), "seq": moved["data"]["seq"],
                    "until": (told + TAKE_BACK).isoformat()}}), wf["id"]))
            return True
        if action == "snooze":
            due = now + timedelta(minutes=arg)
        else:  # tomorrow at HH:MM
            h, m = map(int, arg.split(":"))
            local = now.astimezone(self.tz)
            due = datetime.combine(local.date() + timedelta(days=1), time(h, m), tzinfo=self.tz)
        await self._ask_again(conn, wf, due, now)
        return True

    async def chore_done(self, conn, kind: str, words: set[str], chore: dict, now: datetime) -> None:
        """You completed a chore that says how far a load is, at `crossed_at`. What counts is where the load was then.
        If it could be about another load, it asks. `loads` are the ones that haven't heard of this yet."""
        at, loads = min(chore["crossed_at"], now), []
        for id in sorted(chore["loads"]):
            wf = await self.get(conn, id, lock=True)
            if wf["kind"] == kind and wf["closed_at"] is None:
                loads.append((wf, _state_at(wf, at)))
        about = [(wf, state, option) for wf, state in loads if (option := says(kind, words, state)) and says(kind, words, wf["state"])]
        for wf, state, option in about:
            if words and await self._said_already(conn, wf, state, option, at):
                await self.early(conn, wf["id"], now)
            else:
                await self.press(conn, wf["id"], wf["data"]["seq"], option, at, chore=chore["id"], told=now)
        if not about and "away" in words:   # it can't be, with the dryer still running. Unless you were quicker
            for wf, state in loads:
                if state == wf["state"] == "drying":
                    await self.early(conn, wf["id"], now)

    async def _said_already(self, conn, wf: dict, state: str, option: str, at: datetime) -> bool:
        """Whether you had said this about another load with the button, so that the chore can be about that one. A load
        that's done in the washer is the only one it can be about."""
        if state == "wash_done":
            return False
        since = at - (SWITCHED_BEFORE if state == "washing" else PUT_AWAY_BEFORE)
        labels = {f"{wf['kind']}: {label.lower()}" for spec in WORKFLOWS[wf["kind"]]["states"].values()
                  for id, label, _ in spec.get("buttons", []) if id in (("dryer", "hang") if state == "washing" else (option,))}
        cur = await conn.execute("SELECT 1 FROM crossed_off WHERE kind = 'step' AND source = 'workflow' AND external_id <> %s"
                                 " AND name = ANY(%s) AND crossed_at BETWEEN %s AND %s LIMIT 1", (str(wf["id"]), list(labels), since, at))
        return await cur.fetchone() is not None

    async def heard(self, conn, chore: int) -> None:
        """Every open load knows of the chores up to this one, so none counts twice."""
        await conn.execute("UPDATE workflows SET data = data || jsonb_build_object('heard',"
                           " GREATEST(%s, (data->>'heard')::bigint)) WHERE closed_at IS NULL", (chore,))

    async def take_back(self, conn, now: datetime) -> None:
        """You undid a chore that had moved a load. If nothing has happened to the load since, it's back where it was."""
        cur = await conn.execute(
            "SELECT * FROM workflows w WHERE (data->'before'->>'until')::timestamptz > %s AND data->'before'->'seq' = data->'seq'"
            " AND NOT EXISTS (SELECT 1 FROM crossed_off c WHERE c.id = (w.data->'before'->>'chore')::bigint) FOR UPDATE", (now,))
        for wf in await cur.fetchall():
            before, states = wf["data"].pop("before"), WORKFLOWS[wf["kind"]]["states"]
            cur = await conn.execute("SELECT 1 FROM workflows WHERE kind = %s AND id > %s LIMIT 1", (wf["kind"], wf["id"]))
            if before["state"] in IN_THE_MACHINE and await cur.fetchone() is not None:
                await conn.execute("UPDATE workflows SET data = data - 'before' WHERE id = %s", (wf["id"],))
                continue   # another load has been in there since
            data = {**wf["data"], "seq": wf["data"]["seq"] + 1, "due_at": before["due_at"],
                    "entered": [*wf["data"]["entered"], (before["state"], now.isoformat())]}
            cur = await conn.execute(
                "UPDATE workflows SET state = %s, data = %s, updated_at = %s, closed_at = NULL WHERE id = %s RETURNING *",
                (before["state"], Jsonb({k: v for k, v in data.items() if v is not None}), now, wf["id"]))
            wf, spec = await cur.fetchone(), states[before["state"]]
            if "say" in spec:
                await self.prompt(conn, wf, now, count=RENUDGE_MAX)
            else:
                await self._later(conn, "wf_step", max(datetime.fromisoformat(before["due_at"]), now), wf,
                                  follow_up=not spec.get("explicit"))

    async def _ask_again(self, conn, wf: dict, due: datetime, now: datetime, **fields) -> None:
        """The same step, later. What was planned for it before doesn't count any more."""
        cur = await conn.execute("UPDATE workflows SET data = data || %s, updated_at = %s WHERE id = %s RETURNING *",
                                 (Jsonb({"seq": wf["data"]["seq"] + 1}), now, wf["id"]))
        await self._later(conn, "wf_prompt", due, await cur.fetchone(), **fields)

    async def dismissed(self, conn, q: dict, at: datetime) -> None:
        """You closed a step's question, or the one after a day. The laundry is still where it was, so instead of
        every half hour it asks once more in 2 hours, though not in quiet hours."""
        wf = await self.get(conn, q["workflow_id"], lock=True)
        if (wf["closed_at"] is None and wf["data"]["seq"] == q["workflow_seq"]
                and "say" in WORKFLOWS[wf["kind"]]["states"][wf["state"]]):
            await self._ask_again(conn, wf, at + timedelta(minutes=DISMISSED_MINUTES), at, count=RENUDGE_MAX, follow_up=True)

    async def answer(self, conn, q: dict, option: str, at: datetime, now: datetime):
        """An answer in the app, given at `at`. Returns the next question's id, if there is one now."""
        if q["workflow_state"] != STALE:
            await self.press(conn, q["workflow_id"], q["workflow_seq"], option, at)
            return None
        wf = await self.get(conn, q["workflow_id"], lock=True)
        if option == "close":
            await self.enter(conn, wf, "closed", now)
        elif "say" in WORKFLOWS[wf["kind"]]["states"][wf["state"]]:   # ask what it was waiting for again
            await self.prompt(conn, wf, now, count=RENUDGE_MAX)
            return await self.asker.waiting_on(conn, wf["id"])
        return None

    async def as_app(self, conn, wf: dict, now: datetime) -> dict:
        """A workflow as the app gets it."""
        spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
        text = spec.get("status") or spec["say"]
        if which := await self._which(conn, wf, now):
            text = f"{text}{which}" if "say" in spec else f"{text} (started {views.at_time(wf['started_at'], now, self.tz)})"
        cur = await conn.execute(
            "SELECT due_at, payload FROM scheduled_events WHERE workflow_id = %s AND status = 'pending'"
            " AND kind IN ('wf_step', 'wf_prompt') AND (payload->>'seq')::int = %s", (wf["id"], wf["data"]["seq"]))
        later = await cur.fetchone() or {"due_at": None, "payload": {}}   # there's only ever one
        waiting = await self.asker.waiting_on(conn, wf["id"])
        return {"id": str(wf["id"]), "kind": wf["kind"], "text": text, "can_ask": True,
                "due_at": views.utc(later["due_at"]), "waits_for_you": scheduler.HELD in later["payload"],
                "question_id": waiting and str(waiting)}

    # ----- scheduler handlers -----

    async def _current(self, conn, ev) -> dict | None:
        wf = await self.get(conn, ev["payload"]["workflow_id"], lock=True)
        if wf is None or wf["closed_at"] is not None or wf["data"].get("seq") != ev["payload"]["seq"]:
            return None  # stale: something already moved it on
        return wf

    async def on_step(self, conn, ev, late, now: datetime) -> None:
        wf = await self._current(conn, ev)
        if wf:
            spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
            # A machine you came home to, or that finished during a drive: it says since when it's done.
            finished = ev["due_at"] if scheduler.waited(ev) and spec.get("explicit") else None
            await self.enter(conn, wf, spec["then"], now, late=late, finished=finished)

    async def on_prompt(self, conn, ev, late, now: datetime) -> None:
        wf = await self._current(conn, ev)
        if wf:
            await self.prompt(conn, wf, now, count=ev["payload"].get("count", 0), late=late)

    async def on_renudge(self, conn, ev, late, now: datetime) -> None:
        wf = await self._current(conn, ev)
        if wf:
            await self.prompt(conn, wf, now, count=ev["payload"]["count"], late=late)

    def handlers(self) -> dict:
        return {"wf_step": self.on_step, "wf_prompt": self.on_prompt, "wf_renudge": self.on_renudge}
