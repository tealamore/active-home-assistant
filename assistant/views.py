"""Tasks as the app gets them (the shapes in docs/web-server.md)."""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

from . import crossed, pick, tasks
from .asana.parse import display_name, open_subtasks
from .pick import Unit
from .possible import Possible, at_home

NAMED_FOR = timedelta(days=7)   # a chore you named under Other stays near the top this long


def utc(moment: datetime | None) -> str | None:
    return moment and moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def at_time(moment: datetime, now: datetime, tz) -> str:
    """For something you hear of later: "at 3:10 PM", "yesterday at 3:10 PM" or "on Friday at 3:10 PM"."""
    local = moment.astimezone(tz)
    days = (now.astimezone(tz).date() - local.date()).days
    day = "" if days == 0 else "yesterday " if days == 1 else f"on {local:%A} "
    return f"{day}at {local.hour % 12 or 12}:{local:%M %p}"


def getting_ahead(unit: Unit) -> str:
    """Said when nothing that's due today can be done, so this is for another day."""
    return f" It's due {unit.task['due_on']:%A}, so you'd be getting ahead."


def phrase(unit: Unit) -> str:
    """The suggestion itself: "Start laundry?", "Switch laundry?" or "Study for 30 minutes?"."""
    if unit.later_step:
        return f"{unit.name[:1].upper()}{unit.name[1:]}?"
    if unit.self_running:
        return f"Start {unit.name[:1].lower()}{unit.name[1:]}?"
    return f"{unit.name[:1].upper()}{unit.name[1:]} for {unit.minutes} minutes?"


def _task(unit: Unit, worked: dict[str, int]) -> dict:
    t = unit.task
    return {"gid": t["external_id"], "name": display_name(t["name"]), "minutes": t["minutes"],
            "minutes_done": worked.get(t["external_id"], 0),
            "due_on": t["due_on"] and t["due_on"].isoformat(),
            "first_due_on": (t["first_due_on"] or t["due_on"]) and (t["first_due_on"] or t["due_on"]).isoformat(),
            "url": t["url"] if (t["url"] or "").startswith("https://app.asana.com/") else None,
            "blocked": t["blocked"], "can_start": unit.can_start and not t["blocked"], "at_home": at_home(unit),
            "self_running": unit.self_running, "subtasks": [s["text"] for s in open_subtasks(t["subtasks"])],
            "pick": {"label": unit.name, "minutes": unit.minutes, "subtask": unit.subtask,
                     "block_minutes": unit.block_minutes}}


async def _worked(conn, units: list[Unit], tz) -> dict[str, int]:
    by_gid = {u.task["external_id"]: u.task for u in units}
    return await crossed.minutes_worked(conn, list(by_gid.values()), tz)


async def others(conn, now: datetime, tz, listed: list[dict]) -> list[dict]:
    """The other open tasks due today, so that you can still complete them: blocked, without an
    estimate, a heading like Research while its parts are `listed`, or pinned."""
    gids = {t["gid"] for t in listed}
    due = [Unit(t, "", 0.0) for t in await tasks.open_due(conn, now.astimezone(tz).date())
           if t["source"] == "asana" and t["external_id"] not in gids]
    worked = await _worked(conn, due, tz)
    return [{**_task(u, worked), "pick": None} for u in due]


async def choices(conn, now: datetime, tz, running: bool = False, possible: Possible | None = None) -> list[dict]:
    """What's due today and can be picked, one entry for each part you can pick: chores that run by
    themselves, then ones you put off today because of another, then ones you named as being in
    the way this week, then the shortest. `running` also gives the chores that are running already:
    there's nothing to start, but you can still complete them. `possible` leaves out what can't be done where you are."""
    units = await pick.due_today(conn, now, tz, running=running, possible=possible)
    day_start = datetime.combine(now.astimezone(tz).date(), time(), tzinfo=tz)
    cur = await conn.execute(
        "SELECT q.gid, q.subtask FROM answers a JOIN questions q ON q.id = a.question_id"
        " WHERE a.accepted AND q.kind = 'blocked_by' AND a.option IN ('shower', 'other') AND a.received_at >= %s",
        (day_start,))
    put_off = {(r["gid"], r["subtask"]) for r in await cur.fetchall()}
    cur = await conn.execute("SELECT gid, subtask FROM sessions WHERE ended_at >= %s AND gid IS NOT NULL", (day_start,))
    put_off |= {(r["gid"], r["subtask"]) for r in await cur.fetchall()}   # the PC went off before the break
    cur = await conn.execute(
        "SELECT lower(name) AS name FROM answers WHERE accepted AND option = 'other' AND received_at >= %s",
        (now - NAMED_FOR,))
    named = {r["name"] for r in await cur.fetchall()}   # by name: a repeating task gets a new id each time

    def order(u: Unit):
        return (not u.self_running, (u.task["external_id"], u.subtask) not in put_off, u.name.lower() not in named,
                u.minutes, u.name)

    worked = await _worked(conn, units, tz)
    return [_task(u, worked) for u in sorted(units, key=order)]


async def part(conn, gid: str, now: datetime, tz, subtask: str | None, block_minutes: int | None) -> Unit | None:
    """The part of a task that a question is about. None if the task has left Asana."""
    task = await tasks.by_gid(conn, gid)
    if task is None:
        return None
    unit = next((u for u in pick.units(task, now.astimezone(tz).date())
                 if (u.subtask, u.block_minutes) == (subtask, block_minutes)), None)
    if unit is None:   # finished since, or never had an estimate
        minutes = block_minutes or (None if subtask else task["minutes"])
        unit = Unit(task, "", 0.0, minutes, pick.name_of(task, subtask), subtask, block_minutes)
    (await pick.Machines.load(conn, now)).place(unit)   # marks it if it runs by itself
    return unit


async def one(conn, gid: str, now: datetime, tz, subtask: str | None, block_minutes: int | None) -> list[dict]:
    """The same, as the app gets it: a list with one task, or none."""
    unit = await part(conn, gid, now, tz, subtask, block_minutes)
    return [_task(unit, await _worked(conn, [unit], tz))] if unit else []
