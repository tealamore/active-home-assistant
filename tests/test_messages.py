"""Timers, the morning brief and plain messages: in the app if it can show them, in Telegram if not."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import psycopg
import pytest

from assistant import db
from assistant.messages import Messenger
from tests.fakes import FakeNotifier
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_new_day import put
from tests.test_questions import UTC, Phone, ids
from tests.test_reminders import KINDS, connect, listed, texts

MORNING = datetime(2026, 12, 12, 14, 30, tzinfo=timezone.utc)   # Saturday 8:30 in Chicago, when quiet hours end
ALL = [*KINDS, "timer", "brief", "notice"]


def add_tasks(asana):
    asana.add("1", "Report (60)", due_on="2026-12-12")
    asana.add("2", "Taxes (30)", due_on="2026-12-10")
    asana.add("3", "Tomorrow", due_on="2026-12-13")


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, monkeypatch, google):
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, monkeypatch, add_tasks, start=MORNING, firebase=google) as w:
        w.phone = Phone(w)
        await connect(w, ALL)
        await put(w, "nudges_a_day", 0)
        yield w


async def timer(world, **fields):
    return await world.phone.http.post("/v1/timers", json={"id": str(uuid4()), "minutes": 20, "label": "Water the plants", **fields})


async def running(world) -> list[dict]:
    return (await world.phone.http.get("/v1/activity")).json()["timers"]


# ---------- timers ----------

async def test_a_timer(world):
    id, due = str(uuid4()), (world.clock.now + timedelta(minutes=20)).strftime(UTC)
    expected = {"id": id, "label": "Water the plants", "due_at": due}
    replies = await asyncio.gather(*(timer(world, id=id) for _ in range(5)))   # sent again and again
    assert all(r.json() == {"timer": expected} for r in replies) and await running(world) == [expected]
    await world.tick(minutes=19, seconds=59)
    assert await listed(world) == []
    await world.tick(seconds=1)
    (q,) = await listed(world)
    assert (q["kind"], q["text"], ids(q)) == ("timer", "Timer: Water the plants", ["ok"])
    assert await world.phone.answer(q, "ok") is None
    assert await running(world) == [] and world.replies() == []
    assert (await timer(world, id=id)).json() == {"timer": expected}   # a very late retry starts nothing
    await world.tick(hours=1)
    assert await listed(world) == []


async def test_two_timers_at_once_both_show_and_ring_in_quiet_hours(world):
    world.clock.now = MORNING - timedelta(hours=3)
    await timer(world, label="Eggs")
    await timer(world, label="Rice")
    await world.tick(minutes=20)
    assert sorted(texts(await listed(world))) == ["Timer: Eggs", "Timer: Rice"] and len(world.firebase.pushes) == 2


async def test_cancelling(world):
    id = (await timer(world)).json()["timer"]["id"]
    for _ in range(2):
        assert (await world.phone.http.delete(f"/v1/timers/{id}")).status_code == 204
    assert await running(world) == []
    id = (await timer(world)).json()["timer"]["id"]
    await world.tick(minutes=20)
    r = await world.phone.http.delete(f"/v1/timers/{id}")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "too_late")
    assert (await world.phone.http.delete(f"/v1/timers/{uuid4()}")).status_code == 404


async def test_one_from_telegram_shows_in_the_app_and_can_be_cancelled_there(world):
    await world.say("/timer 5m stretch")
    (t,) = await running(world)
    assert t["label"] == "stretch"
    assert (await world.phone.http.delete(f"/v1/timers/{t['id']}")).status_code == 204
    await world.tick(minutes=5)
    assert await listed(world) == []


async def test_a_timer_after_the_pc_was_off(world):
    await timer(world)
    await world.tick(hours=1)
    assert texts(await listed(world)) == ["(late, server was down) Timer: Water the plants"]


async def test_no_label_and_odd_ones(world):
    assert (await timer(world, label=None)).json()["timer"]["label"] == "Timer"
    assert (await timer(world, label="  a\n b ")).json()["timer"]["label"] == "a b"


@pytest.mark.parametrize("fields", [{"id": "x"}, {"id": None}, {"minutes": 0}, {"minutes": None}, {"minutes": "20"},
                                    {"minutes": 10081}, {"minutes": 1.5}, {"label": 5}, {"label": "x" * 201}])
async def test_bad_timers(world, fields):
    r = await timer(world, **fields)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field")
    assert await running(world) == []


async def test_timers_already_running_carry_over(conn):
    """Migration 020 on a database with timers from before the app."""
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await conn.commit()
    files = db.migration_files()
    before = [f for f in files if f.name < "020"]
    for f in before:
        await conn.execute(f.read_text())
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())")
    await conn.execute("INSERT INTO scheduled_events (kind, due_at, payload) VALUES ('timer', now(), '{\"label\": \"Tea\"}'),"
                       " ('timer', now(), '{}'), ('wf_step', now(), '{\"seq\": 1}')")
    await conn.execute(next(f for f in files if f.name.startswith("020")).read_text())
    cur = await conn.execute("SELECT kind, payload ? 'id' AS has, payload->>'label' AS label FROM scheduled_events ORDER BY id")
    assert [tuple(r.values()) for r in await cur.fetchall()] == [("timer", True, "Tea"), ("timer", True, None), ("wf_step", False, None)]


# ---------- the brief ----------

async def test_the_morning_brief(world):
    await world.phone.http.post("/v1/workflows", json={"kind": "laundry"})
    await world.rules()
    (q,) = await listed(world)
    assert (q["kind"], ids(q)) == ("brief", ["ok"])
    assert q["text"] == "Good morning. 2 tasks today, 1 of them late. Laundry: Washing, next step at 08:32."
    assert [t["name"] for t in q["tasks"]] == ["Taxes", "Report"]
    for _ in range(8):   # once, and no separate list of overdue tasks
        world.clock.advance(minutes=50)
        await world.rules()
    assert [q["kind"] for q in await listed(world, "recent")].count("brief") == 1 and world.replies() == []


async def test_a_brief_with_nothing_due(world):
    world.asana.tasks.clear()
    await world.sync()
    await world.rules()
    assert texts(await listed(world)) == ["Good morning. Nothing is due today."]


# ---------- plain messages ----------

async def test_asana_down_and_back(world):
    world.asana.status = 503
    for _ in range(3):
        await world.sync()
    (q,) = await listed(world)
    assert (q["kind"], ids(q)) == ("notice", ["ok"]) and "Asana" in q["text"]
    world.asana.status = 200
    world.clock.advance(minutes=1)
    await world.sync()
    assert len(await listed(world)) == 2 and world.replies() == []   # one doesn't replace the other


async def test_an_unexpected_error_says_only_its_type(world):
    await world.parts.reporter.report("the rules loop", RuntimeError("secret detail"))
    (q,) = await listed(world)
    assert q["text"] == "Unexpected error in the rules loop: RuntimeError. Details are in docker compose logs."


@pytest.mark.parametrize("kinds", [None, KINDS])
async def test_an_older_app_leaves_them_in_telegram(world, kinds):
    await connect(world, kinds)
    await timer(world, minutes=1)
    await world.tick(minutes=1)
    await world.rules()
    await world.parts.reporter.report("a test", RuntimeError())
    assert await listed(world) == []
    assert [t.split()[0] for t in world.replies()] == ["Timer:", "Good", "Unexpected"]


async def test_with_the_database_down_it_goes_to_telegram():
    class Down:
        def connection(self):
            raise psycopg.OperationalError("no database")

    telegram = FakeNotifier()
    await Messenger(telegram, Down(), None).send("Unexpected error")
    assert telegram.sent == [("Unexpected error", None)]


async def test_only_the_apps_key(world):
    for part in ("watcher", "plugin"):
        for method, path in (("POST", "/v1/timers"), ("DELETE", f"/v1/timers/{uuid4()}")):
            assert (await world.http[part].request(method, path)).status_code == 403
