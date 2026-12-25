"""The weighted random pick, as in the plugin's "Pick a task".

Each pickable unit's chance is 60 / its minutes, so a 5-minute task comes up
12 times as often as a 60-minute one. A task with open subtasks is never
picked itself, only its subtasks that have an estimate; a repeated one like
`study (30x2)` counts once per repeat. A trackable `(t 120)` task counts once
with its chunks' weights added, and is offered as one 30-minute chunk.

Chores that run by themselves, like laundry, come before all that: starting one
takes a few minutes, and it keeps going while you do something else. One isn't
offered while its machine is running, and a later step, like switching the
laundry, only once the load has got that far.

Tasks from before today count as today's while nothing moves them to today (see new_day.py).
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from . import settings
from .asana.parse import base_name, chunks, display_name, open_subtasks, subtask_display_name, subtask_name, weight
from .tasks import daily_choice, is_pinned

AHEAD_DAYS = 7


@dataclass
class Unit:
    task: dict
    label: str
    weight: float
    minutes: int | None = None   # this unit's own estimate (a subtask's, or one chunk's)
    name: str = ""               # what to call it: "study", or the task's name, without the estimate
    subtask: str | None = None   # the subtask as written, if it is one
    block_minutes: int | None = None   # set for one chunk of a trackable task
    self_running: bool = False
    later_step: bool = False     # it comes after starting a machine: "Switch laundry"
    day: date | None = None      # when it's suggested

    @property
    def subject_key(self) -> str:
        return subject(self.task, self.day)


def name_of(task: dict, subtask: str | None) -> str:
    return subtask_display_name(subtask) if subtask else display_name(task["name"])


def units(task: dict, day: date) -> list[Unit]:
    subs = open_subtasks(task["subtasks"])
    choice = daily_choice(task, day)
    suffix = f" → {choice}" if choice else ""
    if subs:
        return [Unit(task, f"{task['name']} › {s['text']}{suffix}", weight(s["minutes"]) * s["repeats"],
                     s["minutes"], name_of(task, s["text"]), subtask=s["text"], day=day)
                for s in subs if s["minutes"] and not s["blocked"]]
    if not task["minutes"]:
        return []
    name = display_name(task["name"])
    if task["trackable"]:
        first = chunks(task["minutes"])[0]
        return [Unit(task, f"{task['name']}: one {first}-minute chunk{suffix}",
                     weight(task["minutes"], trackable=True), first, name, block_minutes=first, day=day)]
    return [Unit(task, f"{task['name']}{suffix}", weight(task["minutes"]), task["minutes"], name, day=day)]


def _nests_others(task: dict, others: list[dict]) -> bool:
    """Research, when other tasks have `Category: research`: they're listed under it, so they're
    what you do, and it's never picked itself. With several Researches it's only a heading."""
    name = base_name(task["name"])
    filed = any(t["category"] == name and base_name(t["name"]) != name and units(t, t["due_on"]) for t in others)
    return filed and sum(base_name(t["name"]) == name for t in others) == 1


class Machines:
    """Chores that run by themselves, what comes after starting one, and what's running now."""

    def __init__(self, chores: list[dict], steps: list[dict], states: dict[str, str]):
        self.chores, self.steps = chores, steps
        self.states = states   # of the ones that are running: a workflow's state, or 'running'

    @classmethod
    async def load(cls, conn, now: datetime) -> Machines:
        # In this order, "Wash dishes" is about the dishwasher and not the washer.
        cur = await conn.execute("SELECT * FROM self_running ORDER BY machine, name")
        chores = await cur.fetchall()
        cur = await conn.execute("SELECT * FROM machine_steps")
        steps = await cur.fetchall()
        cur = await conn.execute(
            "SELECT machine, 'running' AS state FROM running_machines WHERE until > %s"
            " UNION ALL SELECT kind, state FROM workflows WHERE closed_at IS NULL", (now,))
        return cls(chores, steps, {r["machine"]: r["state"] for r in await cur.fetchall()})

    def of(self, unit: Unit) -> str | None:
        """The machine this runs on: `Do the dishes (30)` -> `dishwasher`. A subtask's own name comes first."""
        for name in (subtask_name(unit.subtask or ""), base_name(unit.task["name"])):
            words = set(re.findall(r"\w+", name))
            for r in self.chores:
                if r["name"] == name if r["whole"] else words.issuperset(r["name"].split()):
                    return r["machine"]
        return None

    def place(self, unit: Unit) -> bool:
        """Whether this can be done now. Marks it if it runs by itself once started."""
        machine = self.of(unit)
        if machine is None:
            return True
        state = self.states.get(machine, "idle")
        # "Switch laundry", or just "switch" under Laundry.
        words = set(re.findall(r"\w+", subtask_name(unit.subtask) if unit.subtask else base_name(unit.task["name"])))
        steps = [r for r in self.steps if r["machine"] == machine and r["word"] in words]
        unit.later_step = bool(steps)
        unit.self_running = any(r["starts"] for r in steps) if steps else True
        return state in {r["state"] for r in steps} if steps else state == "idle"

    async def start(self, conn, unit: Unit, now: datetime, until: datetime, followed) -> str:
        """You said it's running: remember that this chore runs by itself. Returns the machine, which is
        left alone until then, or as long as its workflow takes if it's one of `followed`."""
        machine = self.of(unit)
        if machine is None:
            machine = subtask_name(unit.subtask) if unit.subtask else base_name(unit.task["name"])
            await conn.execute("INSERT INTO self_running VALUES (%s, true, %s)", (machine, machine))
        if machine not in followed:
            await conn.execute("INSERT INTO running_machines VALUES (%s, %s, %s) ON CONFLICT (machine)"
                               " DO UPDATE SET started_at = EXCLUDED.started_at, until = EXCLUDED.until",
                               (machine, now, until))
        return machine


async def _excluded_subjects(conn, now: datetime, day_start: datetime) -> set[str]:
    """Done, dismissed, or rerolled today, or still snoozed."""
    cur = await conn.execute(
        "SELECT subject_key FROM suggestions WHERE"
        " (response IN ('done', 'dismissed', 'rerolled') AND responded_at >= %s)"
        " OR (response = 'dismissed')"
        " OR (response = 'snoozed' AND snooze_until > %s)", (day_start, now))
    return {r["subject_key"] for r in await cur.fetchall()}


async def _recently_completed(conn, now: datetime) -> dict[str, datetime]:
    cur = await conn.execute(
        "SELECT name, completed_at FROM tasks WHERE completed_at > %s", (now - timedelta(days=60),))
    latest: dict[str, datetime] = {}
    for r in await cur.fetchall():
        key = base_name(r["name"])
        latest[key] = max(latest.get(key, r["completed_at"]), r["completed_at"])
    return latest


async def due_today(conn, now: datetime, tz, excluded: set[str] = frozenset(), running: bool = False) -> list[Unit]:
    """Everything due today that can be picked, except these subjects and (unless `running`) the
    chores that are running. Late tasks too, unless the start of the day is on: it moves them to
    today itself, all but the ones that you want left on their date."""
    day = now.astimezone(tz).date()
    since = day if await settings.number(conn, "new_day") else date.min
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND NOT blocked AND due_on BETWEEN %s AND %s"
        " ORDER BY due_on, id", (since, day))
    due = [t for t in await cur.fetchall() if not is_pinned(t)]
    machines = await Machines.load(conn, now)
    return [u for t in due if subject(t, day) not in excluded
            and (open_subtasks(t["subtasks"]) or not _nests_others(t, due))
            for u in units(t, day) if machines.place(u) or running]


def subject(task: dict, day: date) -> str:
    """What you say about it holds for its due date. For a late task it's for that day only: after
    "not today" it can come back tomorrow."""
    return f"{task['source']}:{task['external_id']}:{max(task['due_on'] or day, day)}"


async def candidates(conn, now: datetime, tz) -> tuple[list[Unit], bool]:
    """Today's pickable units, or (if none) units from the next 7 days. Returns (units, getting_ahead)."""
    local = now.astimezone(tz)
    day = local.date()
    day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
    excluded = await _excluded_subjects(conn, now, day_start)
    today = await due_today(conn, now, tz, excluded)
    if today:
        return today, False
    machines = await Machines.load(conn, now)
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND NOT blocked AND early_ok"
        " AND due_on > %s AND due_on <= %s ORDER BY id", (day, day + timedelta(days=AHEAD_DAYS)))
    done = await _recently_completed(conn, now)
    ahead = []
    for t in await cur.fetchall():
        if is_pinned(t) or subject(t, day) in excluded:
            continue
        last = done.get(base_name(t["name"]))
        if t["gap_days"] and last and now - last < timedelta(days=t["gap_days"]):
            continue
        ahead += [u for u in units(t, day) if machines.place(u)]
    return ahead, bool(ahead)


def choose(pool: list[Unit], rng: random.Random | None = None) -> Unit | None:
    if not pool:
        return None
    rng = rng or random.Random()
    return rng.choices(pool, weights=[c for _, c in chances(pool)], k=1)[0]


def first_choice(pool: list[Unit]) -> list[Unit]:
    """What comes first: the chores that run by themselves, or everything if there are none."""
    return [u for u in pool if u.self_running] or pool


def chances(pool: list[Unit], explore: float = 0.0) -> list[tuple[Unit, float]]:
    """How likely each unit is to be picked. `explore` is the chance of picking from the rest
    instead of from what comes first."""
    first = {id(u) for u in first_choice(pool)}
    if len(first) == len(pool):
        explore = 0.0
    totals = {True: 0.0, False: 0.0}
    for u in pool:
        totals[id(u) in first] += u.weight
    share = {True: 1 - explore, False: explore}
    return [(u, share[id(u) in first] * u.weight / totals[id(u) in first]) for u in pool]


def chance(pool: list[Unit], unit: Unit) -> float:
    """The probability that `choose` picks `unit`: logged as the rules' propensity in shadow mode."""
    return next((c for u, c in chances(pool) if u is unit), 0.0)
