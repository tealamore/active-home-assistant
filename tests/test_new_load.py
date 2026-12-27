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
from tests.test_plugin_calls import PluginClient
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
    await conn.execute("INSERT INTO workflows (kind, state, data, started_at, updated_at) VALUES"
                       " ('laundry', 'put_away', '{\"seq\": 5}', %s, %s)", (NOON - timedelta(hours=3), NOON - timedelta(hours=1)))
    assert await db.migrate(conn) == ["032_free_washer.sql"]
    async with live_world(conn, add_tasks, start=NOON, firebase=StubFirebase()) as w:
        w.phone = Phone(w)
        await put(w, "nudges", 0)
        await with_task(w)
        assert (await start(w))["started"] and len(await activity(w)) == 2
        await w.tick(minutes=1)
        await finish(w, "put away (10)")   # and it can be put away from your list
        assert [x["text"] for x in await activity(w)] == ["Washing"]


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

LAUNDRY = "Subtasks:\n- [ ] switch (5)\n- [ ] put away (10)"


async def with_task(world, name="laundry (60)", notes=LAUNDRY) -> None:
    world.asana.add("8", name, notes, due_on=DAY)
    await world.sync()


async def finish(world, what: str | None, how="app") -> str:
    """Complete a subtask, or the whole task, in Nudge, in Obsidian or in Asana itself."""
    task, id = world.asana.tasks["8"], str(uuid4())
    notes = task["notes"].replace(f"[ ] {what}", f"[x] {what}")
    assert what is None or notes != task["notes"]
    if how == "app":
        r = await complete(world, task_gid="8", subtask=what, id=id)
        assert r.json()["status"] == "completed"
    elif how == "obsidian":
        plugin = PluginClient(world.port, world.http["plugin"].headers["Authorization"].removeprefix("Bearer "))
        r = await plugin.put("8", {"notes": notes} if what else {"completed": True})
        assert r.status_code == 200, r.text
        await plugin.http.aclose()
    else:
        task.update({"notes": notes} if what else {"completed": True, "completed_at": world.clock.now.isoformat()},
                    modified_at=world.clock.now.isoformat())
        await world.sync()
    return id


HOW = ["app", "obsidian", "asana"]


@pytest.mark.parametrize("how", HOW)
async def test_you_marked_it_on_your_list_and_the_next_load_starts(world, how):
    """What happened: the old load was put away, that was completed as a subtask of laundry, and Start laundry still
    refused, with "Waiting to be put away" under Running now."""
    await with_task(world)
    await in_state(world, "put_away")
    await world.tick(minutes=20)
    await finish(world, "put away (10)", how)
    assert await activity(world) == []
    new = await start(world)
    assert new["started"] and [w["text"] for w in await activity(world)] == ["Washing"]
    await world.tick(minutes=2)
    assert texts(await listed(world)) == ["Washer's done."] and len(await activity(world)) == 1


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("state", ["dry_done", "put_away_due"])
async def test_putting_it_away_answers_its_question(world, state, how):
    await with_task(world)
    await in_state(world, state)
    await world.tick(minutes=1)
    await finish(world, "put away (10)", how)
    assert await activity(world) == [] and await listed(world) == []
    await world.tick(hours=3)
    assert await activity(world) == [] and await listed(world) == []


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("state", ["washing", "wash_done"])
async def test_switching_it(world, monkeypatch, state, how):
    """The same as Moved to dryer, also if you were quicker than the washer's timer."""
    monkeypatch.setitem(world.parts.engine.overrides, "dry_minutes", 40)
    await with_task(world)
    await in_state(world, state)
    await world.tick(minutes=1)
    await finish(world, "switch (5)", how)
    (load,) = await activity(world)
    assert (load["text"], load["due_at"]) == ("Drying", at(world, 40)) and await listed(world) == []
    assert (await start(world))["started"]   # and the washer is free
    steps = [name for (name,) in await rows(world, "SELECT name FROM crossed_off ORDER BY id")]
    assert steps == ["laundry: started", "switch (5)", "laundry: started"]   # it counts once


async def test_the_dryer_counts_from_when_you_switched_it(world, monkeypatch):
    """Your phone was offline for a while."""
    monkeypatch.setitem(world.parts.engine.overrides, "dry_minutes", 40)
    await with_task(world)
    await in_state(world, "wash_done")
    then = world.clock.now + timedelta(minutes=5)
    await world.tick(minutes=15)
    await complete(world, task_gid="8", subtask="switch (5)", completed_at=then.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert (await activity(world))[0]["due_at"] == at(world, 30)


async def test_two_loads_and_one_list(world):
    """`switch` is about the one in the washer, and `put away` about the one that's dry."""
    await with_task(world, notes="Subtasks:\n- [ ] switch (5)\n- [ ] put away (10)")
    await in_state(world, "put_away")
    await start(world)
    await world.tick(minutes=2)
    await world.tick(seconds=1)
    await finish(world, "switch (5)")
    assert [w["text"].split(" (")[0] for w in await activity(world)] == [AWAY, "Drying"]
    await finish(world, "put away (10)")
    assert [w["text"] for w in await activity(world)] == ["Drying"]


@pytest.mark.parametrize("what,state", [("put away (10)", "put_away"), ("put away (10)", "put_away_due"), ("put away (10)", "dry_done"),
                                        ("switch (5)", "washing"), ("switch (5)", "wash_done")])
async def test_undoing_that(world, what, state):
    await with_task(world)
    before, asked = await in_state(world, state), texts(await listed(world))
    await world.tick(seconds=1)
    id = await finish(world, what)
    assert await activity(world) != [before]
    await world.tick(seconds=20)
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    (load,) = await activity(world)
    assert load == {**before, "question_id": load["question_id"]} and (load["question_id"] is None) == (asked == [])
    assert texts(await listed(world)) == [f"Reminder: {text}" for text in asked]
    await world.tick(hours=2)
    assert len(await activity(world)) == 1 and len(await listed(world)) == 1   # and it goes on from there


async def tap(world, option: str) -> None:
    """A button of the reminder that has it."""
    (q,) = [q for q in await listed(world) if option in ids(q)]
    await world.phone.answer(q, option)


async def slower(world, monkeypatch) -> None:
    for key in ("wash_minutes", "dry_minutes"):
        monkeypatch.setitem(world.parts.engine.overrides, key, 45)


@pytest.mark.parametrize("how", HOW)
async def test_saying_it_twice_doesnt_move_the_next_load(world, monkeypatch, how):
    """Moved to dryer, the next load in, and only then `switch` ticked for the first one. Or you were quicker than the
    washer with the second: it can't tell, so it asks."""
    await slower(world, monkeypatch)
    await with_task(world)
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "dryer")
    await start(world)
    await world.tick(minutes=3)
    await finish(world, "switch (5)", how)
    assert [w["text"].split(" (")[0] for w in await activity(world)] == ["Drying", "Washing"]
    (q,) = await listed(world)
    assert (q["text"].split("?")[0], ids(q)) == ("Is the washer done already", ["dryer", "hang"])
    if how == "app":   # it was about the first
        await dismiss(world, q)
        await world.tick(minutes=1)
        assert await listed(world) == []   # asked once
        await world.tick(minutes=41)
        assert "Washer's done." in " ".join(texts(await listed(world)))
    else:
        await world.phone.answer(q, "dryer")
        assert [w["text"].split(" (")[0] for w in await activity(world)] == ["Drying", "Drying"]


async def test_switching_the_next_load_once_its_done(world, monkeypatch):
    """Then it's clear which one you mean, though you used the button for the first."""
    await slower(world, monkeypatch)
    await with_task(world)
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "dryer")
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "put_away")
    await world.tick(minutes=1)
    await finish(world, "switch (5)")
    assert [w["text"] for w in await activity(world)] == ["Drying"] and await listed(world) == []


async def test_putting_one_away_twice(world, monkeypatch):
    """All put away with the button, and then ticked. The other one waits too, and that isn't lost."""
    await slower(world, monkeypatch)
    await with_task(world)
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "hang")
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "hang")
    first, second = await activity(world)
    await world.phone.answer(await ask(world, first), "put_away")
    await world.tick(minutes=1)
    await finish(world, "put away (10)")
    assert [w["id"] for w in await activity(world)] == [second["id"]]
    (q,) = await listed(world)
    assert (q["text"], ids(q)) == ("Is the laundry put away?", ["put_away"])


@pytest.mark.parametrize("how", ["app", "asana"])
async def test_a_tick_from_before_it_was_dry(world, monkeypatch, how):
    """Load one put away while load two was drying, but it hears that only once two is dry."""
    await slower(world, monkeypatch)
    await with_task(world)
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "hang")
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "dryer")
    await world.tick(minutes=40)
    then = world.clock.now
    await world.tick(minutes=10)
    if how == "app":   # your phone had no signal
        await complete(world, task_gid="8", subtask="put away (10)", completed_at=then.strftime("%Y-%m-%dT%H:%M:%SZ"))
    else:
        world.asana.tasks["8"].update(notes=LAUNDRY.replace("[ ] put", "[x] put"), modified_at=then.isoformat())
        await world.sync()
    assert [w["text"] for w in await activity(world)] == ["Dryer's done."]
    await world.tick(minutes=1)
    assert len(await activity(world)) == 1


@pytest.mark.parametrize("how", HOW)
async def test_putting_it_away_while_its_drying(world, monkeypatch, how):
    """It could be about a load it doesn't know of, or the dryer was quicker. So it asks, and clears nothing itself."""
    await slower(world, monkeypatch)
    await with_task(world)
    await start(world)
    await world.tick(minutes=45)
    await tap(world, "dryer")
    (before,) = await activity(world)
    await world.tick(minutes=30)
    await finish(world, "put away (10)", how)
    (q,) = await listed(world)
    assert (q["text"], ids(q)) == ("Is the dryer done already?", ["out", "put_away"])
    assert await activity(world) == [{**before, "question_id": q["id"]}]
    await world.phone.answer(q, "put_away")
    assert await activity(world) == []


async def test_both_at_once(world):
    """Ticked one after the other in Obsidian or Asana, which are noticed together."""
    await with_task(world)
    await in_state(world, "wash_done")
    await world.tick(seconds=1)
    world.asana.tasks["8"].update(notes=LAUNDRY.replace("[ ]", "[x]"), modified_at=world.clock.now.isoformat())
    await world.sync()
    assert [w["text"] for w in await activity(world)] == ["Drying"]
    assert texts(await listed(world)) == ["Is the dryer done already?"]


@pytest.mark.parametrize("first", ["first", "second"])
async def test_undoing_two_switches(world, first):
    """Only the last load can go back into the washer: the first made way for it."""
    await with_task(world, notes="Subtasks:\n- [ ] switch (5x2)")
    await start(world)
    await world.tick(minutes=2)
    done = [await finish(world, "switch (5x2)")]
    await start(world)
    await world.tick(seconds=30)
    done.append(await finish(world, "switch (5)"))
    await world.tick(seconds=1)
    assert len(await activity(world)) == 2
    for id in done if first == "first" else reversed(done):
        await world.phone.http.delete(f"/v1/completions/{id}")
    for _ in range(3):
        for call in ("activity", "current", "tasks", "questions?status=open"):
            assert (await world.phone.http.get(f"/v1/{call}")).status_code == 200
        await world.tick(seconds=20)
    shown = [w["text"].split(" (")[0] for w in await activity(world)]
    assert sum(t.startswith("Wash") for t in shown) <= 1 and len(shown) == 2
    again = await start(world)   # and it's about the one in the washer
    assert not again["started"] and again["workflow"]["text"].startswith("Wash")


async def test_undoing_it_after_the_next_step(world):
    """The next load is in the washer, so this one can't be back in there. Nor if you've said more about it since."""
    await with_task(world)
    await in_state(world, "wash_done")
    await world.tick(seconds=1)
    id = await finish(world, "switch (5)")
    await start(world)
    await world.phone.http.delete(f"/v1/completions/{id}")
    assert [w["text"].split(" (")[0] for w in await activity(world)] == ["Drying", "Washing"]


async def test_unticking_it_much_later(world):
    await with_task(world)
    await in_state(world, "put_away")
    await world.tick(minutes=1)
    await finish(world, "put away (10)", "asana")
    assert await activity(world) == []
    await world.tick(minutes=31)
    world.asana.tasks["8"]["notes"] = LAUNDRY
    await world.sync()
    assert await activity(world) == []


@pytest.mark.parametrize("how", HOW)
@pytest.mark.parametrize("state,left", [("washing", 1), ("wash_done", 1), ("drying", 1), ("dry_done", 1), ("put_away", 0), ("put_away_due", 0)])
async def test_completing_laundry_itself(world, state, left, how):
    """Only what's left to put away is over then. It could still be in a machine otherwise."""
    await with_task(world, notes="")
    before = await in_state(world, state)
    await world.tick(seconds=1)
    await finish(world, None, how)
    assert await activity(world) == [before] * left


@pytest.mark.parametrize("name", ["Put away laundry (10)", "PUT AWAY LAUNDRY", "Put clothes away (10)", "put away the towels (5)",
                                  "Put away wash (10)", "Fold and put away laundry"])
async def test_a_task_of_its_own(world, name):
    await with_task(world, name, "")
    await in_state(world, "put_away")
    await world.tick(seconds=1)
    await finish(world, None)
    assert await activity(world) == []


async def test_hanging_it(world):
    await with_task(world, "Clothes", "Subtasks:\n- [ ] laundry: hang up to dry (10)")
    await in_state(world, "wash_done")
    await world.tick(seconds=1)
    await finish(world, "laundry: hang up to dry (10)")
    assert [w["text"] for w in await activity(world)] == [AWAY]


@pytest.mark.parametrize("name,what,state", [
    ("laundry (60)", "put away (10)", "washing"), ("laundry (60)", "put away (10)", "wash_done"),
    ("laundry (60)", "switch (5)", "drying"), ("laundry (60)", "switch (5)", "dry_done"), ("laundry (60)", "switch (5)", "put_away"),
    ("laundry (60)", "fold (10)", "put_away"), ("laundry (60)", "buy soap (5)", "put_away"),
    ("dishes (10)", "put away (10)", "put_away"), ("Lego (30)", "put away (10)", "put_away"), ("Study (30)", "switch (5)", "wash_done"),
    ("Buy sheets (10)", None, "put_away"), ("Put away dishes (10)", None, "put_away"),
    # It's only about laundry.
    ("Buy laundry detergent (5)", None, "put_away"), ("Clean laundry room (20)", None, "put_away"),
    ("Fix laundry door (5)", None, "put_away"), ("wash clothes (30)", None, "put_away"),
    ("Give away old clothes (20)", None, "dry_done"), ("Throw away towels (5)", None, "dry_done"),
    ("Clean laundry room (20)", "put away (5)", "put_away"), ("laundry (60)", "clean dryer lint (5)", "wash_done"),
    ("laundry (60)", "buy dryer sheets (5)", "wash_done"), ("laundry (60)", "move shoes (5)", "wash_done"),
    ("laundry (60)", "hang pictures (5)", "wash_done"), ("laundry (60)", "put away soap (2)", "put_away")])
async def test_what_doesnt_move_it(world, name, what, state):
    await with_task(world, name, f"Subtasks:\n- [ ] {what}" if what else "")
    before = await in_state(world, state)
    await world.tick(seconds=1)
    await finish(world, what)
    await world.tick(seconds=31)
    assert await activity(world) == [before]


async def test_one_you_put_away_before_this_load(world):
    await with_task(world)
    await complete(world, task_gid="8", subtask="put away (10)")
    await world.tick(minutes=1)
    await in_state(world, "put_away")
    await world.tick(minutes=1)
    assert len(await activity(world)) == 1


async def test_two_tasks_that_say_it_at_once(world):
    await with_task(world)
    world.asana.add("9", "Put away laundry (10)", due_on=DAY)
    await world.sync()
    await in_state(world, "put_away")
    await world.tick(seconds=1)
    moment = world.clock.now.isoformat()
    world.asana.tasks["8"].update(notes=LAUNDRY.replace("[ ] put", "[x] put"), modified_at=moment)
    world.asana.tasks["9"].update(completed=True, completed_at=moment, modified_at=moment)
    await world.sync()
    assert await activity(world) == []


@pytest.mark.parametrize("already", [False, True])
async def test_its_running_on_switch(world, already):
    """Tapped on the nudge. It's the dryer that runs then, not another load. Also if you'd tapped Moved to dryer."""
    await with_task(world)
    await in_state(world, "wash_done")
    r = await world.phone.http.post("/v1/starts", json={"id": str(uuid4()), "task_gid": "8", "subtask": "switch (5)", "block_minutes": None,
                                                        "started_at": world.clock.now.isoformat()})
    if already:
        await tap(world, "dryer")
    await world.phone.answer(r.json()["question"], "running")
    assert [w["text"] for w in await activity(world)] == ["Drying"]
