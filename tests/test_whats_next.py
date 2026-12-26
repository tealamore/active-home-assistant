"""What's next: the next task as soon as you finish one, and again when you don't answer. As the app sees it, over real
HTTP, with a stand-in for Google that keeps the pushes."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from assistant import crossed, pick, settings
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_app_calls import complete
from tests.test_home import is_home
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, ids, labels, nudge, rows
from tests.test_reminders import connect, listed
from tests.test_sessions import KINDS, Computer, asked, passes
from tests.test_starting import start

NEXT = ["doing", "another", "not_this", "snooze"]
NOTHING = "That's everything I can suggest for now."
TODAY = {"Litter", "Vacuum", "Text Sam", "Gym"}


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM on a Saturday."""
    google.pushes.clear()
    google.status, google.good = 200, ""

    def tasks(asana):
        asana.add("1", "Litter (5)", "Category: home", due_on=DAY)
        asana.add("2", "Vacuum (15)", "Category: home", due_on=DAY)
        asana.add("3", "Text Sam (2)", due_on=DAY)
        asana.add("4", "Gym (60)", due_on=DAY)
        asana.add("5", "Taxes (90)", due_on="2026-12-15")   # Tuesday
    async with live_world(conn, tasks, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "explore_percent", 0)
        async with w.pool.connection() as c:   # so that the 90 minutes start now
            await crossed.record_step(c, 1, "laundry: put away", w.clock.now)
            await settings.put(c, "next_after", (await crossed.last(c))["id"])
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def finish(world, gid="4") -> dict | None:
    """Tick it off in the app's list. Returns what the app shows then."""
    assert (await complete(world, task_gid=gid)).json()["status"] == "completed"
    return await world.phone.current()


async def came(world, minutes: int, rules=False) -> list[tuple[int, str]]:
    """What's new in this many minutes, answering nothing: when, and its text."""
    seen, found = {id for id, in await rows(world, "SELECT id FROM questions WHERE show_at <= %s", world.clock.now)}, []
    for minute in range(1, minutes + 1):
        await world.tick(minutes=1)
        if rules and minute % 5 == 0:
            await world.rules()
        for id, text in await rows(world, "SELECT id, text FROM questions WHERE show_at <= %s ORDER BY show_at", world.clock.now):
            if id not in seen:
                seen.add(id)
                found.append((minute, text))
    return found


async def nudges(world) -> int:
    return (await world.phone.http.get("/v1/status")).json()["nudges_today"]


async def only_one_open(world) -> dict:
    (q,) = await listed(world)
    return q


async def leave_only(world, *gids) -> None:
    for gid in set(world.asana.tasks) - set(gids):
        del world.asana.tasks[gid]
    await world.sync()


# ---------- as soon as you finish one ----------

async def test_the_answer_brings_the_next_one(world):
    q = await world.phone.answer(await start(world, "4"), "completed")
    (name,) = labels(q)
    minutes = q["tasks"][0]["pick"]["minutes"]
    assert (q["kind"], q["alert"], q["text"]) == ("nudge", "normal", f"Next: {name} for {minutes} minutes?") and name in TODAY - {"Gym"}
    assert [(o["id"], o["label"]) for o in q["options"]] == [
        ("doing", "Start"), ("another", "Something else"), ("not_this", "Not this"), ("snooze", "Snooze"),
        ("dismiss", "Dismiss")]
    assert q["reasons"] == ["You just finished Gym"]
    assert await world.phone.current() == q and await nudges(world) == 1
    await world.tick(seconds=30)
    assert world.pushes == []   # the app has it already


async def test_start_and_done_all_the_way_through_the_list(world):
    """Then what's due in the next days, and in the end it says that there's nothing left, once and quietly."""
    q, did = await finish(world), ["Gym"]
    while q["kind"] == "nudge":
        did += labels(q)
        assert ("getting ahead" in q["text"]) == (did[-1] == "Taxes")
        doing = await world.phone.answer(q, "doing")
        assert doing["text"] == f"Doing: {did[-1]}"
        world.clock.advance(minutes=1)
        q = await world.phone.answer(doing, "completed")
    assert set(did[:4]) == TODAY and did[4:] == ["Taxes"]
    assert (q["kind"], q["alert"], q["text"], ids(q)) == ("notice", "silent", NOTHING, ["ok"])
    assert await came(world, 120) == []
    assert await listed(world) == []   # and it goes away by itself
    assert sorted(world.asana.completed) == ["1", "2", "3", "4", "5"]


@pytest.mark.parametrize("where", ["obsidian", "asana"])
async def test_finished_somewhere_else(world, where):
    """The loop sees it. The phone is woken once."""
    if where == "obsidian":
        await world.http["plugin"].put("/asana/tasks/4", json={"data": {"completed": True}})
    else:
        world.asana.tasks["4"].update(completed=True, completed_at=world.clock.now.isoformat())
        await world.tick(minutes=4)
        assert await listed(world) == []   # nobody has told us yet
        await world.sync()
    assert [minute for minute, _ in await came(world, 3)] == [1]
    q = await only_one_open(world)
    assert q["text"].startswith("Next: ") and q["reasons"] == ["You just finished Gym"]
    assert [p["data"]["id"] for p in world.pushes] == [q["id"]]


async def test_a_part_of_a_task_counts_too(world):
    world.asana.add("9", "Research (120)", "Subtasks:\n- [ ] study (30x2)", due_on=DAY)
    world.asana.add("10", "Write (t 90)", due_on=DAY)
    await world.sync()
    for part, name in (({"subtask": "study (30x2)"}, "study"), ({"subtask": "study (30)"}, "study")):
        q = await world.phone.answer(await start(world, "9", **part), "completed")
        assert q["text"].startswith("Next: ") and q["reasons"] == [f"You just finished {name}"]
        world.clock.advance(minutes=1)
    q = await world.phone.answer(await start(world, "10", block_minutes=30), "completed")
    assert q["reasons"] == ["You just finished Write"]


async def test_laundry_on_its_way_and_then(world):
    """Starting a load or moving it along is something done as well."""
    await world.phone.http.post("/v1/workflows", json={"kind": "laundry"})
    ((_, text),) = await came(world, 1)
    assert text.startswith("Next: ") and (await only_one_open(world))["reasons"] == []


async def test_laundry_you_started_with_its_own_button(world):
    """"Start laundry?" makes no sense any more, so something else takes its place, right away or when it's asked again."""
    world.asana.add("9", "Laundry (20)", due_on=DAY)
    await world.sync()
    for minutes in (1, 15):
        await nudge(world, "Laundry")
        async with world.pool.connection() as c:
            if minutes == 1:
                await world.parts.service.workflows.begin(c, "laundry", world.clock.now)
            else:
                await c.execute("UPDATE workflows SET closed_at = NULL")
        found = await came(world, 16)
        assert found[0][0] == minutes and found[0][1].startswith("Next: ") and "aundry" not in found[0][1]
        async with world.pool.connection() as c:
            await c.execute("UPDATE workflows SET closed_at = now()")
        await world.tick(seconds=1)


async def test_while_that_runs_is_enough(world):
    world.asana.add("9", "Dishes (15)", due_on=DAY)
    await world.sync()
    q = await world.phone.answer(await start(world, "9"), "running")
    assert q["text"].startswith("While that runs: ")
    assert await came(world, 10) == []


async def test_several_at_once_bring_one(world):
    q = await finish(world, "4")
    other = next(gid for gid in "123" if gid != q["tasks"][0]["gid"])
    assert await finish(world, other) == q   # it still stands
    after = await finish(world, q["tasks"][0]["gid"])   # not any more
    assert after["id"] != q["id"] and after["text"].startswith("Next: ")
    assert len(await listed(world)) == 1 and await came(world, 10) == []


async def test_the_chore_that_waited_comes_first(world):
    """Something was in the way. Once that's done it asks about the first one, as before."""
    blocked = await world.phone.answer(await nudge(world, "Gym"), "not_this")
    doing = await world.phone.answer(blocked, "other", task_gid="1")
    q = await world.phone.answer(doing, "completed")
    assert (q["kind"], q["text"]) == ("after_blocker", "Gym now, or in 1 or 2 hours?")
    assert await came(world, 3) == []
    assert await world.phone.answer(q, "60") is None
    ((_, text),) = await came(world, 1)   # and meanwhile
    assert text.startswith("Next: ") and "Gym" not in text


async def test_the_same_answer_twice(world):
    doing = await start(world, "4")
    body = {"answer_id": "3f0c9a2e-0000-4000-8000-000000000009", "option": "completed",
            "answered_at": world.clock.now.strftime(UTC)}
    first, second = [(await world.phone.http.post(f"/v1/questions/{doing['id']}/answer", json=body)).json() for _ in range(2)]
    assert first == second and first["question"]["text"].startswith("Next: ") and await nudges(world) == 1


async def test_undone(world):
    """You tapped the wrong one, so there's nothing next. It comes back to you in a while."""
    id = "3f0c9a2e-0000-4000-8000-000000000001"
    await complete(world, task_gid="4", id=id)
    assert await world.phone.current() is not None
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    assert await world.phone.current() is None
    ((minute, text),) = await came(world, 20)
    assert minute == 15 and text.startswith("Next: ")


async def test_finished_too_long_ago(world):
    """In Asana, with the PC off. The 90 minutes count from then."""
    world.asana.tasks["4"].update(completed=True, completed_at=world.clock.now.isoformat())
    world.clock.advance(minutes=31)
    await world.sync()
    ((minute, text),) = await came(world, 60)
    assert minute == 59 and text.startswith("Nothing crossed off since 3:00.")


async def test_a_failure_here_does_not_lose_what_you_did(world, monkeypatch, caplog):
    async def broken(*args, **more):
        raise RuntimeError("a bug")
    monkeypatch.setattr(world.parts.service.questions, "suggest", broken)
    doing = await start(world, "4")
    assert await world.phone.answer(doing, "completed") is None
    assert (await complete(world, task_gid="1")).json()["status"] == "completed"
    assert "couldn't offer what's next" in caplog.text
    monkeypatch.undo()
    await world.tick(seconds=31)
    assert sorted(world.asana.completed) == ["1", "4"]


async def test_a_phone_that_cannot_be_woken(world):
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM phone")
    assert await finish(world) is None and await came(world, 60) == []


# ---------- when you don't answer ----------

async def test_it_asks_again_every_15_minutes_until_quiet_hours(world):
    """The same one, in place of the last, so there's only ever one."""
    first = await finish(world)
    text = first["text"].removeprefix("Next: ")
    found = await came(world, 8 * 60 + 20)
    assert found == [(minute, f"How about now? {text}") for minute in range(15, 7 * 60 + 30, 15)]   # 10:15 PM is the last
    assert len(world.pushes) == len(found) and await nudges(world) == len(found) + 1
    assert await listed(world) == []   # the last one went away by itself
    world.clock.advance(hours=9)   # 8:20 AM
    assert await came(world, 60) == []


async def test_what_it_asks_again(world):
    first = await finish(world)
    await came(world, 15)
    again = await only_one_open(world)
    assert (again["kind"], again["alert"], again["tasks"], ids(again)) == ("nudge", "normal", first["tasks"], NEXT)
    assert (await world.phone.get(first["id"]))["status"] == "replaced"
    doing = await world.phone.answer(again, "doing")
    assert doing["kind"] == "in_progress" and await came(world, 5) == []


async def test_an_ordinary_nudge_and_im_free_too(world):
    ((minute, _), (again, text)) = await came(world, 105)
    assert (minute, again) == (90, 105) and text.startswith("How about now? ")
    q = await only_one_open(world)
    assert ids(q) == ["doing", "snooze", "not_this"]
    free = (await world.phone.http.post("/v1/free")).json()["question"]
    ((minute, text),) = await came(world, 15)
    q = await only_one_open(world)
    assert minute == 15 and text == f"How about now? {free['text']}" and ids(q) == ids(free)


async def test_it_says_so_each_time_if_it_is_for_another_day(world):
    await leave_only(world, "4", "5")
    text = "Taxes for 90 minutes? It's due Tuesday, so you'd be getting ahead."
    assert (await finish(world))["text"] == f"Next: {text}"
    assert await came(world, 15) == [(15, f"How about now? {text}")]


@pytest.mark.parametrize("option", ["doing", "another", "snooze"])
async def test_a_tap_that_crosses_with_asking_again(world, option):
    """You tapped the first one just before 15 minutes, and it arrives after."""
    first, tapped = await finish(world), world.clock.now + timedelta(minutes=14, seconds=50)
    await came(world, 15)
    q = await world.phone.answer(first, option, at=tapped)
    assert (q and q["kind"]) == {"doing": "in_progress", "another": "nudge", "snooze": None}[option]
    assert len(await listed(world)) == (0 if option == "snooze" else 1)
    if option == "snooze":   # it counts from the tap
        assert [minute for minute, _ in await came(world, 16)] == [15]


async def test_start_and_the_loop_at_the_same_moment(world):
    """Whichever is first, you never end up doing something and being asked too."""
    for _ in range(5):
        q = await finish(world, "4") or await only_one_open(world)
        world.clock.advance(minutes=15)
        await asyncio.gather(world.tick(), world.phone.post(q, "doing"), world.tick())
        doing = await only_one_open(world)
        assert doing["kind"] == "in_progress"
        await world.phone.answer(doing, "stop")
        world.asana.tasks["4"].update(completed=False, completed_at=None)
        async with world.pool.connection() as c:
            await c.execute("UPDATE tasks SET completed_at = NULL")
            await c.execute("DELETE FROM crossed_off")
            await c.execute("DELETE FROM completions")
            await c.execute("DELETE FROM settings WHERE key = 'next_at'")


async def test_one_that_cannot_be_done_any_more(world):
    """You've left home since. Litter is done at home, the gym isn't."""
    await leave_only(world, "1", "3", "4")
    assert labels(await finish(world, "3")) in (["Litter"], ["Gym"])
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM questions")
    q = await nudge(world, "Litter")
    await is_home(world, False)
    assert await came(world, 16) == [(15, "Next: Gym for 60 minutes?")]
    assert (await world.phone.get(q["id"]))["status"] == "expired"


@pytest.mark.parametrize("change", [{"due_on": "2026-12-17"}, {"notes": "Blocked: yes"}, {"due_on": None}, {"name": "Later"}])
@pytest.mark.parametrize("finishing", [False, True])
async def test_one_you_moved_or_blocked(world, change, finishing):
    """It never asks about that again, when you don't answer or when you finish something else."""
    q = await finish(world)
    (task,) = q["tasks"]
    world.asana.tasks[task["gid"]].update(change)
    if finishing:
        await world.sync()
        after = await finish(world, next(gid for gid in "123" if gid != task["gid"]))
        assert after["id"] != q["id"] and after["text"].startswith("Next: ") and labels(after) != labels(q)
    found = await came(world, 60)
    assert len(found) == 4 and not any(task["name"] in text or "ahead" in text for _, text in found)
    assert found[0][1].startswith("How about now? " if finishing else "Next: ")


async def test_one_you_moved_is_still_fine_when_it_is_all_there_is(world):
    await leave_only(world, "1", "4")
    assert labels(await finish(world)) == ["Litter"]
    world.asana.tasks["1"]["due_on"] = "2026-12-17"
    assert await came(world, 15) == [(15, "How about now? Litter for 5 minutes? It's due Thursday, so you'd be getting ahead.")]


async def test_yesterdays_after_midnight(world):
    """Your quiet hours start at 1. What was due yesterday isn't suggested any more, so it isn't asked again either."""
    await put(world, "quiet_hours", {"start": "01:00", "end": "09:00"})
    world.asana.add("6", "Sunday (10)", due_on="2026-12-13")
    await world.sync()
    world.clock.advance(hours=8, minutes=50)   # 11:50 PM
    assert labels(await finish(world))[0] in TODAY
    found = await came(world, 60)
    assert found[0] == (15, "Next: Sunday for 10 minutes?")
    assert found[1:] == [(minute, "How about now? Sunday for 10 minutes?") for minute in (30, 45, 60)]


async def test_one_that_waited_for_something_else(world):
    """You said in an hour, so it's that one, and it's asked again like any other."""
    blocked = await world.phone.answer(await nudge(world, "Gym"), "not_this")
    q = await world.phone.answer(await world.phone.answer(blocked, "other", task_gid="1"), "completed")
    assert q["kind"] == "after_blocker"
    await world.phone.answer(q, "60")
    assert (await came(world, 76))[-2:] == [(60, "Gym?"), (75, "How about now? Gym for 60 minutes?")]


async def test_one_done_in_asana_meanwhile(world):
    """It looks there before it asks again."""
    q = await finish(world)
    await came(world, 14)
    (task,) = q["tasks"]
    world.asana.tasks[task["gid"]].update(completed=True, completed_at=world.clock.now.isoformat())
    ((_, text),) = await came(world, 1)
    assert text.startswith("Next: ") and (await only_one_open(world))["reasons"] == [f"You just finished {task['name']}"]


# ---------- something else, and stopping ----------

async def test_something_else_until_there_is_nothing(world):
    """Then it leaves you for 15 minutes, and what you passed over comes round again. Not what you put off for today."""
    q, seen = await finish(world), []
    await world.phone.answer(await world.phone.answer(q, "not_this"), "not_today")
    not_today = labels(q)
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM settings WHERE key = 'nudge_hold'")
    q = await finish(world, next(t["gid"] for t in (await world.phone.http.get("/v1/tasks")).json()["tasks"]
                                 if [t["name"]] != not_today))
    while q["kind"] == "nudge":
        assert ids(q) == NEXT and q["text"].startswith("Next: ")
        seen += labels(q)
        q = await world.phone.answer(q, "another")
    assert len(seen) == len(set(seen)) == 2 and seen[-1] == "Taxes"   # one left today, then Tuesday's
    assert q["text"] == f"{NOTHING} What you passed over comes round again in 15 minutes."
    ((minute, text), *_) = await came(world, 20)
    assert minute == 15 and text.startswith(f"Next: {seen[0]}")   # today's before Tuesday's
    assert not_today[0] not in text


async def test_nothing_is_promised_in_a_rest(world):
    """You asked for something yourself, with I'm free."""
    await leave_only(world, "4")
    await world.phone.http.put("/v1/rest", json={"minutes": 60})
    free = (await world.phone.http.post("/v1/free")).json()["question"]
    assert (await world.phone.answer(free, "another"))["text"] == NOTHING
    assert await came(world, 59) == []


async def test_stop_for_now(world):
    """It offers something 15 minutes later, though nothing's been crossed off for much longer."""
    world.clock.advance(minutes=60)
    doing = await start(world, "4")
    world.clock.advance(minutes=50)
    assert await world.phone.answer(doing, "stop") is None
    ((minute, text),) = await came(world, 16)
    assert minute == 15 and text.startswith("Next: ")


async def test_a_snoozed_one_keeps_its_own_time(world):
    snoozed = await finish(world)
    assert await world.phone.answer(snoozed, "snooze") is None
    await came(world, 5)
    other = next(t["gid"] for t in (await world.phone.http.get("/v1/tasks")).json()["tasks"] if [t["name"]] != labels(snoozed))
    q = await finish(world, other)
    assert q["text"].startswith("Next: ") and labels(q) != labels(snoozed)
    assert await came(world, 14) == [(10, f"{labels(snoozed)[0]}?")]   # and it takes the other's place
    back = await only_one_open(world)
    assert ids(back) == NEXT
    assert await came(world, 11) == [(11, f"How about now? {snoozed['text'].removeprefix('Next: ')}")]


# ---------- what stops it ----------

HOLDS = ["rest", "quiet", "off", "working", "game", "started", "tired", "hungry", "out", "not_today", "shower"]


async def hold(world, how: str) -> None:
    now = world.clock.now
    if how == "rest":
        await world.phone.http.put("/v1/rest", json={"minutes": 60})
    elif how == "quiet":
        await world.phone.http.put("/v1/settings", json={"quiet_hours": {"start": "15:00", "end": "17:00"}})
    elif how == "off":
        await put(world, "nudges", 0)
    elif how == "working":
        await put(world, "working_since", now.isoformat())
    elif how == "game":
        await world.phone.post(await asked(world), "120")
    elif how == "started":
        await start(world, "2")
    else:
        await world.phone.post(await world.phone.answer(await nudge(world, "Vacuum"), "not_this"), how)


@pytest.mark.parametrize("how", HOLDS)
async def test_what_holds_it_back_when_you_finish_something(world, how):
    await hold(world, how)
    before = await rows(world, "SELECT id FROM questions WHERE kind = 'nudge' ORDER BY id")
    assert (await complete(world, task_gid="4")).json()["status"] == "completed"
    await (passes(world, 14) if how == "game" else came(world, 14))
    assert await rows(world, "SELECT id FROM questions WHERE kind = 'nudge' ORDER BY id") == before


@pytest.mark.parametrize("how", ["rest", "quiet", "off", "working"])
async def test_what_holds_it_back_when_you_do_not_answer(world, how):
    q = await finish(world)
    await hold(world, how)
    assert await came(world, 29) == []
    assert (await only_one_open(world))["id"] == q["id"]   # it stays where it is, without asking again


async def test_after_a_short_rest_it_goes_on(world):
    await world.phone.http.put("/v1/rest", json={"minutes": 10})
    assert await finish(world) is None
    assert [minute for minute, _ in await came(world, 12)] == [10]


# ---------- together with the rest ----------

async def test_the_evening_reminder_and_a_nudge_keep_apart(world):
    world.clock.advance(hours=2, minutes=42)   # 5:42 PM
    await finish(world)
    found = await came(world, 45, rules=True)   # it's asked again at 5:57, so the reminder of 6 PM waits until 6:02
    assert [(minute, "left today" in text) for minute, text in found] == [(15, False), (20, True), (30, False), (45, False)]


async def test_a_nudge_waits_for_the_evening_reminder(world):
    world.clock.advance(hours=2, minutes=48)   # 5:48 PM
    await finish(world)
    assert await came(world, 12) == []
    await world.rules()
    assert {q["kind"] for q in await listed(world)} == {"brief", "nudge"}
    assert [minute for minute, _ in await came(world, 19)] == [5]   # not at 6:03


async def test_finishing_something_does_not_wait_for_a_reminder(world):
    world.clock.advance(hours=3)
    await world.rules()
    assert (await world.phone.current())["kind"] == "brief"
    await finish(world)
    assert {q["kind"] for q in await listed(world)} == {"brief", "nudge"}


async def test_coming_home_takes_the_place_of_one_you_did_not_answer(world):
    await is_home(world, False)
    world.clock.advance(minutes=60)
    await is_home(world, True)
    await finish(world)
    assert await came(world, 20) == [(15, "Welcome home. Litter for 5 minutes?")]
    await only_one_open(world)


# ---------- the learning ----------

async def decisions(world) -> list[tuple]:
    return await rows(world, "SELECT model, mode, outcome FROM bandit_decisions ORDER BY id")


async def test_the_models_learn_which_task_but_not_when(world):
    """Asking again isn't another decision. What you say in the end is about the first."""
    await finish(world)
    assert await decisions(world) == [("choice", "shadow", None)]
    await came(world, 45)
    assert await decisions(world) == [("choice", "shadow", None)]
    await world.phone.answer(await only_one_open(world), "another")
    assert await decisions(world) == [("choice", "shadow", "rerolled"), ("choice", "shadow", None)]


async def test_done_after_asking_again_is_a_success(world):
    await finish(world)
    await came(world, 30)
    await world.phone.answer(await world.phone.answer(await only_one_open(world), "doing"), "completed")
    await put(world, "nudges", 0)
    await world.tick(hours=3)
    assert (await decisions(world))[0] == ("choice", "shadow", "completed")


@pytest.mark.parametrize("engine, logged", [("rules", []), ("bandit", [("choice", "live", None)])])
async def test_the_other_engines(world, engine, logged):
    await put(world, "nudge_engine", engine)
    assert (await finish(world))["text"].startswith("Next: ") and await decisions(world) == logged


async def test_what_you_passed_over_is_left_out_while_there_is_something_else(world):
    async def names(minutes=0):
        async with world.pool.connection() as c:
            units, _ = await pick.candidates(c, world.clock.advance(minutes=minutes), world.parts.service.tz)
        return {u.name for u in units}
    await world.phone.answer(await nudge(world, "Gym", suggestion_id=None), "not_this")
    async with world.pool.connection() as c:
        await c.execute("UPDATE questions SET status = 'expired'")
        for gid in "1234":
            await c.execute("INSERT INTO suggestions (rule, subject_key, sent_at, response, responded_at)"
                            " VALUES ('nudge', %s, %s, 'rerolled', %s)", (f"asana:{gid}:{DAY}", world.clock.now, world.clock.now))
    assert await names() == {"Taxes"}   # you've just seen the others
    assert await names(15) == TODAY
    world.asana.add("6", "Call mom (10)", due_on=DAY)
    await world.sync()
    assert await names() == {"Call mom"}
    async with world.pool.connection() as c:
        assert await settings.get(c, "next_at") is None
