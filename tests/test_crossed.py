"""The record of what gets crossed off: noticed by comparing syncs, or recorded on the spot."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
import pytest
from psycopg.rows import dict_row

from assistant import completion, crossed, db
from assistant.asana.client import AsanaClient
from assistant.asana.parse import parse_description
from assistant.asana.sync import sync
from assistant.commands import status
from assistant.workflows import Engine
from tests.fakes import FakeNotifier
from tests.helpers import add_task
from tests.stubs import StubAsana

CHI = ZoneInfo("America/Chicago")
NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)


def subs(*lines):
    return [s.as_dict() for s in parse_description("Subtasks:\n" + "\n".join(lines)).subtasks]


@pytest.mark.parametrize("before,after,expected", [
    (["- [ ] switch (5)"], ["- [x] switch (5)"], [("subtask", "switch (5)", 5)]),
    (["- [ ] study (30x2)"], ["- [ ] study (30)"], [("pomodoro", "study (30x2)", 30)]),
    (["- [ ] study (30x4)"], ["- [ ] study (30x2)"], [("pomodoro", "study (30x4)", 30)] * 2),
    (["- [ ] study (30x3)"], ["- [x] study (30x3)"], [("pomodoro", "study (30x3)", 30)] * 3),
    (["- [ ] study (30x2)"], ["- [x] study (30)"], [("pomodoro", "study (30x2)", 30)] * 2),
    (["- [ ] call mom"], ["- [x] call mom"], [("subtask", "call mom", None)]),
    (["- [ ] Fold (5)"], ["- [x] fold  (10)"], [("subtask", "Fold (5)", 5)]),          # retyped, then ticked
    # Not crossed off:
    (["- [ ] switch (5)"], ["- [ ] switch (5)"], []),
    (["- [x] switch (5)"], ["- [x] switch (5)"], []),
    (["- [x] switch (5)"], ["- [ ] switch (5)"], []),                                  # unticked
    (["- [ ] switch (5)"], [], []),                                                    # removed
    (["- [ ] switch (5)"], ["- [x] fold (5)"], []),                                    # replaced
    ([], ["- [x] switch (5)"], []),                                                    # added already ticked
    (["- [ ] study (30x2)"], ["- [ ] study (30x3)"], []),                              # more to do
    (["- [ ] study (30x2)"], ["- [ ] study (60)"], []),                                # same work, one sitting
    (["- [ ] dry (20) (blocked)"], ["- [ ] dry (20)"], []),
    (["- [ ] study (30x2) (5)"], ["- [ ] study (30) (5)"], [("pomodoro", "study (30x2) (5)", 30)]),
    # Two with the same name are matched in order.
    (["- [ ] read (30)", "- [ ] read (15)"], ["- [ ] read (30)", "- [x] read (15)"], [("subtask", "read (15)", 15)]),
])
def test_subtask_changes(before, after, expected):
    got = [(c["kind"], c["name"], c["minutes"]) for c in crossed.subtask_changes(subs(*before), subs(*after))[0]]
    assert got == expected


@pytest.mark.parametrize("before,after,minutes", [
    (["- [x] switch (5)"], ["- [ ] switch (5)"], [5]),
    (["- [ ] study (30)"], ["- [ ] study (30x3)"], [30, 30]),
    (["- [x] study (30)"], ["- [ ] study (30x2)"], [30, 30]),
    (["- [x] study (30x2)"], ["- [x] study (30x3)"], []),
    (["- [ ] study (30)"], ["- [ ] study (60x2)"], []),
    (["- [x] study (30)"], ["- [ ] study (60)"], []),
])
def test_subtasks_put_back(before, after, minutes):
    done, put_back = crossed.subtask_changes(subs(*before), subs(*after))
    assert done == [] and [p["minutes"] for p in put_back] == minutes


async def test_putting_a_subtask_back_takes_its_minutes_back(conn, asana):
    """Otherwise finishing it again counts its minutes twice."""
    start = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)

    async def copy(step, *lines):
        asana.add("1", "Research (120)", "Subtasks:\n" + "\n".join(lines))
        await sync(conn, asana.client, start + timedelta(minutes=10 * step))
        cur = await conn.execute("SELECT name, minutes FROM crossed_off ORDER BY id")
        return [tuple(r.values()) for r in await cur.fetchall()]

    first, last = ("study (30x2)", 30), ("study (30)", 30)
    await copy(0, "- [ ] study (30x2)", "- [ ] read (30)")
    assert await copy(1, "- [ ] study (30)", "- [ ] read (30)") == [first]
    assert await copy(2, "- [ ] study (30x2)", "- [ ] read (30)") == []
    assert await copy(3, "- [ ] study (30)", "- [ ] read (30)") == [first]
    assert await copy(4, "- [x] study (30)", "- [x] read (30)") == [first, last, ("read (30)", 30)]
    assert await copy(5, "- [ ] study (30)", "- [x] read (30)") == [first, ("read (30)", 30)]   # only the newest
    # Put back further than anything we saw finished: there's nothing more to take away.
    assert await copy(6, "- [ ] study (30x9)", "- [x] read (30)") == [("read (30)", 30)]


async def log(conn):
    cur = await conn.execute("SELECT kind, name, minutes, crossed_at FROM crossed_off ORDER BY crossed_at, id")
    return [(r["kind"], r["name"], r["minutes"], r["crossed_at"]) for r in await cur.fetchall()]


@pytest.fixture
async def asana():
    stub = StubAsana()
    stub.client = AsanaClient("tok", workspace_gid="1", transport=stub.transport())
    yield stub
    await stub.client.aclose()


async def test_sync_notices_each_thing_once(conn, asana):
    asana.add("1", "Research (120)", "Subtasks:\n- [ ] study (30x2)\n- [ ] notes (10)")
    asana.add("2", "Dishes (15)")
    await sync(conn, asana.client, NOW)
    assert await log(conn) == []

    ticked = NOW + timedelta(minutes=4)
    asana.tasks["1"].update(notes="Subtasks:\n- [ ] study (30)\n- [x] notes (10)", modified_at=ticked.isoformat())
    asana.tasks["2"].update(completed=True, completed_at=(NOW + timedelta(minutes=2)).isoformat())
    expected = [("task", "Dishes (15)", 15, NOW + timedelta(minutes=2)),
                ("pomodoro", "study (30x2)", 30, ticked), ("subtask", "notes (10)", 10, ticked)]
    for minutes in (10, 20, 30):   # later syncs see nothing new
        await sync(conn, asana.client, NOW + timedelta(minutes=minutes))
        assert await log(conn) == expected
    assert (await crossed.last(conn))["name"] == "notes (10)"


@pytest.mark.parametrize("modified,expected", [
    (None, 60),                                 # Asana didn't say: when we noticed
    (NOW + timedelta(minutes=25), 25),
    (NOW - timedelta(days=1), 0),               # can't be before the copy that still had it open
    (NOW + timedelta(days=1), 60),              # or in the future (Asana's clock and ours differ)
])
async def test_time_of_a_tick_is_bounded_by_the_two_syncs(conn, asana, modified, expected):
    asana.add("1", "Laundry", "Subtasks:\n- [ ] switch (5)")
    await sync(conn, asana.client, NOW)
    asana.tasks["1"].update(notes="Subtasks:\n- [x] switch (5)", modified_at=modified and modified.isoformat())
    await sync(conn, asana.client, NOW + timedelta(hours=1))
    ((_, _, _, at),) = await log(conn)
    assert at == NOW + timedelta(minutes=expected)


async def test_a_task_first_seen_completed_counts_but_its_old_ticks_do_not(conn, asana):
    done = NOW - timedelta(days=3)
    asana.add("1", "Laundry (60)", "Subtasks:\n- [x] switch (5)", completed=True, completed_at=done.isoformat())
    await sync(conn, asana.client, NOW)
    assert await log(conn) == [("task", "Laundry (60)", 60, done)]


async def test_reopening_takes_it_back_and_finishing_again_counts_again(conn, asana):
    asana.add("1", "Dishes (15)", completed=True, completed_at=NOW.isoformat())
    await sync(conn, asana.client, NOW)
    asana.tasks["1"].update(completed=False, completed_at=None)
    await sync(conn, asana.client, NOW + timedelta(minutes=10))
    assert await log(conn) == []
    again = NOW + timedelta(minutes=15)
    asana.tasks["1"].update(completed=True, completed_at=again.isoformat())
    await sync(conn, asana.client, NOW + timedelta(minutes=20))
    assert await log(conn) == [("task", "Dishes (15)", 15, again)]


async def test_the_record_outlives_the_task(conn, asana):
    asana.add("1", "Dishes (15)", completed=True, completed_at=NOW.isoformat())
    asana.add("2", "Never done (5)")
    await sync(conn, asana.client, NOW)
    asana.tasks.clear()   # deleted, or completed over 30 days ago
    await sync(conn, asana.client, NOW + timedelta(minutes=10))
    assert [name for _, name, _, _ in await log(conn)] == ["Dishes (15)"]


async def test_completing_here_counts_at_once_and_only_once(conn, asana):
    asana.add("1", "Dishes (15)")
    await sync(conn, asana.client, NOW)
    cur = await conn.execute("SELECT * FROM tasks")
    task = await cur.fetchone()
    at = NOW + timedelta(minutes=1)
    await completion.complete(conn, asana.client, task, at)
    assert await log(conn) == [("task", "Dishes (15)", 15, at)]
    asana.tasks["1"]["completed_at"] = (at + timedelta(seconds=1)).isoformat()   # Asana's own time
    await sync(conn, asana.client, NOW + timedelta(minutes=10))
    assert len(await log(conn)) == 1


async def test_a_failed_sync_records_nothing(conn, asana, monkeypatch):
    """The record and the new copy are one transaction: a crash after noticing loses neither."""
    from assistant.asana import sync as sync_module
    asana.add("1", "Dishes (15)")
    await sync(conn, asana.client, NOW)
    asana.tasks["1"].update(completed=True, completed_at=NOW.isoformat())
    monkeypatch.setattr(sync_module, "UPSERT_PROJECTS", "SELECT broken")
    with pytest.raises(psycopg.Error):
        await sync(conn, asana.client, NOW + timedelta(minutes=10))
    assert await log(conn) == []
    monkeypatch.undo()
    await sync(conn, asana.client, NOW + timedelta(minutes=20))
    assert len(await log(conn)) == 1


async def test_completing_during_a_sync_waits_and_is_not_lost(conn, asana):
    """Two connections at once: a tap in Telegram while a sync is writing."""
    asana.add("1", "Dishes (15)")
    await sync(conn, asana.client, NOW)
    await conn.commit()
    cur = await conn.execute("SELECT * FROM tasks")
    task = await cur.fetchone()
    await conn.commit()
    other = await psycopg.AsyncConnection.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row)
    try:
        await crossed.last_copy(conn)   # the sync has begun and holds its rows
        tap = asyncio.create_task(completion.complete(other, asana.client, task, NOW + timedelta(minutes=1)))
        await asyncio.sleep(0.2)
        assert not tap.done()
        await conn.commit()
        assert await tap == "Completed in Asana: Dishes (15)"
        await other.commit()
    finally:
        await other.close()
    assert [name for _, name, _, _ in await log(conn)] == ["Dishes (15)"]


async def test_a_tap_and_a_sync_that_sees_it_do_not_block_each_other(conn, asana):
    """Asana has the completion already, so the sync records it too, while the tap is saving it."""
    asana.add("1", "Dishes (15)")
    await sync(conn, asana.client, NOW)
    await conn.commit()
    task = await (await conn.execute("SELECT * FROM tasks")).fetchone()
    await conn.commit()
    other = await psycopg.AsyncConnection.connect(os.environ["TEST_DATABASE_URL"], row_factory=dict_row)
    try:
        await crossed.notice(conn, await crossed.last_copy(conn), [], NOW)
        tap = asyncio.create_task(completion.complete(other, asana.client, task, NOW))
        await asyncio.sleep(0.2)
        await crossed.record(conn, "task", task, task["name"], 15, NOW, NOW)   # what the sync writes next
        await conn.commit()
        assert await tap == "Completed in Asana: Dishes (15)"
        await other.commit()
    finally:
        await other.close()
    assert [name for _, name, _, _ in await log(conn)] == ["Dishes (15)"]


async def test_status_when_asanas_clock_is_ahead(conn, asana):
    asana.add("1", "Dishes (15)", completed=True, completed_at=(NOW + timedelta(seconds=40)).isoformat())
    await sync(conn, asana.client, NOW)
    text = await status.status(conn, NOW, CHI, NOW, 0, [])
    assert "Last crossed off: Dishes (15), 0m ago" in text


async def test_local_tasks_are_left_alone(conn, asana):
    await add_task(conn, "Mine (5)", gid="1", source="local", completed_at=NOW)
    asana.add("1", "Asana's (5)")
    await sync(conn, asana.client, NOW)
    assert await log(conn) == []


async def test_laundry_steps_count_but_snoozing_does_not(conn):
    n = FakeNotifier()
    engine = Engine(n, CHI, {"wash_minutes": 2})
    await engine.start(conn, "laundry", NOW)
    await engine.start(conn, "laundry", NOW)   # already open: only shows where it's at
    wf = await engine.open_one(conn, "laundry")
    wf = await engine.enter(conn, wf, "wash_done", NOW)
    await engine.press(conn, wf["id"], wf["data"]["seq"], 2, NOW)            # Snooze 15m
    wf = await engine.open_one(conn, "laundry")
    await engine.press(conn, wf["id"], wf["data"]["seq"], 0, NOW)            # Moved to dryer
    await engine.press(conn, wf["id"], wf["data"]["seq"], 0, NOW)            # the same button, now stale
    assert [(k, name) for k, name, _, _ in await log(conn)] == [
        ("step", "laundry: started"), ("step", "laundry: moved to dryer")]


async def test_migration_keeps_existing_data():
    """Upgrade a database that already has completed tasks and repeated subtasks."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    files = db.migration_files()
    index = [f.name for f in files].index("007_crossed_off.sql")
    c = await psycopg.AsyncConnection.connect(url, row_factory=dict_row)
    try:
        await c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        for f in files[:index]:
            await c.execute(f.read_text())
        await c.execute("INSERT INTO tasks (id, source, external_id, name, minutes, completed_at) VALUES"
                        " (1, 'asana', '1', 'Done (5)', 5, %s), (2, 'asana', '2', 'Open (5)', 5, NULL)", (NOW,))
        await c.execute("INSERT INTO subtasks VALUES (2, 0, 'study (30x2)', NULL, false, false),"
                        " (2, 1, 'read (10)', 10, false, false)")
        await c.execute(files[index].read_text())
        assert await log(c) == [("task", "Done (5)", 5, NOW)]
        cur = await c.execute("SELECT text, minutes, repeats FROM subtasks ORDER BY position")
        assert [tuple(r.values()) for r in await cur.fetchall()] == [("study (30x2)", 30, 2), ("read (10)", 10, 1)]
    finally:
        await c.rollback()
        await c.close()
