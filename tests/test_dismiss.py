"""Dismiss: a way out of every question, which says nothing about the chore, over real HTTP. That every question
in every other test has one too is in test_questions.check_shape."""
from __future__ import annotations

import asyncio
import itertools
from datetime import timedelta

import pytest

from assistant import pick, questions
from assistant.workflows import STALE, WORKFLOWS
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_new_day import put
from tests.test_questions import Phone, add_tasks, blocked, held_minutes, ids, labels, nudge, rows
from tests.test_reminders import NOON, activity, connect, deadline, listed, start, texts
from tests.test_sessions import KINDS, Computer, asked, at, now, passes, reply, ringing

STEPS = [(name, state) for name, w in WORKFLOWS.items() for state, spec in w["states"].items() if "say" in spec]


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """Saturday noon, with chores, a phone and a PC to play on."""
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, add_tasks, start=NOON, firebase=google) as w:
        w.phone, w.sent = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "nudges", 0)
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def dismiss(world, q, **fields) -> None:
    """Close it. Nothing is asked in its place."""
    assert await world.phone.answer(q, "dismiss", **fields) is None
    assert (await world.phone.get(q["id"]))["status"] == "answered"


async def learned(world) -> list[tuple]:
    """What the suggestions got as an answer, and what the models made of it."""
    return await rows(world, "SELECT s.response, d.outcome FROM suggestions s"
                             " LEFT JOIN bandit_decisions d ON d.suggestion_id = s.id ORDER BY s.id")


# ---------- none without one ----------

@pytest.mark.parametrize("kind,state", [(kind, None) for kind in questions.LABELS] + [("workflow", s) for w in WORKFLOWS.values() for s in w["states"]] + [("workflow", STALE)])
def test_every_question_can_be_dismissed(kind, state):
    """Whatever it's about. A new kind of question or a new step of a machine is in here by itself."""
    for gid, yes, checks, snoozes in itertools.product((None, "1"), (False, True), (0, 1), (0, 2)):
        q = {"kind": kind, "workflow_state": state, "gid": gid, "is_next": yes and kind == "nudge", "asked_for": yes,
             "about_video": yes, "reminder": yes and gid is not None, "checks": checks, "snoozes_left": snoozes}
        assert [questions.labels(q)[o] for o in questions.options(q)].count("Dismiss") == 1


# ---------- a nudge and what follows from it ----------

async def test_whats_blocking_you(world):
    """The one that you couldn't get out of. Unlike Not today, it drops nothing and holds nothing back."""
    await put(world, "nudges", 1)
    q = await world.phone.answer(await world_free(world), "not_this")
    assert q["text"] == "What's blocking you?"
    await dismiss(world, q)
    assert await held_minutes(world) is None and await world.phone.current() is None
    assert [r for r, _ in await learned(world)] == ["snoozed"] and {o for _, o in await learned(world)} == {None}
    assert world.asana.writes == [] and await rows(world, "SELECT * FROM crossed_off") == []


async def world_free(world) -> dict:
    return (await world.phone.http.post("/v1/free")).json()["question"]


@pytest.mark.parametrize("which", ["nudge", "blocked_by", "after_blocker"])
async def test_it_stays_on_your_list_but_is_left_alone_for_a_while(world, which):
    q = await world_free(world)
    (chore,) = labels(q)
    if which != "nudge":
        q = await world.phone.answer(q, "not_this")
    if which == "after_blocker":
        q = await world.phone.answer(await world.phone.answer(q, "shower"), "done")
    assert q["kind"] == which
    await dismiss(world, q)

    async def names() -> set[str]:
        async with world.pool.connection() as c:
            return {u.name for u in (await pick.candidates(c, world.clock.now, world.parts.service.tz))[0]}
    assert chore not in await names()
    assert chore in [t["pick"]["label"] for t in (await world.phone.http.get("/v1/tasks")).json()["tasks"]]
    await world.tick(minutes=89)
    assert chore not in await names() and await world.phone.current() is None
    await world.tick(minutes=1)
    assert chore in await names()


@pytest.mark.parametrize("then", ["nudge", "not_this", "doing"])
async def test_no_other_nudge_for_a_while(world, then):
    """One without an answer is asked again after 15 minutes. This isn't, and nothing takes its place for 45."""
    await put(world, "nudges", 1)
    await world.tick(hours=2)   # long enough with nothing crossed off that one is due
    q = await world_free(world)
    await dismiss(world, q if then == "nudge" else await world.phone.answer(q, then))
    for _ in range(44):
        await world.tick(minutes=1)
        assert await world.phone.current() is None
    for _ in range(180):   # but they aren't over for the day
        await world.tick(minutes=1)
        if (await world.phone.current()) is not None:
            return
    pytest.fail("no more nudges")


async def test_no_other_nudge_counts_from_when_you_dismiss(world):
    """Not from the last nudge, which can be a while ago by then."""
    await put(world, "nudges", 1)
    await world.tick(hours=2)
    q = await world.phone.answer(await world_free(world), "doing")
    await world.tick(minutes=14)
    await dismiss(world, q)
    for _ in range(44):
        await world.tick(minutes=1)
        assert await world.phone.current() is None


async def test_a_tap_that_arrives_after_it_ran_out(world):
    """Dismissed with no signal. Left alone for a minute it counts as Not today, but you did say something."""
    q, tapped = await blocked(world), world.clock.now + timedelta(seconds=20)
    await world.tick(minutes=10)
    assert await held_minutes(world) == 81   # 90 from when it ran out
    assert await world.phone.answer(q, "dismiss", at=tapped) is None
    assert await held_minutes(world) is None


async def test_two_taps(world):
    q = await blocked(world)
    replies = await asyncio.gather(*(world.phone.post(q, "dismiss") for _ in range(5)))
    assert sorted(r.json()["status"] for r in replies) == ["accepted"] + ["ignored"] * 4


async def test_the_tiny_task(world):
    tiny = await world.phone.answer(await blocked(world), "tired")
    assert [o["label"] for o in tiny["options"]] == ["Doing it", "Dismiss"]
    assert await world.phone.answer(tiny, "no") is None and await world.phone.current() is None
    assert await held_minutes(world) == 180   # you're still tired


@pytest.mark.parametrize("first", [False, True])
async def test_the_note_while_you_do_it(world, first):
    """It isn't done, and what was to come after it isn't asked about."""
    q = await (blocked if first else nudge)(world)
    q = await world.phone.answer(q, "other", task_gid="4") if first else await world.phone.answer(q, "doing")
    assert q["kind"] == "in_progress"
    await dismiss(world, q)
    await world.tick(minutes=20)
    assert await world.phone.current() is None and world.asana.writes == []
    assert await rows(world, "SELECT * FROM crossed_off") == []


async def test_still_on_it(world):
    await world.phone.answer(await nudge(world, "Water plants"), "doing")
    await world.tick(minutes=10)
    q = await world.phone.current()
    assert q["text"] == "Still on Water plants?"
    await dismiss(world, q)
    await world.tick(minutes=30)   # not asked again
    assert await world.phone.current() is None


async def test_what_ran_by_itself_should_be_done(world):
    world.asana.add("9", "Bread machine (10)", due_on="2026-12-12")
    await world.sync()
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    await world.tick(hours=2)
    q = next(q for q in await listed(world) if q["kind"] == "in_progress")
    assert q["text"] == "Bread machine should be done by now."
    await dismiss(world, q)
    await world.tick(minutes=30)
    assert "Bread machine should be done by now." not in texts(await listed(world)) and world.asana.writes == []


# ---------- laundry ----------

async def to_step(world, state: str) -> dict:
    await start(world)
    await world.tick(minutes=2)
    for step, option, wait in (("wash_done", "dryer", {"minutes": 2}), ("dry_done", "out", {"hours": 2})):
        if state == step:
            break
        await world.phone.answer((await listed(world))[0], option)
        await world.tick(**wait)
    (q,) = await listed(world)
    return q


@pytest.mark.parametrize("state", [s for _, s in STEPS])
async def test_the_laundry_stays_where_it_is_and_comes_back_once(world, state):
    """Washer's done, dismissed: it isn't moved, so it can't be forgotten either."""
    q = await to_step(world, state)
    steps = await rows(world, "SELECT count(*) FROM crossed_off")
    world.sent.clear()
    await dismiss(world, q)
    (load,) = await activity(world)
    assert (load["text"], load["question_id"], load["due_at"]) == (q["text"], None, at(world, 120))
    for _ in range(119):   # nothing every half hour
        await world.tick(minutes=1)
    assert await listed(world) == [] and world.sent == []
    await world.tick(minutes=1)
    (again,) = await listed(world)
    assert (again["text"], ids(again)) == (f"Reminder: {q['text']}", ids(q))
    for _ in range(6):   # and only that once
        await world.tick(minutes=30)
    assert [w["id"] for w in await listed(world)] == [again["id"]] and len(world.sent) == 1
    assert await rows(world, "SELECT count(*) FROM crossed_off") == steps
    await world.phone.answer(again, ids(again)[0])   # you can still say what you did
    assert await listed(world) == [] and await rows(world, "SELECT count(*) FROM crossed_off") == [(steps[0][0] + 1,)]


async def test_dismissing_it_every_time(world):
    q = await to_step(world, "wash_done")
    for _ in range(3):
        await dismiss(world, q)
        await world.tick(hours=2)
        (q,) = await listed(world)
    assert q["text"] == "Reminder: Washer's done."


async def test_dismissing_a_reminder_that_was_repeated_since(world):
    """Your phone was offline. The newer one goes with it."""
    q, tapped = await to_step(world, "wash_done"), world.clock.now
    await world.tick(minutes=30)
    assert await world.phone.answer(q, "dismiss", at=tapped) is None
    assert await listed(world) == [] and (await activity(world))[0]["due_at"] == at(world, 90)


async def test_it_doesnt_come_back_in_quiet_hours(world):
    q = await to_step(world, "wash_done")
    start_, end = (world.clock.now + timedelta(hours=1), world.clock.now + timedelta(hours=5))
    tz = world.parts.service.tz
    await put(world, "quiet_hours", {"start": f"{start_.astimezone(tz):%H:%M}", "end": f"{end.astimezone(tz):%H:%M}"})
    await dismiss(world, q)
    await world.tick(hours=2)
    await world.tick(hours=2)
    assert await listed(world) == []
    await world.tick(hours=1)
    assert [t.removeprefix("(late, server was down) ") for t in texts(await listed(world))] == ["Reminder: Washer's done."]


@pytest.mark.parametrize("moved", [False, True])
async def test_a_load_thats_a_day_old(world, moved):
    """If it waits for you, that step comes back. If it's drying, nothing changes."""
    q = await to_step(world, "wash_done")
    if moved:
        await put(world, "dry_minutes", 48 * 60)
        world.parts.service.workflows.overrides.pop("dry_minutes", None)
        await world.phone.answer(q, "dryer")
    before = (await activity(world))[0]
    async with world.pool.connection() as c:
        wf = await world.parts.service.workflows.open_one(c, "laundry")
        id = await world.parts.service.questions.ask(
            c, "workflow", None, "Your laundry has been open for over a day. Still going?", world.clock.now,
            workflow_id=wf["id"], workflow_seq=wf["data"]["seq"], workflow_state=STALE)
    q = await world.phone.get(str(id))
    assert ids(q) == ["still_going", "close"]
    await dismiss(world, q)
    after = (await activity(world))[0]
    assert after["due_at"] == (before["due_at"] if moved else at(world, 120)) and after["text"] == before["text"]


# ---------- the rest of the reminders ----------

async def test_a_deadline(world):
    """As before: that one isn't brought up again."""
    world.asana.add("8", "Report (60)", due_on="2026-12-12", due_at="2026-12-12T20:30:00+00:00")
    await world.sync()
    await dismiss(world, await deadline(world))
    await world.tick(minutes=100)
    await world.rules()
    assert "deadline" not in [q["kind"] for q in await listed(world)]


async def test_the_morning(world):
    """Nothing is moved, and it isn't asked again that day."""
    await put(world, "day_limit_minutes", 60)
    await world.tick(minutes=1)
    q = await world.phone.current()
    assert q["kind"] == "morning" and q["tasks"]
    await dismiss(world, q)
    await world.tick(hours=1)
    assert await world.phone.current() is None and world.asana.writes == []


# ---------- in a game ----------

async def test_how_long(world):
    """No plan, so it looks again in 90 minutes."""
    session, q = await reply(world, await asked(world), "dismiss")
    assert q is None and (session["state"], session["ring_at"], session["heads_up_at"]) == ("playing", at(world, 90), None)


async def test_which_chore(world):
    session, q = await reply(world, await asked(world), "60")
    after, q = await reply(world, q, "dismiss")
    assert q is None and after == session and after["chore"]["name"] == "Laundry"


@pytest.mark.parametrize("which", ["time_up", "blocked_by", "after_blocker", "in_progress", "first"])
async def test_a_break(world, which):
    """Back to the game, with the same chore for the next break in 90 minutes, and no questions."""
    q = await ringing(world)
    if which == "in_progress":
        _, q = await reply(world, q, "doing")
    elif which != "time_up":
        _, q = await reply(world, q, "not_this")
        if which != "blocked_by":
            _, q = await reply(world, q, "shower")
            if which == "after_blocker":
                _, q = await reply(world, q, "done")
    assert q["kind"] == ("in_progress" if which == "first" else which)
    await passes(world, 1 if which == "first" else 0)
    session, following = await reply(world, q, "dismiss")
    assert following is None and (session["state"], session["ring_at"]) == ("playing", at(world, 90))
    if which != "in_progress":
        assert session["chore"]["name"] == "Laundry"
    await passes(world, 89)
    assert (await now(world))[1] is None
    await passes(world, 1)
    _, ring = await now(world)
    assert (ring["kind"], ids(ring)) == ("time_up", ["doing", "snooze", "not_this"])
    assert await rows(world, "SELECT * FROM crossed_off") == []


async def test_the_game_is_closed_by_then(world):
    q = await ringing(world)
    await world.pc.close()
    await world.phone.post(q, "dismiss")
    await passes(world, 95)
    assert "ring" not in [q["alert"] for q in await listed(world)]
