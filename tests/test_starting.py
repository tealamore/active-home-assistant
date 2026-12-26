"""Starting a task in the app, without being asked: the same running task as "Doing it" on a nudge."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete, listing
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, add_tasks, check_shape, ids, labels, nudge, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer, now, passes, reply, ringing


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday, with a phone that nudges can reach."""
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, add_tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "explore_percent", 0)
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def start(world, gid="2", status=200, at=None, **fields) -> dict:
    body = {"id": str(uuid4()), "task_gid": gid, "subtask": None, "block_minutes": None,
            "started_at": (at or world.clock.now).strftime(UTC), **fields}
    r = await world.phone.http.post("/v1/starts", json=body)
    assert r.status_code == status, r.text
    return check_shape(r.json()["question"]) if status == 200 else r.json()["error"]


async def running(world) -> list[tuple]:
    return await rows(world, "SELECT name FROM questions WHERE kind = 'in_progress' AND status = 'open' ORDER BY created_at")


async def lasts(world, question) -> int:
    ((minutes,),) = await rows(world, "SELECT extract(epoch FROM expires_at - show_at)::int / 60 FROM questions WHERE id = %s",
                               question["id"])
    return minutes


# ---------- starting and finishing ----------

async def test_started_and_done(world):
    id = str(uuid4())
    q = await start(world, id=id)
    assert (q["id"], q["kind"], q["alert"], q["text"]) == (id, "in_progress", "silent", "Doing: Gym")
    assert ids(q) == ["completed", "stop", "running"] and labels(q) == ["Gym"]
    assert await world.phone.current() == q
    await world.phone.answer(q, "completed")
    assert "Gym" not in labels(await listing(world)) and await world.phone.current() is None
    await world.tick(seconds=31)
    assert world.asana.completed == ["2"]


async def test_nothing_else_asks_while_you_are_at_it(world):
    """The nudge would come at 90 minutes without anything crossed off, and the evening reminder at 6 PM."""
    await world.tick(hours=1, minutes=20)
    q = await start(world)
    before = await rows(world, "SELECT count(*) FROM questions")
    for _ in range(89):
        await world.tick(minutes=1)
        await world.rules()
    assert await rows(world, "SELECT count(*) FROM questions") == before
    await world.phone.answer(q, "stop")
    for _ in range(20):
        await world.tick(minutes=1)
        await world.rules()
    assert await rows(world, "SELECT count(*) FROM questions") > before


async def test_a_push_is_not_needed_for_what_you_did_yourself(world):
    await start(world)
    await world.tick(minutes=2)
    assert world.pushes == []


@pytest.mark.parametrize("name, minutes", [("Tidy up", 60), ("Tidy up (5)", 60), ("Tidy up (30)", 60), ("Tidy up (31)", 61),
                                           ("Tidy up (90)", 120), ("Tidy up (210)", 240), ("Tidy up (900000)", 240),
                                           ("Tidy up (t 200)", 60)])   # one block of 30
async def test_how_long_it_stays_quiet(world, name, minutes):
    world.asana.add("9", name, due_on=DAY)
    await world.sync()
    block = 30 if "(t " in name else None
    assert await lasts(world, await start(world, "9", block_minutes=block)) == minutes


async def test_doing_it_on_a_nudge_gets_as_long(world):
    assert await lasts(world, await world.phone.answer(await nudge(world, "Gym"), "doing")) == 90
    shower = await world.phone.answer(await world.phone.answer(await nudge(world, "Gym"), "not_this"), "shower")
    assert await lasts(world, shower) == 60


async def test_never_finished_it_goes_away_and_nudges_come_back(world):
    await start(world, "4")
    await world.tick(minutes=59)
    assert await running(world) == [("Water plants",)]
    await world.tick(minutes=1)
    assert await running(world) == [] and "Water plants" in labels(await listing(world))


# ---------- one at a time ----------

async def test_another_one_takes_its_place(world):
    first = await start(world)
    await start(world, "4")
    assert await running(world) == [("Water plants",)]
    assert await world.phone.answer(first, "completed") is None   # Done on a screen that was behind: it was still done
    assert "Gym" not in labels(await listing(world)) and await running(world) == [("Water plants",)]


async def test_it_takes_the_place_of_a_nudge(world):
    asked = await nudge(world, "Laundry")
    await start(world)
    assert (await world.phone.get(asked["id"]))["status"] == "replaced"


async def test_the_same_one_sent_again(world):
    """The reply got lost, so the phone tries again: also after it's done."""
    id = str(uuid4())
    first = await start(world, id=id)
    assert await start(world, id=id) == first
    assert (await asyncio.gather(*[start(world, id=id) for _ in range(5)])) == [first] * 5
    await world.phone.answer(first, "completed")
    assert (await start(world, id=id))["status"] == "answered"
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'in_progress'") == [(1,)]


async def test_two_taps_at_once_leave_one_running(world):
    await asyncio.gather(*[start(world, gid) for gid in ("1", "2", "4") * 3])
    assert len(await running(world)) == 1


async def test_crossed_off_somewhere_else(world):
    await start(world)
    await complete(world, task_gid="2")
    await world.tick(minutes=1)
    assert await running(world) == [] and await world.phone.current() is None


# ---------- what can be started ----------

async def test_a_part_and_a_block(world):
    world.asana.add("9", "Write (t 90)", due_on=DAY)
    await world.sync()
    q = await start(world, "3", subtask="study (30x2)")
    assert (q["text"], q["tasks"][0]["pick"]["subtask"]) == ("Doing: study", "study (30x2)")
    await world.phone.answer(q, "completed")
    q = await start(world, "9", block_minutes=30)
    assert (q["text"], q["tasks"][0]["pick"]["block_minutes"]) == ("Doing: Write", 30)
    await world.phone.answer(q, "completed")
    await world.tick(seconds=31)
    assert world.asana.tasks["3"]["notes"].startswith("Subtasks:\n- [ ] study (30)") and world.asana.completed == []


async def test_one_that_is_never_suggested(world):
    """No estimate, so no nudge ever names it. You can still start it."""
    q = await start(world, "5")
    assert q["text"] == "Doing: Someday"
    await world.phone.answer(q, "completed")
    await world.tick(seconds=31)
    assert world.asana.completed == ["5"]


async def test_the_list_says_what_can_be_started(world):
    world.asana.add("6", "Taxes (30)", "Blocked: yes", due_on=DAY)
    await world.sync()
    await world.phone.answer(await start(world, "1"), "running")   # the washer is on
    listed = await listing(world)
    can = {t["name"]: t["can_start"] for t in listed["tasks"] + listed["others"]}
    assert can == {"Laundry": False, "Gym": True, "Research": True, "Water plants": True, "Someday": True, "Taxes": False}


async def test_what_cannot_be_started(world):
    await complete(world, task_gid="4")
    for fields in ({"gid": "404"}, {"gid": "4"}, {"gid": "3", "subtask": "study (30)"}, {"gid": "2", "block_minutes": 30}):
        assert (await start(world, status=409, **fields))["code"] == "not_started"
    assert await rows(world, "SELECT * FROM questions") == []


@pytest.mark.parametrize("fields", [{"id": "1"}, {"task_gid": None}, {"task_gid": "x"}, {"subtask": ""}, {"subtask": 5},
                                    {"block_minutes": 0}, {"block_minutes": True}, {"subtask": "a", "block_minutes": 30},
                                    {"started_at": None}, {"started_at": "today"}, {"started_at": "2026-12-12T15:00:00"}])
async def test_bad_input(world, fields):
    assert (await start(world, status=400, **fields))["code"] == "bad_field"


async def test_only_the_app_can_start_one(world):
    for part in ("watcher", "plugin", "updater"):
        r = await world.http[part].post("/v1/starts", json={})
        assert r.status_code == 403


# ---------- a phone that couldn't reach us ----------

async def test_it_counts_from_when_you_tapped(world):
    q = await start(world, at=world.clock.now - timedelta(minutes=50))
    await world.tick(minutes=39)
    assert await running(world) == [("Gym",)]   # 60 minutes and half an hour more, from the tap
    await world.phone.answer(q, "completed", at=world.clock.now - timedelta(minutes=70))
    ((crossed,),) = await rows(world, "SELECT crossed_at FROM crossed_off")
    assert crossed == world.clock.now - timedelta(minutes=70)   # not the moment it reached us


async def test_too_long_ago_changes_nothing(world):
    asked = await nudge(world, "Laundry")
    error = await start(world, status=409, at=world.clock.now - timedelta(minutes=90))
    assert error["code"] == "not_started" and (await world.phone.current())["id"] == asked["id"]


async def test_a_clock_that_is_ahead(world):
    q = await start(world, at=world.clock.now + timedelta(days=3))
    assert q["created_at"] == world.clock.now.strftime(UTC) and await lasts(world, q) == 90
    await world.tick(minutes=90)
    assert await running(world) == []


# ---------- in a game ----------

async def test_in_a_game_it_is_the_break(world):
    await ringing(world, "120")   # it rings now
    q = await start(world, "4")
    session, asked = await now(world)
    assert (session["state"], session["ring_at"], asked["id"], q["text"]) == ("paused", None, q["id"], "Paused for Water plants")
    await passes(world, 20)
    assert (await now(world))[1]["id"] == q["id"]   # no ring while you're at it
    session, asked = await reply(world, q, "completed")
    assert (session["state"], asked["kind"]) == ("playing", "how_long")


async def test_another_one_during_the_break(world):
    """Two tasks can't both be the break, and finishing the second one ends it."""
    _, first = await reply(world, await ringing(world), "doing")
    second = await start(world, "4")
    assert (await world.phone.get(first["id"]))["status"] == "replaced" and len(await running(world)) == 1
    session, asked = await reply(world, second, "completed")
    assert (session["state"], asked["kind"]) == ("playing", "how_long")


async def test_a_game_opened_afterwards_waits(world):
    q = await start(world)
    await world.pc.open()
    await passes(world, 30)
    assert (await now(world))[1]["id"] == q["id"]
    await world.phone.answer(q, "completed")
    await passes(world, 1)
    r = (await world.phone.http.get("/v1/current")).json()
    assert r["question"]["kind"] == "how_long"
