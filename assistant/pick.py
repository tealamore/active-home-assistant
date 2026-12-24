"""The weighted random pick, as in the plugin's "Pick a task".

Each pickable unit's chance is 60 / its minutes, so a 5-minute task comes up
12 times as often as a 60-minute one. A task with open subtasks is never
picked itself, only its subtasks that have an estimate; a repeated one like
`study (30x2)` counts once per repeat. A trackable `(t 120)` task counts once
with its chunks' weights added, and is offered as one 30-minute chunk.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .asana.parse import base_name, chunks, open_subtasks, weight
from .tasks import daily_choice, is_pinned

AHEAD_DAYS = 7


@dataclass
class Unit:
    task: dict
    label: str
    weight: float
    minutes: int | None = None   # this unit's own estimate (a subtask's, or one chunk's)

    @property
    def subject_key(self) -> str:
        return f"{self.task['source']}:{self.task['external_id']}:{self.task['due_on']}"


def units(task: dict, day: date) -> list[Unit]:
    subs = open_subtasks(task["subtasks"])
    choice = daily_choice(task, day)
    suffix = f" → {choice}" if choice else ""
    if subs:
        return [Unit(task, f"{task['name']} › {s['text']}{suffix}", weight(s["minutes"]) * s["repeats"],
                     s["minutes"])
                for s in subs if s["minutes"] and not s["blocked"]]
    if not task["minutes"]:
        return []
    if task["trackable"]:
        first = chunks(task["minutes"])[0]
        return [Unit(task, f"{task['name']}: one {first}-minute chunk{suffix}",
                     weight(task["minutes"], trackable=True), first)]
    return [Unit(task, f"{task['name']}{suffix}", weight(task["minutes"]), task["minutes"])]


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
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND NOT blocked AND due_on BETWEEN %s AND %s",
        (day, day + timedelta(days=AHEAD_DAYS)))
    rows = [t for t in await cur.fetchall() if not is_pinned(t)]

    def ok(t):
        return f"{t['source']}:{t['external_id']}:{t['due_on']}" not in excluded

    today = [u for t in rows if t["due_on"] == day and ok(t) for u in units(t, day)]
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
        ahead += units(t, day)
    return ahead, bool(ahead)


def choose(pool: list[Unit], rng: random.Random | None = None) -> Unit | None:
    if not pool:
        return None
    rng = rng or random.Random()
    return rng.choices(pool, weights=[u.weight for u in pool], k=1)[0]


def chance(pool: list[Unit], unit: Unit) -> float:
    """The probability that `choose` picks `unit`: logged as the rules' propensity in shadow mode."""
    total = sum(u.weight for u in pool)
    return unit.weight / total if total > 0 else 0.0
