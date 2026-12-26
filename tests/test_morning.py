"""The 11 AM question: adding up the day, moving tasks, and undoing what the start of the day did."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from assistant import morning
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete, connect
from tests.test_new_day import put
from tests.test_questions import Phone, ids, nudge, rows

CHI = ZoneInfo("America/Chicago")
SAT, SUN, MON = "2026-12-12", "2026-12-13", "2026-12-14"
TEN = datetime(2026, 12, 13, 16, 0, tzinfo=timezone.utc)   # Sunday 10:00 in Chicago


def add_tasks(asana):
    asana.add("1", "Research (120)", "Subtasks:\n" + "\n".join(f"- [ ] part {n} (30x2)" for n in "abcd"), due_on=SUN)
    asana.add("2", "Gym (90)", due_on=SUN)
    asana.add("3", "Garage (240)", due_on=SUN)
    asana.add("4", "Paint (200)", due_on=SUN)
    asana.add("5", "No estimate", due_on=SUN)
    asana.add("6", "Tomorrow (300)", due_on=MON)


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    google.pushes.clear()
    google.good = ""
    async with live_world(conn, add_tasks, start=TEN, firebase=google) as w:
        w.phone = Phone(w)
        await connect(w)
        await put(w, "nudges_a_day", 0)
        yield w


async def eleven(world, hours=1, **more):
    await world.tick(hours=hours, **more)
    return await world.phone.current()


async def answer(world, q, option, **fields):
    return await world.phone.answer(q, option, **fields)


def names(q):
    return [t["name"] for t in q["tasks"]]


# ---------- the total ----------

async def test_over_ten_hours_asks_once_at_eleven(world):
    assert await eleven(world, 0, minutes=59) is None
    q = await eleven(world, 0, minutes=1)
    assert (q["kind"], q["alert"], q["text"]) == ("morning", "normal", "Today adds up to 10 h 50 min. Move Gym to tomorrow?")
    assert names(q) == ["Gym"] and ids(q) == ["move", "keep"] and q["changes"] == []
    assert q["tasks"][0]["pick"] == {"label": "Gym", "minutes": 90, "subtask": None, "block_minutes": None}
    assert [p["data"] for p in world.firebase.pushes] == [{"type": "question", "id": q["id"]}]
    await answer(world, q, "keep")
    assert await eleven(world, 2) is None


async def test_ten_hours_exactly_is_fine(world):
    world.asana.tasks["2"]["name"] = "Gym (40)"
    assert await eleven(world) is None


async def test_only_the_time_left_counts(world):
    """50 minutes over, and an hour of Research is done."""
    await complete(world, task_gid="1", subtask="part a (30x2)")
    await complete(world, task_gid="1", subtask="part a (30)")
    assert await eleven(world) is None


async def test_what_is_done_does_not_count(world):
    await complete(world, task_gid="2")
    assert await eleven(world) is None


async def test_research_counts_as_120_not_240_and_filed_tasks_not_again(world):
    world.asana.add("7", "Grant (300)", "Category: research", due_on=SUN)
    q = await eleven(world)
    assert q["text"].startswith("Today adds up to 10 h 50 min.")


async def test_a_task_without_its_own_estimate_counts_its_open_subtasks(world):
    world.asana.tasks["5"]["notes"] = "Subtasks:\n- [ ] a (10x3)\n- [x] b (60)\n- [ ] c"
    q = await eleven(world)
    assert q["text"].startswith("Today adds up to 11 h 20 min.")


async def test_it_reads_asana_first(world):
    """You planned the day in Asana at 10:59."""
    await eleven(world, 0, minutes=59)
    world.asana.tasks["3"]["due_on"] = MON
    assert await eleven(world, 0, minutes=1) is None


async def test_when_the_pc_was_off_at_eleven(world):
    assert (await eleven(world, 4, minutes=59))["kind"] == "morning"


async def test_not_after_three(world):
    assert await eleven(world, 5) is None
    assert (await world.tick(days=1)) == 0


async def test_not_in_quiet_hours_or_a_rest(world):
    await put(world, "rest_until", (TEN + timedelta(hours=3)).isoformat())
    assert await eleven(world, 2) is None
    assert (await eleven(world, 1))["kind"] == "morning"


async def test_no_phone_no_question_but_it_comes_once_there_is_one(world):
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM phone")
    assert await eleven(world) is None
    await connect(world)
    assert (await eleven(world, 1))["kind"] == "morning"


async def test_gone_at_midnight(world):
    q = await eleven(world)
    assert q["expires_at"] == "2026-12-14T06:00:00Z"
    await world.tick(hours=13)
    assert await world.phone.current() is None
    await answer(world, q, "move", status="ignored", task_gids=["2"])
    assert world.asana.writes == []


async def test_a_nudge_and_the_morning_question_do_not_replace_each_other(world):
    q = await eleven(world)
    world.clock.advance(minutes=1)
    n = await nudge(world, "Gym")
    assert (await world.phone.current())["id"] == n["id"]   # the newest first
    await answer(world, n, "snooze")
    assert (await world.phone.current())["id"] == q["id"]


# ---------- which to move ----------

def task(name, left, blocked=False, bump_ok=True, late=False):
    day = date(2026, 12, 13)
    return {"name": name, "left": left, "blocked": blocked, "bump_ok": bump_ok, "due_on": day,
            "first_due_on": day - timedelta(days=1) if late else None}


@pytest.mark.parametrize("tasks,over,expected", [
    ([task("a", 30), task("b", 60), task("c", 120)], 50, ["b"]),                 # one is enough: the shortest that is
    ([task("a", 30), task("b", 60), task("c", 120)], 170, ["c", "b"]),           # the fewest
    ([task("a", 30), task("b", 60), task("c", 120)], 130, ["c", "a"]),
    ([task("a", 30, blocked=True), task("b", 60)], 50, ["a", "b"]),              # blocked ones first
    ([task("a", 90, late=True), task("b", 90, bump_ok=False), task("c", 95)], 50, ["c"]),
    ([task("a", 90, late=True)], 50, []), ([task("a", 40)], 50, []), ([], 1, []), ([task("a", 0)], 1, []),
])
def test_to_move(tasks, over, expected):
    assert [t["name"] for t in morning.to_move(tasks, over)] == expected


async def test_when_nothing_can_move(world):
    for gid in "1234":
        world.asana.tasks[gid]["notes"] += "\nBump: no"
    q = await eleven(world)
    assert q["text"] == "Today adds up to 10 h 50 min. What can wait?" and q["tasks"] == []


# ---------- moving ----------

async def test_moving_what_it_suggested(world):
    world.asana.tasks["2"]["due_at"] = "2026-12-13T23:30:00+00:00"
    q = await eleven(world)
    after = await answer(world, q, "move", task_gids=["2"])
    assert world.asana.writes == [("2", {"due_at": "2026-12-14T23:30:00+00:00"})]
    assert (after["kind"], after["text"], after["alert"]) == ("morning", "Today adds up to 9 h 20 min.", "silent")
    assert after["id"] != q["id"] and (await world.phone.current())["id"] == after["id"]
    await answer(world, after, "keep")
    assert await world.phone.current() is None


async def test_moving_others_still_too_much(world):
    world.asana.tasks["6"]["due_on"] = SUN   # 950 minutes
    q = await eleven(world)
    after = await answer(world, q, "move", task_gids=["2"])
    assert after["text"] == "Today adds up to 14 h 20 min. Move Tomorrow to tomorrow?"


async def test_the_same_answer_again_moves_nothing_twice(world):
    q, id = await eleven(world), str(uuid4())
    replies = await asyncio.gather(*(world.phone.post(q, "move", answer_id=id, task_gids=["2", "3"]) for _ in range(4)))
    assert {r.status_code for r in replies} == {200} and all(r.json() == replies[0].json() for r in replies)
    assert sorted(gid for gid, _ in world.asana.writes) == ["2", "3"]


async def test_asana_down_while_moving(world):
    """Nothing is lost: the app sends it again on a 503, and it carries on."""
    q, id = await eleven(world), str(uuid4())
    world.asana.status = 503
    r = await world.phone.post(q, "move", answer_id=id, task_gids=["2"])
    assert (r.status_code, r.json()["error"]["code"]) == (503, "asana_down")
    assert (await world.phone.current())["id"] == q["id"]
    world.asana.status = 200
    r = await world.phone.post(q, "move", answer_id=id, task_gids=["2"])
    assert r.json()["status"] == "accepted" and len(world.asana.writes) == 1


async def test_only_todays_open_tasks_can_be_moved(world):
    q = await eleven(world)
    after = await answer(world, q, "move", task_gids=["6", "404", "2"])
    assert [gid for gid, _ in world.asana.writes] == ["2"] and after is not None


async def test_asana_refuses_a_move(world):
    q = await eleven(world)
    del world.asana.tasks["2"]   # deleted a moment ago
    after = await answer(world, q, "move", task_gids=["2"])
    assert after["text"].startswith("Asana refused one of those, so it stayed as it was. Today adds up to")


@pytest.mark.parametrize("option,fields", [
    ("move", {}), ("move", {"task_gids": "2"}), ("move", {"task_gids": [2]}), ("move", {"task_gids": [None]}),
    ("move", {"task_gids": ["2"] * 201}), ("undo", {}), ("undo", {"change_ids": ["x"]}), ("doing", {}),
])
async def test_bad_answers(world, option, fields):
    q = await eleven(world)
    r = await world.phone.post(q, option, **fields)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field")
    assert (await world.phone.current())["id"] == q["id"]


# ---------- with finishing and bumping on ----------

@pytest.fixture
async def monday(world):
    """Sunday was busy: Research was mostly done, the gym wasn't, and it's now Monday 10 AM."""
    await put(world, "new_day", 1)
    for part in ("part a (30x2)", "part a (30)", "part b (30x2)"):
        await complete(world, task_gid="1", subtask=part)
    for gid in "345":
        world.asana.tasks[gid]["due_on"] = None
    await world.tick(hours=14, minutes=1)
    await world.tick(hours=9, minutes=59)
    world.asana.writes.clear()
    return world


async def test_changes_are_listed_quietly(monday):
    q = await eleven(monday)
    assert (q["alert"], q["text"]) == ("silent", "Overnight I finished Research and moved 1 task to today.")
    assert ids(q) == ["move", "undo", "keep"]
    assert [{k: v for k, v in c.items() if k != "id"} for c in q["changes"]] == [
        {"kind": "finished", "task_gid": "1", "name": "Research", "from": SUN, "to": None},
        {"kind": "bumped", "task_gid": "2", "name": "Gym", "from": SUN, "to": MON}]
    assert monday.firebase.pushes[-1]["android"]["priority"] == "NORMAL"


async def test_undo_both(monday):
    q = await eleven(monday)
    after = await answer(monday, q, "undo", change_ids=[c["id"] for c in q["changes"]])
    assert after["changes"] == [] and "undo" not in ids(after)
    assert monday.asana.tasks["1"]["completed"] is False and monday.asana.tasks["2"]["due_on"] == SUN


async def test_undoing_an_unknown_change_does_nothing(monday):
    q = await eleven(monday)
    after = await answer(monday, q, "undo", change_ids=[str(uuid4())])
    assert len(after["changes"]) == 2 and monday.asana.writes == []


async def test_it_waits_for_the_start_of_the_day(world):
    """With Asana down since midnight nothing's been moved, so the total would be wrong."""
    await put(world, "new_day", 1)
    world.asana.status = 503
    await world.tick(hours=14, minutes=1)
    await world.tick(hours=11)
    assert await world.phone.current() is None
    world.asana.status = 200
    await world.tick(minutes=11)
    assert (await world.phone.current())["kind"] == "morning"


async def many_late(world):
    """12 tasks from yesterday, and the question about them."""
    for n in range(10, 22):
        world.asana.add(str(n), f"Old {n} (5)", due_on=SAT)
    await put(world, "new_day", 1)
    q = await eleven(world)
    return q, [t["gid"] for t in q["tasks"]]


async def test_more_than_ten_late_tasks(world):
    q, late = await many_late(world)
    assert q["text"] == "12 tasks are left over. Move them all to today?"
    assert len(late) == 12 and ids(q) == ["bump", "keep"]
    after = await answer(world, q, "bump", task_gids=late)
    assert len(world.asana.writes) == 12
    assert after["text"].startswith("Today adds up to 11 h 50 min.") and len(after["changes"]) == 12


@pytest.mark.parametrize("hours, asks", [(17, True), (22, True), (23, False)])   # quiet from 10:30 PM
async def test_the_pc_comes_on_late_with_more_than_ten(world, hours, asks):
    """Tomorrow it's too late for these, so 3 PM doesn't count."""
    for n in range(10, 22):
        world.asana.add(str(n), f"Old {n} (5)", due_on=SAT)
    await put(world, "new_day", 1)
    await eleven(world, hours=hours - 10)
    q = await world.phone.current()
    assert (q["text"] if q else None) == ("12 tasks are left over. Move them all to today?" if asks else None)


async def test_only_the_late_tasks_you_ticked_move(world):
    q, late = await many_late(world)
    world.asana.add("99", "Turned up since (5)", due_on=SAT)   # not in the question, so not yours to move by it
    after = await answer(world, q, "bump", task_gids=["12", "10", "99", "2", "12345"])
    assert sorted(gid for gid, _ in world.asana.writes) == ["10", "12"]
    assert sorted(c["task_gid"] for c in after["changes"]) == ["10", "12"]
    await world.tick(minutes=11)
    await world.phone.post(q, "bump", task_gids=late)   # the old question, once more
    await world.tick(minutes=11)
    assert len(world.asana.writes) == 2


@pytest.mark.parametrize("fields", [{}, {"task_gids": []}])
async def test_moving_late_tasks_needs_to_know_which(world, fields):
    q, _ = await many_late(world)
    assert (await world.phone.post(q, "bump", **fields)).status_code == 400
    assert world.asana.writes == [] and (await world.phone.current())["id"] == q["id"]


async def test_late_tasks_with_asana_down(world):
    q, late = await many_late(world)
    world.asana.status = 503
    assert (await world.phone.post(q, "bump", task_gids=late[:3])).status_code == 503
    world.asana.status = 200
    await world.tick(minutes=11)   # it carries on without the app, and only with those
    assert sorted(gid for gid, _ in world.asana.writes) == sorted(late[:3])
    assert (await world.phone.post(q, "bump", task_gids=late[:3])).json()["status"] == "accepted"
    assert len(world.asana.writes) == 3


async def test_late_tasks_still_move_once_it_is_switched_off(world):
    """You said yes to these, so they move, but only while you ask."""
    q, late = await many_late(world)
    await put(world, "new_day", 0)
    world.asana.status = 503
    assert (await world.phone.post(q, "bump", task_gids=late[:2])).status_code == 503
    world.asana.status = 200
    await world.tick(minutes=11)
    assert world.asana.writes == []
    assert (await world.phone.post(q, "bump", task_gids=late[:2])).json()["status"] == "accepted"
    assert sorted(gid for gid, _ in world.asana.writes) == sorted(late[:2])


async def test_a_late_task_you_moved_meanwhile_stays_where_you_put_it(world):
    q, late = await many_late(world)
    world.asana.tasks["10"]["due_on"] = MON
    await answer(world, q, "bump", task_gids=["10", "11"])
    assert [gid for gid, _ in world.asana.writes] == ["11"] and world.asana.tasks["10"]["due_on"] == MON


async def test_late_tasks_you_moved_yourself_before_eleven(world):
    """There were too many to move without asking, and by 11 AM there are none."""
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO new_days (day, bumped_at, too_many) VALUES (%s, now(), true)", (SUN,))
        message = await morning.compose(c, world.clock.now, world.parts.service.tz)
    assert message.text.startswith("Today adds up to")


async def test_two_loops_at_eleven_ask_once(world):
    world.clock.now += timedelta(hours=1)
    ask = world.parts.service.morning.run
    await asyncio.gather(ask(world.clock.now), ask(world.clock.now))
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'morning'") == [(1,)]


# ---------- one at a time with the copy from Asana ----------

async def test_nothing_moves_a_task_while_asana_is_copied(world):
    """A copy that read the old date would put it back. So whoever changes a task takes the copy's own lock."""
    lock, alone = world.parts.service.copy.lock, []

    class Watched(list):
        def append(self, write):
            alone.append(lock.locked())
            super().append(write)

    async def wrote(times: int) -> bool:
        await world.tick(seconds=0)
        done, alone[:] = list(alone), []
        return done == [True] * times

    world.asana.writes = Watched()
    for change in ({"due_on": MON}, {"notes": "Early: no"}):   # in Obsidian
        r = await world.http["plugin"].put("/asana/tasks/5", json={"data": change})
        assert r.status_code == 200 and await wrote(1), change
    await answer(world, await eleven(world), "move", task_gids=["2"])
    assert await wrote(1)
    await put(world, "new_day", 1)
    world.clock.now = datetime(2026, 12, 14, 6, 1, tzinfo=timezone.utc)   # 12:01 AM
    assert await wrote(3)   # Research, Garage and Paint
    ((id,),) = await rows(world, "SELECT id FROM day_changes WHERE name = 'Paint (200)'")
    await world.parts.service.new_day.undo(id, world.clock.now)
    assert await wrote(1)
