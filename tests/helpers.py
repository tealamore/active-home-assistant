async def add_task(conn, name, due="2026-12-12", gid=None, **kw):
    """Insert an Asana task row the way sync would; returns its id."""
    from assistant.asana.parse import parse_estimate

    est = parse_estimate(name)
    projects = kw.pop("projects", [])
    subtasks = kw.pop("subtasks", [])
    pick_options = kw.pop("pick_options", [])
    row = {
        "external_id": gid or str(abs(hash((name, due))) % 10**12),
        "name": name, "due_on": due, "minutes": est.minutes, "trackable": est.trackable,
        "category": kw.pop("category", None), "guessed_category": kw.pop("guessed_category", None),
        "blocked": kw.pop("blocked", False), "early_ok": kw.pop("early_ok", True),
        "gap_days": kw.pop("gap_days", None), "completed_at": kw.pop("completed_at", None),
        "due_at": kw.pop("due_at", None), "source": kw.pop("source", "asana"),
    }
    assert not kw, kw
    cur = await conn.execute(
        "INSERT INTO tasks (source, external_id, name, due_on, due_at, minutes, trackable, category, guessed_category,"
        " blocked, early_ok, gap_days, completed_at, url) VALUES"
        " (%(source)s, %(external_id)s, %(name)s, %(due_on)s, %(due_at)s, %(minutes)s, %(trackable)s,"
        " %(category)s, %(guessed_category)s, %(blocked)s, %(early_ok)s, %(gap_days)s, %(completed_at)s,"
        " 'https://app.asana.com/0/0/' || %(external_id)s) RETURNING id", row)
    tid = (await cur.fetchone())["id"]
    for p in projects:
        cur = await conn.execute(
            "INSERT INTO projects (source, external_id, name) VALUES ('asana', %s, %s)"
            " ON CONFLICT (source, external_id) DO UPDATE SET name = EXCLUDED.name RETURNING id", (p.lower(), p))
        await conn.execute("INSERT INTO task_projects VALUES (%s, %s)", (tid, (await cur.fetchone())["id"]))
    for i, sub_ in enumerate(subtasks):
        await conn.execute("INSERT INTO subtasks VALUES (%s, %s, %s, %s, %s, %s, %s)",
                           (tid, i, sub_["text"], sub_["minutes"], sub_["done"], sub_["blocked"], sub_["repeats"]))
    for i, option in enumerate(pick_options):
        await conn.execute("INSERT INTO task_pick_options VALUES (%s, %s, %s)", (tid, i, option))
    return tid


def sub(text, minutes=None, done=False, blocked=False, repeats=1):
    return {"text": text, "minutes": minutes, "done": done, "blocked": blocked, "repeats": repeats}
