"""A new load while the last one isn't put away yet, and saying how far a load is without waiting for its reminder.
Over real HTTP."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from assistant import db
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete, listing
from tests.test_dismiss import dismiss, to_step
from tests.test_new_day import put
from tests.test_questions import Phone, add_tasks, check_shape, ids, rows
from tests.test_reminders import NOON, activity, connect, start, texts
from tests.test_reminders import listed as all_listed
from tests.test_sessions import KINDS, at

DAY = "2026-12-12"
AWAY = "Waiting to be put away"


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """Saturday noon. The washer and the dryer take 2 minutes each."""
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, add_tasks, start=NOON, firebase=google) as w:
        w.phone, w.sent = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "nudges", 0)
        yield w


async def listed(world) -> list[dict]:
    """What it asks about the laundry."""
    return [q for q in await all_listed(world) if q["kind"] == "workflow"]


async def ask(world, load: dict, status=200) -> dict | None:
    """Tap Update beside a load."""
    r = await world.phone.http.post(f"/v1/workflows/{load['id']}/ask")
    assert r.status_code == status, r.text
    return check_shape(r.json()["question"]) if status == 200 else None


async def in_state(world, state: str) -> dict:
    """A load that has got this far."""
    if state in ("wash_done", "dry_done", "put_away_due"):
        await to_step(world, state)
    elif state == "washing":
        await start(world)
    else:
        q = await to_step(world, {"drying": "wash_done", "put_away": "dry_done"}[state])
        await world.phone.answer(q, ids(q)[0])
    (load,) = await activity(world)
    return load


# ---------- a new load ----------

async def test_a_new_load_while_the_last_one_waits_to_be_put_away(world):
    """What went wrong: "Got them out" on the old load, then Start laundry for the next one."""
    q = await to_step(world, "dry_done")
    await world.phone.answer(q, "out")
    (old,) = await activity(world)
    assert (old["text"], old["due_at"], old["question_id"]) == (AWAY, at(world, 120), None)
    await world.tick(minutes=40)
    new = await start(world)
    assert new["started"] and new["workflow"]["id"] != old["id"]
    first, second = await activity(world)
    assert (first["id"], first["text"]) == (old["id"], f"{AWAY} (started at 12:00 PM)")
    assert (second["id"], second["text"]) == (new["workflow"]["id"], "Washing (started at 12:44 PM)")

    await world.tick(minutes=2)   # each goes on by itself
    (washed,) = await listed(world)
    assert washed["text"] == "Washer's done. That's the load you started at 12:44 PM."
    await world.phone.answer(washed, "hang")
    await world.tick(minutes=78)
    (due,) = await listed(world)
    assert due["text"] == "Time to put the laundry away. That's the load you started at 12:00 PM."
    await world.phone.answer(due, "put_away")
    (left,) = await activity(world)   # and with only one, it needs no telling apart
    assert (left["id"], left["text"]) == (second["id"], AWAY)


@pytest.mark.parametrize("state", ["drying", "dry_done", "put_away", "put_away_due"])
async def test_the_washer_is_free(world, state):
    old = await in_state(world, state)
    assert (await start(world))["started"]
    assert [w["id"] for w in await activity(world)][0] == old["id"] and len(await activity(world)) == 2
    assert not (await start(world))["started"]   # now it isn't


async def test_two_loads_that_ask_at_once(world):
    """An answer is for its own load, and one reminder doesn't take the other's place."""
    await to_step(world, "dry_done")
    await start(world)
    await world.tick(minutes=2)
    washed, dried = sorted(await listed(world), key=lambda q: q["text"], reverse=True)
    assert (ids(washed), ids(dried)) == (["dryer", "hang", "snooze"], ["out", "put_away", "snooze"])
    await world.phone.answer(washed, "dryer")
    assert [q["id"] for q in await listed(world)] == [dried["id"]]
    await world.phone.answer(dried, "put_away")
    (load,) = await activity(world)
    assert load["text"] == "Drying"


async def test_starting_twice_at_once(world):
    await in_state(world, "put_away")
    replies = await asyncio.gather(*(start(world) for _ in range(5)))
    assert sum(r["started"] for r in replies) == 1 and len({r["workflow"]["id"] for r in replies}) == 1
    assert len(await activity(world)) == 2 and await listed(world) == []   # a second tap asks nothing


async def test_the_washer_isnt_free_as_far_as_it_knows(world, monkeypatch):
    """You start a load, so the last one must be out of the washer. It asks where that went."""
    monkeypatch.setitem(world.parts.engine.overrides, "wash_minutes", 45)
    old = (await start(world))["workflow"]
    await world.tick(minutes=5)
    again = await start(world)
    assert not again["started"] and again["workflow"]["id"] == old["id"]
    (q,) = await listed(world)
    assert (q["id"], q["text"], ids(q)) == (again["workflow"]["question_id"], "Is the washer done already?", ["dryer", "hang"])
    await world.phone.answer(q, "dryer")
    assert (await start(world))["started"]
    assert [w["text"].split(" (")[0] for w in await activity(world)] == ["Drying", "Washing"]


async def test_the_washer_is_done_and_you_dismissed_that(world):
    q = await to_step(world, "wash_done")
    await dismiss(world, q)
    await world.tick(minutes=10)
    again = await start(world)
    (q,) = await listed(world)
    assert not again["started"] and (q["id"], q["text"]) == (again["workflow"]["question_id"], "Washer's done.")
    await world.phone.answer(q, "hang")
    assert (await start(world))["started"]


async def test_starting_it_from_your_list(world):
    """Start beside Laundry, and then "It's running"."""
    async def can():
        return {t["name"]: t["can_start"] for t in (await listing(world))["tasks"]}["Laundry"]
    assert await can()
    await in_state(world, "washing")
    assert not await can()
    await world.tick(minutes=2)
    (q,) = await listed(world)
    assert not await can()
    await world.phone.answer(q, "hang")
    assert await can()
    r = await world.phone.http.post("/v1/starts", json={"id": str(uuid4()), "task_gid": "1", "subtask": None, "block_minutes": None,
                                                        "started_at": world.clock.now.isoformat()})
    await world.phone.answer(r.json()["question"], "running")
    assert [w["text"].split(" (")[0] for w in await activity(world)] == [AWAY, "Washing"]


async def test_a_load_from_before_the_update(conn):
    """Yours is waiting to be put away when this version comes."""
    await conn.execute("DROP INDEX workflows_one_in_the_machine")
    await conn.execute("CREATE UNIQUE INDEX workflows_one_open ON workflows (kind) WHERE closed_at IS NULL")
    await conn.execute("DELETE FROM schema_migrations WHERE name = '032_free_washer.sql'")
    await conn.execute("INSERT INTO workflows (kind, state, data) VALUES ('laundry', 'put_away', '{\"seq\": 5}')")
    assert await db.migrate(conn) == ["032_free_washer.sql"]
    async with live_world(conn, add_tasks, start=NOON, firebase=StubFirebase()) as w:
        w.phone = Phone(w)
        assert (await start(w))["started"] and len(await activity(w)) == 2


# ---------- without waiting for the reminder ----------

EARLY = {"washing": ("Is the washer done already?", ["dryer", "hang"]), "wash_done": ("Washer's done.", ["dryer", "hang", "snooze"]),
         "drying": ("Is the dryer done already?", ["out", "put_away"]), "dry_done": ("Dryer's done.", ["out", "put_away", "snooze"]),
         "put_away": ("Is the laundry put away?", ["put_away"]),
         "put_away_due": ("Time to put the laundry away.", ["put_away", "snooze", "not_today"])}


@pytest.mark.parametrize("state", EARLY)
async def test_saying_how_far_it_is(world, state):
    load = await in_state(world, state)
    q = await ask(world, load)
    assert (q["text"], ids(q)) == EARLY[state]
    assert (await ask(world, load))["id"] == q["id"] and len(await listed(world)) == 1   # one question, however often you tap
    moved = {"dryer": "Drying", "out": AWAY, "put_away": None}[ids(q)[0]]
    await world.phone.answer(q, ids(q)[0])
    assert [w["text"] for w in await activity(world)] == ([moved] if moved else []) and await listed(world) == []
    await world.tick(hours=1, minutes=50)   # what was planned for the step before doesn't count any more
    assert len(await activity(world)) == (1 if moved else 0) and "Washer's done." not in texts(await listed(world))


async def test_putting_it_away_right_from_the_dryer(world):
    await world.phone.answer(await to_step(world, "dry_done"), "put_away")
    assert await activity(world) == [] and (await start(world))["started"]


@pytest.mark.parametrize("state", ["washing", "drying", "put_away"])
@pytest.mark.parametrize("how", ["dismissed", "left alone"])
async def test_a_question_you_dont_answer_changes_nothing(world, monkeypatch, state, how):
    monkeypatch.setitem(world.parts.engine.overrides, {"washing": "wash_minutes", "drying": "dry_minutes"}.get(state, "x"), 45)
    before = await in_state(world, state)
    q, done = await ask(world, before), await rows(world, "SELECT count(*) FROM crossed_off")
    if how == "dismissed":
        await dismiss(world, q)
    else:
        await world.tick(minutes=10)
        assert await listed(world) == []
    assert await activity(world) == [before]
    assert await rows(world, "SELECT count(*) FROM crossed_off") == done
    if how == "left alone":   # but it was still on your screen
        await world.phone.answer(q, ids(q)[0])
        assert before not in await activity(world)


async def test_its_time_comes_while_it_asks(world):
    load = await in_state(world, "washing")
    early = await ask(world, load)
    await world.tick(minutes=2)
    (q,) = await listed(world)
    assert q["text"] == "Washer's done." and (await world.phone.get(early["id"]))["status"] != "open"


async def test_a_load_that_isnt_there(world):
    load = await in_state(world, "put_away")
    await world.phone.answer(await ask(world, load), "put_away")
    for id in (load["id"], 999, 2 ** 70):
        await ask(world, {"id": id}, status=404)
    for part in ("watcher", "plugin"):
        assert (await world.http[part].post(f"/v1/workflows/{load['id']}/ask")).status_code == 403


# ---------- a task on your list that says so ----------

async def with_task(world, name="Put away laundry (10)", notes="") -> None:
    world.asana.add("8", name, notes, due_on=DAY)
    await world.sync()


async def test_you_marked_it_on_your_list_and_the_next_load_starts(world):
    """What happened: the old load was put away, that was completed as a task, and Start laundry still refused."""
    await with_task(world)
    await in_state(world, "put_away")
    await complete(world, task_gid="8")
    assert await activity(world) == []   # nothing "waiting to be put away"
    new = await start(world)
    assert new["started"] and [w["id"] for w in await activity(world)] == [new["workflow"]["id"]]
    await world.tick(seconds=31)
    await world.tick(seconds=89)
    assert texts(await listed(world)) == ["Washer's done."] and len(await activity(world)) == 1


@pytest.mark.parametrize("name", ["Put clothes away (10)", "put away the towels (5)", "Put away wash (10)", "Fold and put away laundry"])
async def test_other_words_for_it(world, name):
    await with_task(world, name)
    await in_state(world, "put_away")
    await complete(world, task_gid="8")
    assert await activity(world) == []


@pytest.mark.parametrize("state", ["dry_done", "put_away", "put_away_due"])
async def test_completing_put_away_laundry(world, state):
    await with_task(world)
    await in_state(world, state)
    assert (await complete(world, task_gid="8")).json()["status"] == "completed"
    assert await activity(world) == []   # right away
    await world.tick(seconds=31)
    assert await activity(world) == [] and await listed(world) == []
    await world.tick(hours=3)
    assert not any("laundry" in t for t in texts(await listed(world)))


async def test_undoing_that(world):
    await with_task(world)
    load, id = await in_state(world, "put_away"), str(uuid4())
    await complete(world, task_gid="8", id=id)
    await world.tick(seconds=20)
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    await world.tick(minutes=1)
    assert await activity(world) == [load]


async def test_a_subtask_that_says_so(world):
    await with_task(world, "Clothes", "Subtasks:\n- [ ] laundry: put away (10)")
    await in_state(world, "put_away")
    await complete(world, task_gid="8", subtask="laundry: put away (10)")
    assert await activity(world) == []


async def test_completing_it_in_asana(world):
    await with_task(world)
    await in_state(world, "put_away")
    await world.tick(minutes=5)
    world.asana.tasks["8"].update(completed=True, completed_at=world.clock.now.isoformat())
    await world.sync()
    assert await activity(world) == []


@pytest.mark.parametrize("name,state", [("Put away laundry (10)", "washing"), ("Put away laundry (10)", "wash_done"),
                                        ("Put away laundry (10)", "drying"), ("Fold laundry (10)", "put_away"), ("Laundry (10)", "put_away"),
                                        ("Put away dishes (10)", "put_away"), ("Buy sheets (10)", "put_away")])
async def test_what_doesnt_say_so(world, name, state):
    """It's in a machine, or you did something else."""
    await with_task(world, name)
    load = await in_state(world, state)
    await complete(world, task_gid="8")
    await world.tick(seconds=31)
    assert [w["id"] for w in await activity(world)] == [load["id"]]


async def test_one_you_put_away_before_this_load(world):
    await with_task(world)
    await complete(world, task_gid="8", completed_at=(world.clock.now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    await in_state(world, "put_away")
    await world.tick(minutes=1)
    assert len(await activity(world)) == 1
