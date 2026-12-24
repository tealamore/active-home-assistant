"""The weighted random pick, as in the plugin's "Pick a task".

Each pickable unit's chance is 60 / its minutes, so a 5-minute task comes up
12 times as often as a 60-minute one. A task with open subtasks is never
picked itself, only its subtasks that have an estimate; a repeated one like
`study (30x2)` counts once per repeat. A trackable `(t 120)` task counts once
with its chunks' weights added, and is offered as one 30-minute chunk.

Chores that run by themselves, like laundry, come before all that: starting one
takes a few minutes, and it keeps going while you do something else.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta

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

    @property
    def subject_key(self) -> str:
        return f"{self.task['source']}:{self.task['external_id']}:{self.task['due_on']}"


def units(task: dict, day: date) -> list[Unit]:
    subs = open_subtasks(task["subtasks"])
    choice = daily_choice(task, day)
    suffix = f" → {choice}" if choice else ""
    if subs:
        return [Unit(task, f"{task['name']} › {s['text']}{suffix}", weight(s["minutes"]) * s["repeats"],
                     s["minutes"], subtask_display_name(s["text"]), subtask=s["text"])
                for s in subs if s["minutes"] and not s["blocked"]]
    if not task["minutes"]:
        return []
    name = display_name(task["name"])
    if task["trackable"]:
        first = chunks(task["minutes"])[0]
        return [Unit(task, f"{task['name']}: one {first}-minute chunk{suffix}",
                     weight(task["minutes"], trackable=True), first, name, block_minutes=first)]
    return [Unit(task, f"{task['name']}{suffix}", weight(task["minutes"]), task["minutes"], name)]


def _nests_others(task: dict, others: list[dict]) -> bool:
    """Research, when other tasks have `Category: research`: they're listed under it, so they're
    what you do, and it's never picked itself. With several Researches it's only a heading."""
    name = base_name(task["name"])
    filed = any(t["category"] == name and base_name(t["name"]) != name and units(t, t["due_on"]) for t in others)
    return filed and sum(base_name(t["name"]) == name for t in others) == 1


class SelfRunning:
    """Which chores run by themselves, and which of those are running now."""

    def __init__(self, rows: list[dict], open_workflows: set[str], running: set[str]):
        self.rows, self.open_workflows, self.running = rows, open_workflows, running

    @classmethod
    async def load(cls, conn, now: datetime) -> SelfRunning:
        cur = await conn.execute("SELECT * FROM self_running")
        rows = await cur.fetchall()
        cur = await conn.execute("SELECT kind FROM workflows WHERE closed_at IS NULL")
        workflows = {r["kind"] for r in await cur.fetchall()}
        cur = await conn.execute("SELECT name FROM running_chores WHERE until > %s", (now,))
        return cls(rows, workflows, {r["name"] for r in await cur.fetchall()})

    def _matches(self, unit: Unit) -> list[dict]:
        names = {base_name(unit.task["name"]), subtask_name(unit.subtask or "")}
        words = {w for name in names for w in re.findall(r"\w+", name)}
        return [r for r in self.rows if r["name"] in (names if r["whole"] else words)]

    def has(self, unit: Unit) -> bool:
        return bool(self._matches(unit))

    def is_running(self, unit: Unit) -> bool:
        return (base_name(unit.task["name"]) in self.running or subtask_name(unit.subtask or "") in self.running
                or any(r["workflow"] in self.open_workflows for r in self._matches(unit)))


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


async def candidates(conn, now: datetime, tz) -> tuple[list[Unit], bool]:
    """Today's pickable units, or (if none) units from the next 7 days. Returns (units, getting_ahead)."""
    local = now.astimezone(tz)
    day = local.date()
    day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
    excluded = await _excluded_subjects(conn, now, day_start)
    self_running = await SelfRunning.load(conn, now)
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND NOT blocked AND due_on BETWEEN %s AND %s",
        (day, day + timedelta(days=AHEAD_DAYS)))
    rows = [t for t in await cur.fetchall() if not is_pinned(t)]

    def ok(t):
        return f"{t['source']}:{t['external_id']}:{t['due_on']}" not in excluded

    def pickable(t) -> list[Unit]:
        found = [u for u in units(t, day) if not self_running.is_running(u)]
        for u in found:
            u.self_running = self_running.has(u)
        return found

    due = [t for t in rows if t["due_on"] == day]
    today = [u for t in due if ok(t) and (open_subtasks(t["subtasks"]) or not _nests_others(t, due)) for u in pickable(t)]
    if today:
        return today, False
    done = await _recently_completed(conn, now)
    ahead = []
    for t in rows:
        if t["due_on"] == day or not t["early_ok"] or not ok(t):
            continue
        last = done.get(base_name(t["name"]))
        if t["gap_days"] and last and now - last < timedelta(days=t["gap_days"]):
            continue
        ahead += pickable(t)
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
