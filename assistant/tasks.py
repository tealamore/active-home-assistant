"""Reading tasks from the local table and laying them out like the plugin."""
from __future__ import annotations

import hashlib
from datetime import date

from .asana.parse import base_name, open_subtasks, weight

PINNED_PROJECT = "Static Day"
NO_ESTIMATE = "No time estimate found"
UNCATEGORIZED = "Uncategorized"


async def open_due_by(conn, day: date) -> list[dict]:
    """Open tasks due on or before `day` (so overdue ones too)."""
    cur = await conn.execute(
        "SELECT * FROM task_list WHERE completed_at IS NULL AND due_on <= %s ORDER BY due_on, name", (day,))
    return await guess_categories(conn, await cur.fetchall())


async def get(conn, task_id: int) -> dict | None:
    cur = await conn.execute("SELECT * FROM task_list WHERE id = %s", (task_id,))
    row = await cur.fetchone()
    return (await guess_categories(conn, [row]))[0] if row else None


async def guess_categories(conn, rows: list[dict]) -> list[dict]:
    """Give each uncategorized task the category last seen on a task with the same name
    (ignoring case and the estimate), as `guessed_category`. Local only: never written to Asana."""
    for t in rows:
        t["guessed_category"] = None
    keys = {base_name(t["name"]) for t in rows if not t["category"]}
    if not keys:
        return rows
    cur = await conn.execute("SELECT name_key, category FROM category_log WHERE name_key = ANY(%s)",
                             (list(keys),))
    known = {r["name_key"]: r["category"] for r in await cur.fetchall()}
    for t in rows:
        if not t["category"]:
            t["guessed_category"] = known.get(base_name(t["name"]))
    return rows


def category(task: dict) -> str | None:
    return task["category"] or task.get("guessed_category")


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
    guessed = " (category guessed)" if not task["category"] and task.get("guessed_category") else ""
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
