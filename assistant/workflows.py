"""Multi-step activities, defined as data.

A workflow is a dict of states. A state either waits (a timer) and then moves
on, or prompts: it sends a message with buttons, and each button moves to
another state, snoozes, or pushes the prompt to tomorrow. Adding a dishwasher
is a copy of LAUNDRY with different words. Prompts go to the app if it can show
them, and to Telegram if not.

Every transition bumps `data.seq`. Buttons and timers carry the seq they were
made for, so a stale button press or an old re-nudge does nothing.
"""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from psycopg.types.json import Jsonb

from . import crossed, scheduler, settings, views
from .notify import Button

log = logging.getLogger(__name__)

RENUDGE_MINUTES = 30
RENUDGE_MAX = 3

# Buttons: (id for the app, label, action). Actions: ("go", state) | ("snooze", minutes) | ("tomorrow", "HH:MM")
LAUNDRY = {
    "kind": "laundry",
    "start": "washing",
    "states": {
        # wait: minutes, or the name of a setting holding minutes.
        # explicit=True: a timer you started, so it fires even in quiet hours.
        "washing": {"wait": "wash_minutes", "then": "wash_done", "explicit": True,
                    "status": "Washing"},
        "wash_done": {"say": "Washer's done.", "buttons": [
            ("dryer", "Moved to dryer", ("go", "drying")),
            ("hang", "Hanging to dry", ("go", "put_away")),
            ("snooze", "Snooze 15m", ("snooze", 15)),
        ]},
        "drying": {"wait": "dry_minutes", "then": "dry_done", "explicit": True, "status": "Drying"},
        "dry_done": {"say": "Dryer's done.", "buttons": [
            ("out", "Got them out", ("go", "put_away")),
            ("snooze", "Snooze 15m", ("snooze", 15)),
        ]},
        "put_away": {"wait": 120, "then": "put_away_due", "status": "Waiting to be put away"},
        "put_away_due": {"say": "Time to put the laundry away.", "buttons": [
            ("put_away", "Put away", ("go", "closed")),
            ("snooze", "Snooze 1h", ("snooze", 60)),
            ("not_today", "Not today", ("tomorrow", "10:00")),
        ]},
    },
}

WORKFLOWS = {"laundry": LAUNDRY}
STALE = "stale"   # asked in the app when one has been open for over a day
STALE_CHOICES = {"still_going": "Still going", "close": "Close it"}


def choices(state: str) -> dict[str, str]:
    """The answers to a step's question in the app: {id: label}. States have their own names across workflows."""
    if state == STALE:
        return STALE_CHOICES
    (spec,) = [w["states"][state] for w in WORKFLOWS.values() if state in w["states"]]
    return {id: label for id, label, _ in spec["buttons"]}


class Engine:
    def __init__(self, notifier, tz, overrides: dict[str, int | None] | None = None, app=None):
        self.notifier = notifier
        self.tz = tz
        self.app = app   # asks in the app, if it can show these
        self.overrides = {k: v for k, v in (overrides or {}).items() if v}

    # ----- reading -----

    async def get(self, conn, workflow_id: int, lock: bool = False) -> dict | None:
        q = "SELECT * FROM workflows WHERE id = %s" + (" FOR UPDATE" if lock else "")
        cur = await conn.execute(q, (workflow_id,))
        return await cur.fetchone()

    async def open_one(self, conn, kind: str) -> dict | None:
        cur = await conn.execute("SELECT * FROM workflows WHERE kind = %s AND closed_at IS NULL", (kind,))
        return await cur.fetchone()

    async def open_all(self, conn) -> list[dict]:
        cur = await conn.execute("SELECT * FROM workflows WHERE closed_at IS NULL ORDER BY started_at")
        return await cur.fetchall()

    async def minutes(self, conn, wait) -> int:
        if isinstance(wait, int):
            return wait
        return int(self.overrides.get(wait) or await settings.get(conn, wait, 60))

    def describe(self, wf: dict) -> str:
        state = WORKFLOWS[wf["kind"]]["states"].get(wf["state"], {})
        name = wf["kind"].capitalize()
        if "wait" in state:
            due = wf["data"].get("due_at")
            when = f", next step at {datetime.fromisoformat(due).astimezone(self.tz):%H:%M}" if due else ""
            return f"{name}: {state['status']}{when}."
        return f"{name}: {state.get('say', wf['state'])} (waiting for you)"

    # ----- changing -----

    async def start(self, conn, kind: str, now: datetime) -> tuple[str, list[list[Button]] | None]:
        """Open a workflow, or describe the one that's already open."""
        started = await self.begin(conn, kind, now)
        wf = await self.open_one(conn, kind)
        return (f"Started. {self.describe(wf)}", None) if started else (self.describe(wf), self.buttons(wf))

    async def begin(self, conn, kind: str, now: datetime) -> bool:
        """Open a workflow. False if there's one open already: there can only be one of each kind."""
        cur = await conn.execute(
            "INSERT INTO workflows (kind, state, data, started_at, updated_at) VALUES (%s, 'new', '{\"seq\": 0}', %s, %s)"
            " ON CONFLICT (kind) WHERE closed_at IS NULL DO NOTHING RETURNING *", (kind, now, now))
        wf = await cur.fetchone()
        if wf is None:
            return False
        wf = await self.enter(conn, wf, WORKFLOWS[kind]["start"], now)
        await crossed.record_step(conn, wf["id"], f"{kind}: started", now)
        return True

    async def enter(self, conn, wf: dict, state: str, now: datetime, late: bool = False) -> dict:
        seq = wf["data"].get("seq", 0) + 1
        data = {"seq": seq}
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
            await scheduler.schedule(conn, "wf_step", due, {
                "workflow_id": wf["id"], "seq": seq, "follow_up": not spec.get("explicit")}, wf["id"])
        cur = await conn.execute(
            "UPDATE workflows SET state = %s, data = %s, updated_at = %s WHERE id = %s RETURNING *",
            (state, Jsonb(data), now, wf["id"]))
        wf = await cur.fetchone()
        if "say" in spec:
            await self.prompt(conn, wf, now, late=late)
        return wf

    def buttons(self, wf: dict) -> list[list[Button]] | None:
        spec = WORKFLOWS[wf["kind"]]["states"].get(wf["state"], {})
        if "buttons" not in spec:
            return None
        seq = wf["data"]["seq"]
        return [[(label, f"wf:{wf['id']}:{seq}:{i}")] for i, (_, label, _) in enumerate(spec["buttons"])]

    async def prompt(self, conn, wf: dict, now: datetime, count: int = 0, late: bool = False) -> None:
        spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
        text = spec["say"] if count == 0 else f"Reminder: {spec['say']}"
        if late:
            text = scheduler.LATE_PREFIX + text
        if self.app is not None and await self.app.shown_by_app(conn, "workflow"):
            await self.app.ask(conn, "workflow", None, text, now, workflow_id=wf["id"], workflow_seq=wf["data"]["seq"],
                               workflow_state=wf["state"])
        else:
            await self.notifier.send(text, self.buttons(wf))
        if count < RENUDGE_MAX:
            await scheduler.schedule(conn, "wf_renudge", now + timedelta(minutes=RENUDGE_MINUTES), {
                "workflow_id": wf["id"], "seq": wf["data"]["seq"], "count": count + 1, "follow_up": True,
            }, wf["id"])

    async def press(self, conn, workflow_id: int, seq: int, index: int, now: datetime) -> str:
        """A button press. Returns the text to replace the prompt message with."""
        wf = await self.get(conn, workflow_id, lock=True)
        if wf is None or wf["closed_at"] is not None or wf["data"].get("seq") != seq:
            return "That button is out of date."
        buttons = WORKFLOWS[wf["kind"]]["states"].get(wf["state"], {}).get("buttons", [])
        if not 0 <= index < len(buttons):
            return "That button is out of date."
        _, label, (action, arg) = buttons[index]
        if action == "go":
            await crossed.record_step(conn, wf["id"], f"{wf['kind']}: {label.lower()}", now)
            wf = await self.enter(conn, wf, arg, now)
            return f"{label}. " + ("All done!" if wf["state"] == "closed" else self.describe(wf))
        if action == "snooze":
            due = now + timedelta(minutes=arg)
        else:  # tomorrow at HH:MM
            h, m = map(int, arg.split(":"))
            local = now.astimezone(self.tz)
            due = datetime.combine(local.date() + timedelta(days=1), time(h, m), tzinfo=self.tz)
        new_seq = seq + 1
        await conn.execute("UPDATE workflows SET data = data || %s, updated_at = %s WHERE id = %s",
                           (Jsonb({"seq": new_seq}), now, wf["id"]))
        await scheduler.schedule(conn, "wf_prompt", due, {"workflow_id": wf["id"], "seq": new_seq}, wf["id"])
        return f"{label}. I'll ask again at {due.astimezone(self.tz):%a %H:%M}."

    async def answer(self, conn, q: dict, option: str, at: datetime, now: datetime):
        """An answer in the app, given at `at`. Returns the next question's id, if there is one now."""
        if q["workflow_state"] != STALE:
            await self.press(conn, q["workflow_id"], q["workflow_seq"], list(choices(q["workflow_state"])).index(option), at)
            return None
        wf = await self.get(conn, q["workflow_id"], lock=True)
        if option == "close":
            await self.enter(conn, wf, "closed", now)
        elif "say" in WORKFLOWS[wf["kind"]]["states"][wf["state"]]:   # ask what it was waiting for again
            await self.prompt(conn, wf, now, count=RENUDGE_MAX)
            return await self.app.waiting_on(conn, wf["id"])
        return None

    async def as_app(self, conn, wf: dict) -> dict:
        """A workflow as the app gets it."""
        spec = WORKFLOWS[wf["kind"]]["states"][wf["state"]]
        cur = await conn.execute(
            "SELECT min(due_at) AS at FROM scheduled_events WHERE workflow_id = %s AND status = 'pending'"
            " AND kind IN ('wf_step', 'wf_prompt') AND (payload->>'seq')::int = %s", (wf["id"], wf["data"]["seq"]))
        waiting = await self.app.waiting_on(conn, wf["id"])
        return {"id": str(wf["id"]), "kind": wf["kind"], "text": spec.get("status") or spec["say"],
                "due_at": views.utc((await cur.fetchone())["at"]), "question_id": waiting and str(waiting)}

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
            await self.enter(conn, wf, spec["then"], now, late=late)

    async def on_prompt(self, conn, ev, late, now: datetime) -> None:
        wf = await self._current(conn, ev)
        if wf:
            await self.prompt(conn, wf, now, late=late)

    async def on_renudge(self, conn, ev, late, now: datetime) -> None:
        wf = await self._current(conn, ev)
        if wf:
            await self.prompt(conn, wf, now, count=ev["payload"]["count"], late=late)

    def handlers(self) -> dict:
        return {"wf_step": self.on_step, "wf_prompt": self.on_prompt, "wf_renudge": self.on_renudge}
