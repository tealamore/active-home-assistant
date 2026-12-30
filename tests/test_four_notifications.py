"""The update that leaves four kinds of notifications (migration 034), on a database that the version before it used."""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from assistant import db
from tests.live import live_world
from tests.test_questions import Phone, add_tasks, rows
from tests.test_sessions import Computer, passes

GONE = ["how_long", "pick_chore", "time_up", "morning", "deadline", "brief"]


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks) as w:
        w.phone, w.pc = Phone(w), Computer(w, w.http["watcher"])
        yield w


async def left_open(world, kind: str, later=timedelta(), **columns) -> str:
    """A question as the version before this one left it."""
    now, id = world.clock.now, str(uuid4())
    row = {"id": id, "kind": kind, "alert": "normal", "text": f"{kind}?", "created_at": now, "show_at": now + later,
           "expires_at": now + timedelta(hours=8), "gid": "2", "name": "Gym", **columns}
    async with world.pool.connection() as c:
        await c.execute(f"INSERT INTO questions ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})", list(row.values()))
    return id


async def update(world) -> None:
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM schema_migrations WHERE name = '034_four_notifications.sql'")
        await c.commit()
        assert await db.migrate(c) == ["034_four_notifications.sql"]


async def test_what_was_open_goes_away(world):
    old = {kind: await left_open(world, kind) for kind in [*GONE, "nudge", "notice", "timer"]}
    snoozed = await left_open(world, "nudge", later=timedelta(minutes=10))
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO scheduled_events (kind, due_at, payload) VALUES ('nudge_again', %s, %s)",
                        (world.clock.now, Jsonb({"suggestion_id": 1})))
        await c.execute("INSERT INTO settings (key, value) VALUES ('next_at', '\"2026-12-12T21:30:00+00:00\"'), ('working_since', '\"x\"')")
    await update(world)
    still = {id for id, in await rows(world, "SELECT id::text FROM questions WHERE status = 'open'")}
    assert still == {old["notice"], old["timer"], snoozed}
    assert await rows(world, "SELECT status FROM scheduled_events") == [("cancelled",)]
    assert await rows(world, "SELECT key FROM settings WHERE key IN ('next_at', 'working_since')") == []
    await world.tick(minutes=10)
    assert (await world.phone.current())["id"] == snoozed


async def test_an_app_that_still_has_one_of_them(world):
    """It can read it, and what you completed or dismissed there still counts for something."""
    ids = {kind: await left_open(world, kind) for kind in GONE}
    await update(world)
    for kind, id in ids.items():
        q = (await world.phone.http.get(f"/v1/questions/{id}")).json()
        assert (q["kind"], q["status"], [o["label"] for o in q["options"]]) == (kind, "expired", ["Completed", "Dismiss"])
        assert (await world.phone.post(id, "dismiss")).json()["status"] == "ignored"
        assert (await world.phone.post(id, "snooze")).status_code == 400
    recent = (await world.phone.http.get("/v1/questions?status=recent")).json()["questions"]
    assert {q["kind"] for q in recent} == set(GONE)
    assert (await world.phone.post(ids["deadline"], "completed")).json()["status"] == "accepted"
    await world.tick(seconds=31)
    assert world.asana.tasks["2"]["completed"] is True


async def test_whats_blocking_you_from_a_break_before_the_update(world):
    """Those had no suggestion behind them that could take note of the answer."""
    id = await left_open(world, "blocked_by")
    await update(world)
    assert (await world.phone.post(id, "not_today")).json()["status"] == "accepted"
    assert await rows(world, "SELECT count(*) FROM suggestions") == [(0,)]


async def test_a_game_from_before_the_update(world):
    """It had asked "How long?" already, so that sitting gets nothing more."""
    await world.phone.http.put("/v1/device", json={"push_token": "x", "kinds": ["nudge"]})
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO sessions (id, kind, name, started_at, seen_at, checked_at, asked, ring_at) VALUES"
                        " (%s, 'game', 'Hades', %s, %s, %s, true, %s)",
                        (uuid4(), *[world.clock.now - timedelta(minutes=m) for m in (10, 0, 0, -50)]))
    await update(world)
    await world.pc.open("Hades")
    await passes(world, 90)
    assert await rows(world, "SELECT * FROM questions") == []
