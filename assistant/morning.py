"""Adding up the day at 11 AM, and asking once if it's too much.

Each task due today counts by the time left on it: its own estimate less the minutes done, or, with
no estimate of its own, its open subtasks. Over 10 hours it suggests the fewest tasks to move to
tomorrow. The same question lists what the start of the day changed, with an Undo for each, and asks
about yesterday's tasks when there were too many to move without asking.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from uuid import UUID

from . import crossed, settings, tasks
from .asana.client import AsanaError
from .asana.parse import base_name, display_name, open_subtasks
from .new_day import left_over
from .timeutil import is_quiet


class AsanaDown(Exception):
    """Asana couldn't be reached, so your answer isn't done yet. Sending it again carries on."""


@dataclass(frozen=True)
class Message:
    text: str
    alert: str
    gids: list[str]       # the tasks it asks about


async def time_left(conn, now: datetime, tz) -> list[dict]:
    """The open tasks due today, each with `left` minutes. One filed under another (`Category: research`,
    when Research is due too) is part of that one, so it has none of its own."""
    day = now.astimezone(tz).date()
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE source = 'asana' AND completed_at IS NULL AND due_on = %s ORDER BY id", (day,))
    due = await cur.fetchall()
    worked = await crossed.minutes_worked(conn, due, tz) if due else {}
    names = [base_name(t["name"]) for t in due]
    for t in due:
        filed_under = t["category"] is not None and t["category"] != base_name(t["name"]) and names.count(t["category"]) == 1
        if filed_under:
            t["left"] = 0
        elif t["minutes"]:
            t["left"] = max(t["minutes"] - worked[t["external_id"]], 0)
        else:
            t["left"] = sum((s["minutes"] or 0) * s["repeats"] for s in open_subtasks(t["subtasks"]))
    return due


def to_move(due: list[dict], over: int) -> list[dict]:
    """The fewest tasks that take at least `over` minutes off the day: blocked ones first, then the
    longest. Never one that's late already or marked `Bump: no`. Empty if they can't."""
    can = [t for t in due if t["left"] and t["bump_ok"] and (t["first_due_on"] or t["due_on"]) >= t["due_on"]]
    can.sort(key=lambda t: (not t["blocked"], -t["left"]))
    chosen: list[dict] = []
    for t in can:
        if over <= 0:
            break
        # The last one only has to be long enough.
        enough = [o for o in can if o not in chosen and o["blocked"] == t["blocked"] and o["left"] >= over]
        pick = min(enough, key=lambda o: o["left"]) if enough else t
        chosen.append(pick)
        over -= pick["left"]
    return chosen if over <= 0 else []


def _hours(minutes: int) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} h {m} min" if m else f"{h} h"


def _list(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


async def changes(conn, day) -> list[dict]:
    """What the start of that day changed and you haven't undone, as the app gets it."""
    cur = await conn.execute("SELECT * FROM day_changes WHERE day = %s AND state = 'done' ORDER BY kind DESC, from_on, name", (day,))
    return [{"id": str(c["id"]), "kind": c["kind"], "task_gid": c["task_gid"], "name": display_name(c["name"]),
             "from": c["from_on"].isoformat(), "to": c["to_on"] and c["to_on"].isoformat()} for c in await cur.fetchall()]


def offered(options: list[str], shown: list[dict], changed: list[dict], day) -> list[str]:
    """Late tasks can go to today, and today's to tomorrow. You can always pick others to move."""
    late = any(t["due_on"] and t["due_on"] < day.isoformat() for t in shown)
    return [o for o in options if o in ("keep", "dismiss") or (o == "undo" and changed) or o == ("bump" if late else "move")]


async def compose(conn, now: datetime, tz) -> Message | None:
    """What to say about today, or None if there's nothing to say."""
    day = now.astimezone(tz).date()
    cur = await conn.execute("SELECT 1 FROM new_days WHERE day = %s AND too_many", (day,))
    if await cur.fetchone() is not None:
        late = await left_over(conn, day)
        if late:
            return Message(f"{len(late)} tasks are left over. Move them all to today?", "normal",
                           [t["external_id"] for t in late])
    due = await time_left(conn, now, tz)
    total, limit = sum(t["left"] for t in due), await settings.number(conn, "day_limit_minutes")
    if total > limit:
        move = to_move(due, total - limit)
        ask = f" Move {_list([display_name(t['name']) for t in move])} to tomorrow?" if move else " What can wait?"
        return Message(f"Today adds up to {_hours(total)}.{ask}", "normal", [t["external_id"] for t in move])
    done = await changes(conn, day)
    if not done:
        return None
    finished, moved = ([c["name"] for c in done if c["kind"] == kind] for kind in ("finished", "bumped"))
    parts = ([f"finished {_list(finished)}"] if finished else []) + (
        [f"moved {len(moved)} task{'s' if len(moved) > 1 else ''} to today"] if moved else [])
    return Message(f"Overnight I {_list(parts)}.", "silent", [])


class Morning:
    def __init__(self, pool, tz, asker, new_day, asana, copy_asana, lock):
        self.pool, self.tz, self.asker = pool, tz, asker
        self.new_day, self.asana, self.copy_asana, self.lock = new_day, asana, copy_asana, lock

    async def run(self, now: datetime) -> None:
        """Once a day from 11 AM, or when the PC is back. Not after 3 PM, unless yesterday's tasks wait for
        your answer: tomorrow it's too late for those."""
        day = now.astimezone(self.tz).date()
        if self.asana is None:
            return
        async with self.pool.connection() as conn:
            if not await self._time_to(conn, now, day):
                return
        await self.copy_asana(now)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO new_days (day, added_up_at) VALUES (%s, %s) ON CONFLICT (day)"
                " DO UPDATE SET added_up_at = EXCLUDED.added_up_at WHERE new_days.added_up_at IS NULL RETURNING day", (day, now))
            if await cur.fetchone() is None:
                return
            message = await compose(conn, now, self.tz)
            if message is not None:
                await self.ask(conn, message, now)

    async def _time_to(self, conn, now: datetime, day) -> bool:
        first, last = [datetime.combine(day, time(await settings.number(conn, key)), tzinfo=self.tz)
                       for key in ("add_up_hour", "add_up_until_hour")]
        if now < first or not await self.asker.phone.shows(conn, "morning"):
            return False
        cur = await conn.execute("SELECT added_up_at, bumped_at, too_many FROM new_days WHERE day = %s", (day,))
        today = await cur.fetchone()
        if today is not None and today["added_up_at"] is not None:
            return False
        if await settings.number(conn, "new_day") and (today is None or today["bumped_at"] is None):
            return False   # Asana is down, and the day isn't settled yet
        if now >= last and not (today is not None and today["too_many"] and await left_over(conn, day)):
            return False
        return (not is_quiet(now, *await settings.quiet_hours(conn), self.tz) and not await settings.resting(conn, now)
                and await settings.waits_until(conn, now) is None)

    async def ask(self, conn, message: Message, now: datetime, told: str | None = None) -> UUID:
        tomorrow = datetime.combine(now.astimezone(self.tz).date() + timedelta(days=1), time(), tzinfo=self.tz)
        text = f"{told} {message.text}" if told else message.text
        return await self.asker.ask(conn, "morning", None, text, now, alert=message.alert,
                                        lasts=tomorrow - now, task_gids=tuple(message.gids))

    # ---------- answers ----------

    async def act(self, option: str, gids: tuple[str, ...], change_ids: tuple[UUID, ...], now: datetime) -> str | None:
        """Do what you answered. Doing it twice changes nothing, so it's safe to send again. Returns
        something to tell you, if there is anything."""
        steps = {"bump": [(self.new_day.bump_these, gids, now)], "undo": [(self.new_day.undo, id, now) for id in change_ids],
                 "move": [(self._to_tomorrow, gid, now) for gid in gids]}
        told: list[str | None] = []
        for step, *about in steps.get(option, []):
            try:
                told.append(await step(*about))
            except AsanaError as e:
                if e.transient:
                    raise AsanaDown from None
                told.append("Asana refused one of those, so it stayed as it was.")
        return " ".join(dict.fromkeys(t for t in told if t)) or None

    async def _to_tomorrow(self, gid: str, now: datetime) -> None:
        today = now.astimezone(self.tz).date()
        async with self.lock, self.pool.connection() as conn:
            task = await tasks.by_gid(conn, gid)
            if task is not None and task["completed_at"] is None and task["due_on"] == today:
                await tasks.reschedule(conn, self.asana, task, today + timedelta(days=1), today, self.tz)

    async def after(self, conn, now: datetime, told: str | None) -> UUID:
        """The question as it stands after an answer, under a new id."""
        message = await compose(conn, now, self.tz)
        if message is None or message.alert == "silent":
            due = await time_left(conn, now, self.tz)
            message = Message(f"Today adds up to {_hours(sum(t['left'] for t in due))}.", "silent", [])
        return await self.ask(conn, message, now, told)
