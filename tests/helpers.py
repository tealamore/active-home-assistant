import json


async def add_task(conn, name, due="2026-12-12", gid=None, **kw):
    """Insert an Asana task row the way sync would; returns its id."""
    from assistant.asana.parse import parse_estimate

    est = parse_estimate(name)
    row = {
        "external_id": gid or str(abs(hash((name, due))) % 10**12),
        "name": name, "due_on": due, "minutes": est.minutes, "trackable": est.trackable,
        "projects": kw.pop("projects", []), "category": kw.pop("category", None),
        "subtasks": json.dumps(kw.pop("subtasks", [])), "pick_options": kw.pop("pick_options", []),
        "blocked": kw.pop("blocked", False), "early_ok": kw.pop("early_ok", True),
        "gap_days": kw.pop("gap_days", None), "completed_at": kw.pop("completed_at", None),
        "due_at": kw.pop("due_at", None), "source": kw.pop("source", "asana"),
    }
    assert not kw, kw
    cur = await conn.execute(
        "INSERT INTO tasks (source, external_id, name, due_on, due_at, minutes, trackable, projects, category,"
        " subtasks, pick_options, blocked, early_ok, gap_days, completed_at, url) VALUES"
        " (%(source)s, %(external_id)s, %(name)s, %(due_on)s, %(due_at)s, %(minutes)s, %(trackable)s, %(projects)s,"
        " %(category)s, %(subtasks)s, %(pick_options)s, %(blocked)s, %(early_ok)s, %(gap_days)s, %(completed_at)s,"
        " 'https://app.asana.com/0/0/' || %(external_id)s) RETURNING id", row)
    return (await cur.fetchone())["id"]


def sub(text, minutes=None, done=False, blocked=False):
    return {"text": text, "minutes": minutes, "done": done, "blocked": blocked}
