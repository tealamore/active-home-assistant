"""What you're doing, from Obsidian: the same task in progress as the app's, whichever of them started it."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from assistant import settings
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import listing
from tests.test_new_day import put
from tests.test_plugin_calls import PluginClient, record
from tests.test_questions import DAY, UTC, Phone, add_tasks, ids, nudge, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer, now, ringing
from tests.test_starting import running, start as start_in_app

STUDY = "Subtasks:\n- [ ] study (30x2)\n- [ ] read (30)"


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday, with a phone that can be woken, while you're out as far as nudges go."""
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, add_tasks, firebase=google) as w:
        w.phone, w.pushes, w.google = Phone(w), google.pushes, google
        await connect(w, KINDS)
        async with w.pool.connection() as c:   # no nudges of its own in between
            await settings.hold(c, w.clock.now + timedelta(hours=6), "out")
        w.pc = Computer(w, w.http["watcher"])
        w.plugin = PluginClient(w.port, w.http["plugin"].headers["Authorization"].removeprefix("Bearer "))
        yield w
        await w.plugin.http.aclose()


async def doing(world) -> dict | None:
    r = await world.plugin.http.get("/doing")
    assert r.status_code == 200 and set(r.json()) == {"data"}, r.text
    if r.json()["data"] is not None:
        assert set(r.json()["data"]) == {"id", "gid", "subtask", "block_minutes", "started_at"}
    return r.json()["data"]


async def start(world, gid="2", status=200, at=None, **fields) -> dict:
    data = {"id": str(uuid4()), "gid": gid, "subtask": None, "started_at": (at or world.clock.now).strftime(UTC), **fields}
    r = await world.plugin.http.post("/doing", json={"data": data})
    assert r.status_code == status, r.text
    return r.json()["data"] if status == 200 else r.json()["error"]


async def finish(world, task: dict | str, option="completed", status=200, at=None, **fields) -> dict | None:
    id = task if isinstance(task, str) else task["id"]
    data = {"answer_id": str(uuid4()), "option": option, "answered_at": (at or world.clock.now).strftime(UTC), **fields}
    r = await world.plugin.http.put(f"/doing/{id}", json={"data": data})
    assert r.status_code == status, r.text
    return r.json()["data"] if status == 200 else r.json()["error"]


async def pushed(world) -> list[str]:
    """The ids of the questions that the phone was woken for since the last time."""
    await world.tick(seconds=1)
    found = [p["data"]["id"] for p in world.pushes]
    world.pushes.clear()
    return found


# ---------- both show the same one ----------

async def test_started_in_obsidian_it_shows_in_the_app(world):
    task = await start(world)
    assert (task["gid"], task["subtask"], task["block_minutes"]) == ("2", None, None) and await doing(world) == task
    assert task["started_at"] == world.clock.now.strftime(UTC)
    assert await pushed(world) == [task["id"]]   # the app can't know otherwise
    q = await world.phone.current()
    assert (q["id"], q["text"], q["alert"], ids(q)) == (task["id"], "Doing: Gym", "silent", ["completed", "stop", "running"])
    await world.phone.answer(q, "completed")
    assert await doing(world) is None and "Gym (60)" not in await world.plugin.names()


async def test_started_in_the_app_it_shows_in_obsidian(world):
    assert await doing(world) is None
    q = await start_in_app(world, "3", subtask="study (30x2)")
    task = await doing(world)
    assert (task["id"], task["gid"], task["subtask"]) == (q["id"], "3", "study (30x2)")
    await world.phone.answer(q, "stop")
    assert await doing(world) is None


async def test_doing_it_on_a_nudge_shows_too(world):
    await world.phone.answer(await nudge(world, "Water plants"), "doing")
    assert (await doing(world))["gid"] == "4"


async def test_exactly_as_the_plugin_sends_it(world):
    """obsidian-asana, src/asana/api.ts: JSON.stringify and new Date().toISOString()."""
    http, headers = world.plugin.http, {"Content-Type": "application/json"}
    id, moment = "0b8f1c1e-5a35-4f0e-9d38-2f6a3c1d9e10", world.clock.now.strftime("%Y-%m-%dT%H:%M:%S.123Z")
    r = await http.post("/doing", headers=headers, content=(
        '{"data":{"id":"%s","gid":"3","subtask":"read (30)","started_at":"%s"}}' % (id, moment)))
    assert (r.status_code, r.json()["data"]["id"]) == (200, id)
    r = await http.put(f"/doing/{id}", headers=headers, content=(
        '{"data":{"answer_id":"7d1b0f52-1c0e-4b52-8a53-6f0f3d2a4b11","option":"completed","answered_at":"%s"}}' % moment))
    assert (r.status_code, r.json()) == (200, {"data": None})
    assert await record(world) == [("subtask", "read (30)")]


async def test_never_two_at_once(world):
    first = await start_in_app(world, "2")
    task = await start(world, "4")
    assert await running(world) == [("Water plants",)]
    assert (await world.phone.get(first["id"]))["status"] == "replaced"
    await start_in_app(world, "2")
    assert (await doing(world))["gid"] == "2" and task["gid"] == "4"
    await asyncio.gather(*[call(world, gid) for gid in ("1", "2", "4") * 3 for call in (start, start_in_app)])
    assert len(await running(world)) == 1


async def test_still_on_it_is_the_same_task(world):
    task = await start(world, "4")
    await world.tick(minutes=10)
    asked = await doing(world)
    assert asked["id"] != task["id"] and {**asked, "id": ""} == {**task, "id": ""}   # when you started stays
    assert (await world.phone.current())["text"] == "Still on Water plants?"
    assert await finish(world, task) is None   # Obsidian hadn't looked again yet
    await world.tick(seconds=31)
    assert world.asana.completed == ["4"] and await running(world) == []


async def test_it_lets_go_by_itself(world):
    await start(world, "4")
    await put(world, "quiet_hours", {"start": "02:00", "end": "03:00"})
    for _ in range(41):
        await world.tick(minutes=1)
    assert await doing(world) is None


async def test_not_a_shower_or_a_machine(world):
    await world.phone.answer(await world.phone.answer(await nudge(world, "Gym"), "not_this"), "shower")
    assert len(await running(world)) == 1 and await doing(world) is None
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    await world.phone.answer(await start_in_app(world, "9"), "running")
    await world.tick(minutes=121)
    assert await running(world) == [("Bread machine",)] and await doing(world) is None


# ---------- finishing and stopping ----------

async def test_done_in_obsidian(world):
    task = await start(world)
    await pushed(world)
    await world.phone.current()
    assert await finish(world, task) is None
    assert await pushed(world) == [task["id"]]   # its note goes away
    assert await world.phone.current() is None and await pushed(world) == []
    assert world.asana.completed == []           # 30 seconds to undo it, as in the app
    await world.tick(seconds=31)
    assert world.asana.completed == ["2"] and await record(world) == [("task", "Gym (60)")]
    assert await rows(world, "SELECT via FROM completions") == [("plugin",)]


async def test_stopped_in_obsidian(world):
    task = await start(world)
    assert await finish(world, task, "stop") is None
    assert await running(world) == [] and await record(world) == [] and "Gym (60)" in await world.plugin.names()
    assert await pushed(world) == []   # the phone never heard that it began


async def test_a_pomodoro_counts_once_as_time_worked(world):
    """Obsidian ticks its own copy too, and that can be saved with a later edit, before or after ours."""
    task = await start(world, "3", subtask="study (30x2)")
    await finish(world, task)
    assert await record(world) == [("pomodoro", "study (30x2)")]
    after = STUDY.replace("(30x2)", "(30)") + "\n- [ ] summary (10)"
    assert (await world.plugin.put("3", {"notes": after})).status_code == 200
    await world.tick(seconds=31)
    await world.sync()
    assert world.asana.tasks["3"]["notes"] == after and await record(world) == [("pomodoro", "study (30x2)")]
    assert [t["minutes_done"] for t in (await listing(world))["tasks"] if t["gid"] == "3"] == [30, 30, 30]


async def test_a_block_of_a_long_task(world):
    """Starting it in Obsidian is starting its next block, as in the app, and finishing that leaves the task."""
    world.asana.add("9", "Write (t 90)", due_on=DAY)
    await world.sync()
    task = await start(world, "9")
    assert task["block_minutes"] == 30
    await finish(world, task)
    await world.tick(seconds=31)
    assert await record(world) == [("block", "Write (t 90)")] and world.asana.writes == [] and await doing(world) is None
    await start(world, "9")
    await world.plugin.put("9", {"completed": True})   # or all of it
    assert await doing(world) is None
    await world.tick(seconds=31)
    assert world.asana.completed == ["9"]


@pytest.mark.parametrize("change, gid, subtask, over", [
    ({"completed": True}, "2", None, True), ({"completed": True}, "4", None, False),
    ({"due_on": "2026-12-13"}, "2", None, True), ({"due_on": DAY}, "2", None, False), ({"due_on": "2026-12-13"}, "4", None, False),
    ({"notes": STUDY.replace("(30x2)", "(30)")}, "3", "study (30x2)", True),
    ({"notes": STUDY.replace("[ ] read", "[x] read")}, "3", "study (30x2)", False),
])
async def test_what_the_plugin_already_sent_ends_it_too(world, change, gid, subtask, over):
    """Completed, bumped or ticked in Obsidian: the phone hears that you're not at it any more."""
    q = await start_in_app(world, "3" if subtask else "2", subtask=subtask)
    assert (await world.plugin.put(gid, change)).status_code == 200
    assert (await doing(world) is None) == over
    assert await pushed(world) == ([q["id"]] if over else [])


async def test_a_change_that_asana_refuses_ends_nothing(world):
    await start_in_app(world)
    world.asana.status = 503
    assert (await world.plugin.put("2", {"due_on": "2026-12-13"})).status_code == 502
    assert (await doing(world))["gid"] == "2"


async def test_sent_again_after_a_lost_reply(world):
    id, answer = str(uuid4()), str(uuid4())
    world.asana.add("9", "Write (t 90)", due_on=DAY)
    await world.sync()
    tasks = [await start(world, "9", id=id) for _ in range(3)]
    assert tasks == [tasks[0]] * 3 and tasks[0]["id"] == id
    assert [await finish(world, id, answer_id=answer) for _ in range(3)] == [None] * 3
    await asyncio.gather(*[finish(world, id) for _ in range(5)])   # five taps
    assert await start(world, "9", id=id) is None   # and the start arrives once more
    assert await record(world) == [("block", "Write (t 90)")]


async def test_an_old_one_never_stops_the_new_one(world):
    old = await start(world)
    new = await start(world, "4")
    assert await finish(world, old, "stop") == new
    assert await finish(world, old) == new   # it was done after all, and that counts
    assert await record(world) == [("task", "Gym (60)")]


async def test_done_but_it_was_renamed(world):
    task = await start(world, "3", subtask="study (30x2)")
    world.asana.tasks["3"]["notes"] = STUDY.replace("study", "learn")
    await world.sync()
    assert (await finish(world, task, status=409))["code"] == "not_completed"
    assert await doing(world) is None and await record(world) == []


# ---------- what your phone hears ----------

async def test_nothing_is_pushed_for_what_the_phone_did(world):
    await world.phone.answer(await start_in_app(world), "stop")
    q = await start_in_app(world)
    await doing(world)
    await world.phone.answer(q, "completed")
    await doing(world)
    assert await pushed(world) == []


async def test_a_new_one_is_one_push(world):
    await start_in_app(world)
    task = await start(world, "4")
    assert await pushed(world) == [task["id"]]
    assert await pushed(world) == []


async def test_the_phone_is_told_later_if_google_is_down(world):
    q = await start_in_app(world)
    await finish(world, q, "stop")
    world.google.status = 503
    assert await pushed(world) == []
    world.google.status = 200
    assert await pushed(world) == [q["id"]] and await pushed(world) == []


async def test_what_was_waiting_on_it_reaches_the_phone(world):
    """Water plants first, and then the gym."""
    blocked = await world.phone.answer(await nudge(world, "Gym"), "not_this")
    first = await world.phone.answer(blocked, "other", task_gid="4")
    await finish(world, first)
    after = await rows(world, "SELECT id::text FROM questions WHERE status = 'open' AND kind = 'after_blocker'")
    assert await pushed(world) == [after[0][0]]
    assert (await world.phone.current())["text"] == "Gym now, or in 1 or 2 hours?"


@pytest.mark.parametrize("how", ["doing", "tasks", "notes"])
async def test_finishing_here_brings_the_next_one(world, how):
    """What's next reaches the phone, whichever call it was finished with."""
    async with world.pool.connection() as c:
        await settings.let_go(c, "out")
    task = await start(world, "3" if how == "notes" else "2", subtask="study (30x2)" if how == "notes" else None)
    await pushed(world)
    if how == "doing":
        await finish(world, task)
    elif how == "tasks":
        await world.plugin.put("2", {"completed": True})
    else:
        await world.plugin.put("3", {"notes": STUDY.replace("(30x2)", "(30)")})
    (id,) = await pushed(world)
    q = await world.phone.current()
    assert (q["id"], q["kind"]) == (id, "nudge") and q["text"].startswith("Next: ")


async def test_in_a_game_it_is_the_break(world):
    async with world.pool.connection() as c:
        await settings.let_go(c, "out")   # then nothing asks about a game either
    await ringing(world, "120")
    task = await start(world, "4")
    session, asked = await now(world)
    assert (session["state"], asked["id"], asked["text"]) == ("paused", task["id"], "Paused for Water plants")
    await finish(world, task)
    session, asked = await now(world)
    assert (session["state"], asked["kind"]) == ("playing", "how_long")


# ---------- what can be started ----------

async def test_one_newer_than_our_copy(world):
    world.asana.add("9", "New (5)", due_on=DAY)
    assert (await start(world, "9"))["gid"] == "9"


async def test_a_subtask_added_just_now(world):
    await world.plugin.put("3", {"notes": STUDY + "\n- [ ] summary"})
    assert (await start(world, "3", subtask="summary"))["subtask"] == "summary"


@pytest.mark.parametrize("gid, subtask", [("404", None), ("4", None), ("3", "study (30)")])
async def test_what_cannot_be_started(world, gid, subtask):
    q = await start_in_app(world)
    world.asana.tasks["4"].update(completed=True, completed_at="2026-12-12T17:00:00Z")
    await world.sync()
    assert (await start(world, gid, 409, subtask=subtask))["code"] == "not_started"
    assert (await doing(world))["id"] == q["id"]


async def test_too_long_ago(world):
    assert (await start(world, "4", 409, at=world.clock.now - timedelta(hours=5)))["code"] == "not_started"


@pytest.mark.parametrize("fields", [{"id": "1"}, {"gid": None}, {"gid": "x"}, {"gid": 2}, {"subtask": ""}, {"subtask": 5},
                                    {"started_at": None}, {"started_at": "2026-12-12T15:00:00"}, {"block_minutes": 30}])
async def test_bad_starts(world, fields):
    assert (await start(world, status=400, **fields))["code"] == "bad_field"
    assert await running(world) == []


@pytest.mark.parametrize("fields", [{"option": "going"}, {"option": "running"}, {"option": None}, {"answer_id": "1"},
                                    {"answered_at": "today"}, {"task_gid": "4"}])
async def test_bad_finishes(world, fields):
    task = await start(world)
    assert (await finish(world, task, status=400, **fields))["code"] == "bad_field"
    assert await doing(world) == task


@pytest.mark.parametrize("body", [{}, {"data": None}, {"data": []}, {"data": {}, "options": {}}])
async def test_bad_bodies(world, body):
    for r in (await world.plugin.http.post("/doing", json=body), await world.plugin.http.put(f"/doing/{uuid4()}", json=body)):
        assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field")


async def test_only_what_you_are_doing_can_be_answered(world):
    """Its key opens no other question: not a nudge, and not a shower."""
    asked = await nudge(world, "Gym")
    shower = await world.phone.answer(await world.phone.answer(asked, "not_this"), "shower")
    for id in (asked["id"], shower["id"], str(uuid4())):
        for option in ("completed", "stop"):
            assert (await finish(world, id, option, 409))["code"] == "not_doing"
    assert (await finish(world, "x", status=400))["code"] == "bad_field"
    assert await running(world) == [("Shower",)]


async def test_only_with_the_plugins_key(world):
    for part in ("app", "watcher", "updater"):
        http = world.http[part]
        for r in (await http.get("/asana/doing"), await http.post("/asana/doing", json={}),
                  await http.put(f"/asana/doing/{uuid4()}", json={})):
            assert r.status_code == 403
