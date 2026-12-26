import psycopg
import pytest

from assistant import db, settings


async def test_migrate_is_idempotent(conn):
    assert await db.migrate(conn) == []
    cur = await conn.execute("SELECT count(*) AS n FROM schema_migrations")
    assert (await cur.fetchone())["n"] == len(db.migration_files())


async def test_default_settings(conn):
    cur = await conn.execute("SELECT key, value FROM settings ORDER BY key")
    s = {r["key"]: r["value"] for r in await cur.fetchall()}
    assert "daily_cap" not in s and "nudges" not in s
    assert s["quiet_hours"] == {"start": "22:30", "end": "08:30"}
    assert s["wash_minutes"] == 45 and s["dry_minutes"] == 60


async def test_one_open_workflow_per_kind(conn):
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")
    with pytest.raises(psycopg.errors.UniqueViolation):
        await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")
    await conn.rollback()
    await conn.execute("INSERT INTO workflows (kind, state, closed_at) VALUES ('laundry', 'closed', now())")
    await conn.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'washing')")


async def test_more_laundry_words_when_you_marked_one_already(conn):
    """"It's running" on "Washing" had put it on the list, as something on a machine of its own."""
    words = ["do the wash", "do wash", "washing", "do the washing", "wash whites", "wash darks", "wash colors", "wash linens"]
    await conn.execute("DELETE FROM self_running WHERE name = ANY(%s)", (words,))
    await conn.execute("DELETE FROM schema_migrations WHERE name = '023_more_laundry_words.sql'")
    await conn.execute("INSERT INTO self_running SELECT name, true, name FROM unnest(%s::text[]) name", (["clean oven", *words],))
    await conn.commit()
    assert await db.migrate(conn) == ["023_more_laundry_words.sql"]
    cur = await conn.execute("SELECT name, whole, machine FROM self_running WHERE name = ANY(%s)", (["clean oven", *words],))
    found = {r["name"]: (r["whole"], r["machine"]) for r in await cur.fetchall()}
    assert found.pop("clean oven") == (True, "clean oven")
    assert found == {**{name: (True, "laundry") for name in words[:4]}, **{name: (False, "laundry") for name in words[4:]}}


@pytest.mark.parametrize("limit, nudges", [(None, None), (0, 0), (6, None), (1000, None)])
async def test_nudges_you_turned_off_stay_off_without_the_daily_limit(conn, limit, nudges):
    """0 a day was how to turn them off."""
    if limit is not None:
        await settings.put(conn, "nudges_a_day", limit)
    await settings.put(conn, "daily_cap", 6)
    await conn.execute("DELETE FROM schema_migrations WHERE name = '030_no_daily_limit.sql'")
    await conn.commit()
    assert await db.migrate(conn) == ["030_no_daily_limit.sql"]
    assert await settings.get(conn, "nudges") == nudges
    assert await settings.get(conn, "nudges_a_day") is None and await settings.get(conn, "daily_cap") is None


async def test_task_unique_per_source(conn):
    q = "INSERT INTO tasks (source, external_id, name) VALUES (%s, %s, 'x')"
    await conn.execute(q, ("asana", "1"))
    await conn.execute(q, ("local", "1"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        await conn.execute(q, ("asana", "1"))


async def test_event_status_is_checked(conn):
    with pytest.raises(psycopg.errors.CheckViolation):
        await conn.execute("INSERT INTO scheduled_events (kind, due_at, status) VALUES ('t', now(), 'bogus')")


async def test_task_projects_are_normalized(conn):
    cur = await conn.execute(
        "INSERT INTO tasks (source, external_id, name) VALUES ('asana', '1', 'Meds') RETURNING id")
    tid = (await cur.fetchone())["id"]
    cur = await conn.execute(
        "INSERT INTO projects (source, external_id, name) VALUES ('asana', '9', 'Static Day'),"
        " ('asana', '8', 'Chores') RETURNING id")
    pids = [r["id"] for r in await cur.fetchall()]
    for pid in pids:
        await conn.execute("INSERT INTO task_projects VALUES (%s, %s)", (tid, pid))
    cur = await conn.execute("SELECT projects FROM task_list WHERE id = %s", (tid,))
    assert (await cur.fetchone())["projects"] == ["Chores", "Static Day"]
    await conn.execute("DELETE FROM tasks WHERE id = %s", (tid,))
    cur = await conn.execute("SELECT count(*) AS n FROM task_projects")
    assert (await cur.fetchone())["n"] == 0  # links go with the task


async def test_subtasks_and_pick_options_have_their_own_tables(conn):
    cur = await conn.execute(
        "INSERT INTO tasks (source, external_id, name) VALUES ('asana', '1', 'Laundry') RETURNING id")
    tid = (await cur.fetchone())["id"]
    await conn.execute("INSERT INTO subtasks VALUES (%s, 1, 'fold (10)', 10, false, true),"
                       " (%s, 0, 'switch (5)', 5, true, false)", (tid, tid))
    await conn.execute("INSERT INTO task_pick_options VALUES (%s, 1, 'office'), (%s, 0, 'kitchen')", (tid, tid))
    cur = await conn.execute("SELECT subtasks, pick_options FROM task_list WHERE id = %s", (tid,))
    row = await cur.fetchone()
    assert row["subtasks"] == [
        {"text": "switch (5)", "minutes": 5, "done": True, "blocked": False, "repeats": 1},
        {"text": "fold (10)", "minutes": 10, "done": False, "blocked": True, "repeats": 1},
    ]
    assert row["pick_options"] == ["kitchen", "office"]
    await conn.execute("DELETE FROM tasks WHERE id = %s", (tid,))
    for table in ("subtasks", "task_pick_options"):
        cur = await conn.execute(f"SELECT count(*) AS n FROM {table}")
        assert (await cur.fetchone())["n"] == 0


async def test_002_carries_over_old_list_columns():
    """Run 001 alone, store lists the old way, then 002 moves them into tables."""
    import os
    import psycopg
    from psycopg.rows import dict_row
    from assistant import db as dbmod

    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    c = await psycopg.AsyncConnection.connect(url, row_factory=dict_row)
    try:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await c.execute(dbmod.migration_files()[0].read_text())
        await c.execute(
            "INSERT INTO tasks (source, external_id, name, subtasks, pick_options) VALUES ('asana', '1', 'x',"
            " '[{\"text\": \"a (5)\", \"minutes\": 5, \"done\": false, \"blocked\": true}]', '{kitchen,office}')")
        await c.execute(dbmod.migration_files()[1].read_text())
        cur = await c.execute("SELECT subtasks, pick_options FROM task_list")
        row = await cur.fetchone()
        assert row["subtasks"] == [{"text": "a (5)", "minutes": 5, "done": False, "blocked": True}]
        assert row["pick_options"] == ["kitchen", "office"]
    finally:
        await c.rollback()
        await c.close()
