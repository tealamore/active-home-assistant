"""Reading tasks from the local table and laying them out like the plugin."""
from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone

from .asana.parse import open_subtasks, weight

PINNED_PROJECT = "Static Day"
NO_ESTIMATE = "No time estimate found"
UNCATEGORIZED = "Uncategorized"


async def open_due_by(conn, day: date) -> list[dict]:
    """Open tasks due on or before `day` (so overdue ones too)."""
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND due_on <= %s ORDER BY due_on, name", (day,))
    return await cur.fetchall()


async def get(conn, task_id: int) -> dict | None:
    cur = await conn.execute("SELECT * FROM task_list WHERE id = %s", (task_id,))
    return await cur.fetchone()


async def by_gid(conn, gid: str) -> dict | None:
    cur = await conn.execute("SELECT * FROM task_list WHERE source = 'asana' AND external_id = %s", (gid,))
    return await cur.fetchone()


async def moved(conn, gid: str, to: date, due_at: datetime | None, today: date) -> None:
    """A task has a new due date in Asana: keep our copy the same. Moving one that was due already
    makes it late, and the minutes done since its first date still count."""
    await conn.execute(
        "UPDATE tasks SET first_due_on = CASE WHEN due_on <= %(today)s AND %(to)s > due_on THEN COALESCE(first_due_on, due_on)"
        "   WHEN %(to)s > first_due_on THEN first_due_on END, due_on = %(to)s, due_at = %(due_at)s"
        " WHERE source = 'asana' AND external_id = %(gid)s", {"today": today, "to": to, "due_at": due_at, "gid": gid})


async def reschedule(conn, asana, task: dict, to: date, today: date, tz) -> None:
    """Move a task to another day, in Asana and in our copy. One due at a set time keeps that time,
    which giving Asana only a date would drop."""
    gid, due_at = task["external_id"], None
    if task["due_at"] is None:
        await asana.set_due_on(gid, to.isoformat())
    else:
        due_at = datetime.combine(to, task["due_at"].astimezone(tz).time(), tzinfo=tz)
        await asana.set_due_at(gid, due_at.astimezone(timezone.utc).isoformat())
    await moved(conn, gid, to, due_at, today)


def category(task: dict) -> str | None:
    """The task's own Category:, or else the guess saved when it was first synced."""
    return task["category"] or task["guessed_category"]


def is_pinned(task: dict, pinned: str = PINNED_PROJECT) -> bool:
    return bool(pinned) and any(p.casefold() == pinned.casefold() for p in task["projects"])


def task_weight(task: dict) -> tuple[float, int]:
    """(total weight, how many lines it counts as). Open subtasks replace the task's own estimate."""
    subs = [s for s in open_subtasks(task["subtasks"]) if s["minutes"] and not s["blocked"]]
    if subs:
        return sum(weight(s["minutes"]) for s in subs), len(subs)
    return weight(task["minutes"], task["trackable"]), 1


def daily_choice(task: dict, day: date) -> str | None:
    """Today's pick from a `Pick one:` list. Stable for the day, changes the next day."""
    options = task["pick_options"]
    if not options:
        return None
    h = hashlib.sha256(f"{task['id']}:{day.isoformat()}".encode()).digest()
    return options[int.from_bytes(h[:4], "big") % len(options)]


def group(tasks: list[dict], pinned: str = PINNED_PROJECT) -> list[tuple[str, list[dict]]]:
    """Sections in the plugin's order: pinned project, blocked, categories by average
    weight (lowest first), Uncategorized, then tasks with no time estimate."""
    pinned_list, blocked, no_est = [], [], []
    cats: dict[str, list[dict]] = {}
    for t in tasks:
        if is_pinned(t, pinned):
            pinned_list.append(t)
        elif t["blocked"]:
            blocked.append(t)
        elif not t["minutes"] and not open_subtasks(t["subtasks"]):
            no_est.append(t)
        else:
            cats.setdefault(category(t) or UNCATEGORIZED, []).append(t)

    def avg(items):
        total = count = 0
        for t in items:
            w, n = task_weight(t)
            total, count = total + w, count + n
        return total / count if count else 0

    named = sorted((c for c in cats if c != UNCATEGORIZED), key=lambda c: avg(cats[c]))
    sections = []
    if pinned_list:
        sections.append((pinned.casefold(), pinned_list))
    if blocked:
        sections.append(("blocked", blocked))
    sections += [(c, sorted(cats[c], key=lambda t: -task_weight(t)[0])) for c in named]
    if UNCATEGORIZED in cats:
        sections.append((UNCATEGORIZED, sorted(cats[UNCATEGORIZED], key=lambda t: -task_weight(t)[0])))
    if no_est:
        sections.append((NO_ESTIMATE, no_est))
    return sections


def task_lines(task: dict, day: date) -> list[str]:
    guessed = " (category guessed)" if not task["category"] and task["guessed_category"] else ""
    lines = [f"  • {task['name']}{guessed}"]
    for s in open_subtasks(task["subtasks"]):
        lines.append(f"      ◦ {s['text']}" + (" (blocked)" if s["blocked"] else ""))
    choice = daily_choice(task, day)
    if choice:
        lines.append(f"      → {choice}")
    return lines


def format_today(tasks: list[dict], day: date) -> str:
    overdue = [t for t in tasks if t["due_on"] < day]
    today = [t for t in tasks if t["due_on"] == day]
    out: list[str] = []
    if overdue:
        out.append("Overdue")
        for t in overdue:
            out += task_lines(t, day)
    for title, items in group(today):
        out.append(title)
        for t in items:
            out += task_lines(t, day)
    return "\n".join(out) if out else "Nothing due today."
