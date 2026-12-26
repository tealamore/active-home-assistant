"""Games, from the watcher's reports to the ring and back: every flow and edge case in the spec."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from assistant import keys, watcher
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, add_tasks, check_shape, ids, labels, nudge, rows
from tests.test_reminders import connect

NOON = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)   # Saturday 12:00 in Chicago
KINDS = ["how_long", "pick_chore", "time_up", "nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress", "morning"]
SESSION = {"id", "kind", "state", "started_at", "heads_up_at", "ring_at", "ring_question_id", "chore", "snoozes_left"}


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


class Computer:
    """One PC and its watcher."""

    def __init__(self, world, http):
        self.world, self.http, self.game = world, http, None
        self.start_watcher()

    def start_watcher(self):
        self.run_id, self.seq = str(uuid4()), 0

    def body(self, **fields) -> dict:
        now = self.world.clock.now
        front = ({"kind": "game", "program": "witcher3.exe", "name": self.game, "site": None, "since": self.since.strftime(UTC)}
                 if self.game else {"kind": "browser", "program": None, "name": None, "site": None, "since": now.strftime(UTC)})
        return {"run_id": self.run_id, "seq": self.seq, "sent_at": now.strftime(UTC), "stopping": False, "front": front,
                "playing": [], "idle_seconds": 4, **fields}

    async def report(self, status=200, **fields) -> dict:
        self.seq += 1
        r = await self.http.post("/v1/state", json=self.body(**fields))
        assert r.status_code == status, r.text
        return r.json()

    async def open(self, game="The Witcher 3"):
        self.game, self.since = game, self.world.clock.now
        await self.report()

    async def close(self, **fields):
        self.game = None
        await self.report(**fields)


@pytest.fixture
async def world(conn, google):
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, add_tasks, start=NOON, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "nudges", 0)
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def passes(world, minutes: float, *computers, step: int = 60):
    """Time goes by, with reports from these computers (the PC if none are named)."""
    left = round(minutes * 60)
    while left > 0:   # in longer steps at first, so that an evening doesn't take all day
        stride = 240 if left > 240 else min(step, left)
        left -= stride
        world.clock.advance(seconds=stride)
        for computer in computers or [world.pc]:
            await computer.report()
        await world.tick()


async def now(world) -> tuple[dict | None, dict | None]:
    """What the app shows: (session, question)."""
    r = (await world.phone.http.get("/v1/current")).json()
    if r["session"] is not None:
        assert set(r["session"]) == SESSION
    return r["session"], r["question"] and check_shape(r["question"])


async def reply(world, question, option, **fields) -> tuple[dict | None, dict | None]:
    r = await world.phone.post(question, option, **fields)
    assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
    return r.json()["session"], r.json()["question"]


async def asked(world) -> dict:
    """Start a game and get to "How long?"."""
    await world.pc.open()
    await passes(world, 0.5, step=30)
    _, q = await now(world)
    assert q["kind"] == "how_long"
    return q


async def ringing(world, option="60") -> dict:
    """Play until the time is up."""
    session, _ = await reply(world, await asked(world), option)
    await passes(world, (datetime.fromisoformat(session["ring_at"]) - world.clock.now).total_seconds() / 60)
    _, q = await now(world)
    assert (q["kind"], q["alert"]) == ("time_up", "ring")
    return q


def at(world, minutes=0) -> str:
    return (world.clock.now + timedelta(minutes=minutes)).strftime(UTC)


def pushed(world) -> list[str]:
    kinds = [p["data"]["type"] for p in world.pushes]
    world.pushes.clear()
    return kinds


async def nudges(world) -> list[tuple]:
    return await rows(world, "SELECT text, alert FROM questions WHERE kind = 'nudge' AND status = 'open' AND show_at <= %s"
                             " ORDER BY show_at", world.clock.now)


# ---------- the main path ----------

async def test_a_long_evening(world):
    started = at(world)
    await world.pc.open()
    assert await now(world) == (None, None)   # not before 20 seconds
    await passes(world, 0.5, step=30)
    assert pushed(world) == ["question"]
    session, q = await now(world)
    assert (q["text"], q["alert"], ids(q)) == ("Playing The Witcher 3. How long?", "normal", ["60", "120", "no_plan"])
    assert q["session_id"] == session["id"] and session == {
        "id": session["id"], "kind": "game", "state": "playing", "started_at": started, "heads_up_at": None, "ring_at": None,
        "ring_question_id": None, "chore": None, "snoozes_left": 0}

    session, q = await reply(world, q, "60")
    assert (q["kind"], q["allow_text"], ids(q), labels(q)[:2]) == ("pick_chore", True, ["task"], ["Laundry", "Water plants"])
    assert (session["heads_up_at"], session["ring_at"], session["chore"]) == (
        at(world, 50), at(world, 60), {"gid": "1", "name": "Laundry"})   # the first one, unless you pick
    early = session["ring_question_id"]
    gym = next(t for t in q["tasks"] if t["pick"]["label"] == "Gym")
    session, q = await reply(world, q, "task", task_gid=gym["gid"])
    assert q is None and session["chore"] == {"gid": "2", "name": "Gym"} and session["ring_at"] == at(world, 60)
    assert session["heads_up_at"] == at(world, 50) and session["ring_question_id"] != early

    # The phone fetches the ring early, and is still told when it's time.
    ring = await world.phone.get(session["ring_question_id"])
    pushed(world)
    await passes(world, 59)
    assert pushed(world) == [] and (await now(world))[1] is None
    await passes(world, 1)
    assert pushed(world) == ["question"]
    _, q = await now(world)
    assert q["id"] == ring["id"] and (q["text"], q["alert"], ids(q)) == (
        "Pause for Gym, then come back.", "ring", ["doing", "snooze", "not_this"])
    assert labels(q) == ["Gym"]

    session, q = await reply(world, q, "doing")
    assert (session["state"], session["ring_at"], q["kind"], q["text"], q["alert"]) == (
        "paused", None, "in_progress", "Paused for Gym", "silent")
    assert ids(q) == ["completed", "stop", "running"]
    await passes(world, 5)   # the game is still open on the PC
    session, q = await reply(world, q, "completed")
    assert (session["state"], session["chore"], q["kind"]) == ("playing", None, "how_long")
    assert await rows(world, "SELECT name FROM crossed_off") == [("Gym (60)",)]
    _, q = await reply(world, q, "120")
    assert "Gym" not in labels(q)


async def test_the_snoozes_and_then_every_15_minutes(world):
    q = await ringing(world)
    for minutes, left in ((15, 1), (5, 0), (15, 0), (15, 0)):
        if "snooze" in ids(q):
            session, _ = await reply(world, q, "snooze")
        else:   # none left, so it rings out instead
            assert ids(q) == ["doing", "not_this"]
            await passes(world, 5)
            session, _ = await now(world)
        assert (session["ring_at"], session["snoozes_left"]) == (at(world, minutes), left)
        assert (await world.phone.post(q, "snooze")).json()["status"] == "ignored"   # a second tap
        await passes(world, minutes)
        _, q = await now(world)
        assert q["kind"] == "time_up"


async def test_an_ignored_ring_counts_as_a_snooze(world):
    q = await ringing(world)
    pushed(world)
    await passes(world, 4)
    assert (await now(world))[1]["id"] == q["id"]
    await passes(world, 1)
    session, shown = await now(world)
    assert shown is None and (session["ring_at"], session["snoozes_left"]) == (at(world, 15), 1)
    assert pushed(world) == ["session"]   # so that the phone sets its alarm


async def rings(world, minutes: int) -> int:
    """How often it starts ringing in this time."""
    before, stop = set(), world.clock.now + timedelta(minutes=minutes)
    while world.clock.now < stop:
        await passes(world, 4, step=240)   # each ring lasts 5 minutes
        _, q = await now(world)
        if q is not None and q["kind"] == "time_up":
            before.add(q["id"])
    return len(before)


async def test_nobody_answers(world):
    """Asleep on the sofa in the afternoon, with the game open."""
    session, _ = await reply(world, await asked(world), "60")
    assert await rings(world, 180) == 3
    session, q = await now(world)
    assert (session["state"], session["ring_at"], q) == ("playing", None, None)
    await world.pc.close()   # and nothing about it when the game closes
    await passes(world, 12)
    assert (await now(world), await nudges(world)) == ((None, None), [])
    assert (await asked(world))["kind"] == "how_long"   # the next game asks again


async def test_an_answer_starts_the_count_again(world):
    q = await ringing(world)
    await passes(world, 21)   # one ignored, and the next is ringing
    session, _ = await reply(world, (await now(world))[1], "snooze")
    assert await rings(world, 180) == 3 and session["ring_at"] is not None


@pytest.mark.parametrize("why", ["quiet hours", "rest"])
async def test_asleep_at_night_with_the_game_open(world, why):
    """The time you picked still rings, but only that once."""
    await reply(world, await asked(world), "120")
    if why == "rest":
        assert (await world.phone.http.put("/v1/rest", json={"minutes": 600})).status_code == 200
    else:
        await put(world, "quiet_hours", {"start": "13:00", "end": "22:00"})
    assert await rings(world, 400) == 1
    assert (await now(world))[0]["ring_at"] is None


async def test_how_long_ignored(world):
    q = await asked(world)
    begun = world.clock.now
    await passes(world, 5)
    session, shown = await now(world)
    assert shown is None and (session["ring_at"], session["heads_up_at"], session["chore"]["name"]) == (
        (begun + timedelta(minutes=90)).strftime(UTC), None, "Laundry")
    await passes(world, 2)
    assert (await world.phone.post(q, "60")).json()["status"] == "ignored"
    await passes(world, 83)
    assert (await now(world))[1]["text"] == "Pause for Laundry, then come back."


async def test_no_plan_and_no_pick(world):
    session, q = await reply(world, await asked(world), "no_plan")
    assert q is None and session["ring_at"] == at(world, 90)


async def test_a_typed_chore(world):
    _, q = await reply(world, await asked(world), "60")
    session, _ = await reply(world, q, "task", text=" vacuum the   litter room ")
    assert session["chore"] == {"gid": None, "name": "vacuum the litter room"}
    await passes(world, 60)
    _, q = await reply(world, (await now(world))[1], "doing")
    assert (q["text"], ids(q)) == ("Paused for vacuum the litter room", ["done"])
    _, q = await reply(world, q, "done")
    assert q["kind"] == "how_long"


@pytest.mark.parametrize("how", ["closed", "stopped"])
async def test_no_chores_at_all(world, how):
    world.asana.tasks.clear()
    await world.sync()
    session, q = await reply(world, await asked(world), "60")
    assert (q["tasks"], q["allow_text"], session["chore"]) == ([], True, {"gid": None, "name": "a break"})
    await passes(world, 60)
    _, q = await now(world)
    assert (q["text"], q["tasks"]) == ("Pause and take a break, then come back.", [])
    if how == "closed":
        await world.pc.close()
        await passes(world, 1)
    else:
        world.pc.game = None
        await reply(world, q, "stopped")
    assert (await now(world))[1] is None   # there's no chore to remind you of


# ---------- what's blocking you ----------

async def blocked(world) -> dict:
    session, q = await reply(world, await ringing(world), "not_this")
    assert (q["kind"], q["session_id"]) == ("blocked_by", session["id"])
    return q


async def test_shower_first(world):
    session, q = await reply(world, await blocked(world), "shower")
    assert (session["state"], q["text"], ids(q)) == ("paused", "Shower first.", ["done"])
    _, q = await reply(world, q, "done")
    assert (q["kind"], q["text"]) == ("after_blocker", "Laundry now, or in 1 or 2 hours?")
    session, q = await reply(world, q, "60")
    assert q is None and (session["state"], session["ring_at"], session["chore"]["name"]) == ("playing", at(world, 60), "Laundry")
    await passes(world, 60)
    # One question per break: another Not this keeps it for the next.
    session, q = await reply(world, (await now(world))[1], "not_this")
    assert q is None and (session["ring_at"], session["chore"]["name"]) == (at(world, 90), "Laundry")


async def test_shower_then_the_chore_now(world):
    _, q = await reply(world, await blocked(world), "shower")
    _, q = await reply(world, q, "done")
    session, q = await reply(world, q, "now")
    assert (session["state"], q["text"]) == ("paused", "Paused for Laundry")


async def test_another_chore_first(world):
    _, q = await reply(world, await blocked(world), "other", task_gid="4")
    assert q["text"] == "Water plants first."
    _, q = await reply(world, q, "completed")
    assert q["text"] == "Laundry now, or in 1 or 2 hours?"


async def test_hungry(world):
    session, q = await reply(world, await blocked(world), "hungry")
    assert q is None and (session["ring_at"], session["chore"]["name"]) == (at(world, 30), "Laundry")
    await passes(world, 30)
    assert (await now(world))[1]["kind"] == "time_up"


@pytest.mark.parametrize("option", ["tired", "out"])
async def test_tired_is_for_the_rest_of_the_game(world, option):
    session, q = await reply(world, await blocked(world), option)
    assert session["ring_at"] is None and (q["kind"] if q else None) == ("tiny_task" if option == "tired" else None)
    await passes(world, 60, step=60)
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'how_long'") == [(1,)]
    await world.pc.close()
    await passes(world, 11)
    await world.pc.open()   # the next game is a new one, and you're asked about it once you're rested or back
    held = {"tired": 180, "out": 120}[option]
    await passes(world, held - 80)
    assert (await now(world))[1] is None
    await passes(world, 10)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_a_tiny_task_in_a_game(world):
    _, q = await reply(world, await blocked(world), "tired")
    session, q = await reply(world, q, "doing")
    assert session["state"] == "paused"
    session, q = await reply(world, q, "completed")
    assert (session["state"], q) == ("playing", None)


@pytest.mark.parametrize("how", ["tapped", "ignored"])
async def test_not_today_brings_another_chore_in_90_minutes(world, how):
    q = await blocked(world)
    if how == "tapped":
        await reply(world, q, "not_today")
    else:
        await passes(world, 1)
    session, _ = await now(world)
    assert (session["ring_at"], session["chore"]["name"]) == (at(world, 90), "Water plants")


async def im_free(world, option) -> None:
    """Ask for a chore during the game, and give this answer to it."""
    q = (await world.phone.http.post("/v1/free", json={})).json()["question"]
    if option != "doing":
        _, q = await reply(world, q, "not_this")
    await reply(world, q, option)


@pytest.mark.parametrize("option, ring", [("hungry", 120), ("not_today", 120), ("out", 130), ("tired", 190)])
async def test_a_chore_you_asked_for_in_a_game_keeps_its_ring(world, option, ring):
    """You'll play for 2 hours, and tap "I'm free" after 10 minutes. The ring only moves if you're out or tired for longer."""
    await reply(world, await asked(world), "120")
    start = world.clock.now
    await passes(world, 10)
    await im_free(world, option)
    session, _ = await now(world)
    assert datetime.fromisoformat(session["ring_at"]) == start + timedelta(minutes=ring)
    await passes(world, ring - 11)
    assert (q := (await now(world))[1]) is None or q["alert"] != "ring"
    await passes(world, 1)
    assert (await now(world))[1]["kind"] == "time_up"


async def test_a_ring_that_moves_does_not_move_into_the_night(world):
    """Planned for 10 PM, and at 9:50 PM you're tired for 3 hours."""
    await world.tick(hours=9)
    await reply(world, await asked(world), "60")
    await passes(world, 50)
    await im_free(world, "tired")
    session, _ = await now(world)
    assert datetime.fromisoformat(session["ring_at"]) == NOON + timedelta(hours=20, minutes=30)   # quiet hours end


@pytest.mark.parametrize("option, minutes", [("shower", 60), ("doing", 60), ("hungry", 30), ("tired", 180), ("out", 120)])
async def test_a_chore_you_asked_for_in_a_game_holds_its_ring(world, option, minutes):
    """You tapped "I'm free" with the game still on, and the ring for another chore was 5 minutes away."""
    await reply(world, await asked(world), "60")
    await passes(world, 55)
    await im_free(world, option)
    for _ in range(minutes // 5 - 1):
        await passes(world, 5)
        session, q = await now(world)
        assert q is None or q["alert"] != "ring"
        assert session["ring_at"] is None or session["ring_at"] >= at(world)


async def test_a_game_never_offers_what_is_past_due(world):
    """Each of today's chores once, then a break."""
    async with world.pool.connection() as c:
        await c.execute("UPDATE tasks SET completed_at = now()")
    world.asana.tasks.clear()
    world.asana.add("20", "Dust (10)", due_on="2026-12-09")
    world.asana.add("21", "Paint (20)", due_on=DAY)
    world.asana.add("22", "Sweep (30)", due_on=DAY)
    await world.sync()
    q, rang = await ringing(world, "60"), []
    for _ in range(3):
        rang.append(q["text"])
        _, q = await reply(world, q, "not_this")
        await reply(world, q, "not_today")
        await passes(world, 91)
        _, q = await now(world)
    assert rang == ["Pause for Paint, then come back.", "Pause for Sweep, then come back.",
                    "Pause and take a break, then come back."]


async def test_a_chore_that_runs_by_itself(world):
    _, q = await reply(world, await ringing(world), "doing")
    _, q = await reply(world, q, "running")
    assert q["kind"] == "how_long"   # back to the game, with the laundry's own reminders going
    assert await rows(world, "SELECT kind FROM workflows WHERE closed_at IS NULL") == [("laundry",)]


# ---------- closing the game ----------

async def test_closed_early(world):
    _, q = await reply(world, await asked(world), "60")
    await passes(world, 20)
    pushed(world)
    await world.pc.close()
    assert pushed(world) == [] and (await now(world))[0]["state"] == "playing"   # maybe you only looked something up
    await passes(world, 0.5, step=30)
    assert pushed(world) == ["session_closed"] and (await now(world))[0]["state"] == "closed"
    await passes(world, 9)
    assert await nudges(world) == []
    await passes(world, 1)
    assert await now(world) == (None, (await now(world))[1]) and pushed(world) == ["session", "question"]
    assert await nudges(world) == [("Done playing? Time for Laundry.", "normal")]
    await passes(world, 60)
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'") == [(1,)]   # once


async def test_back_within_10_minutes(world):
    session, _ = await reply(world, await asked(world), "60")
    await passes(world, 20)
    await world.pc.close()
    await passes(world, 8)
    pushed(world)
    await world.pc.open()
    again, q = await now(world)
    assert (again["id"], again["state"], again["ring_at"], q) == (session["id"], "playing", session["ring_at"], None)
    await passes(world, 1)
    await passes(world, 31)
    assert (await now(world))[1]["kind"] == "time_up"


async def test_the_time_ran_out_while_it_was_closed(world):
    session, _ = await reply(world, await asked(world), "60")
    await passes(world, 56)
    await world.pc.close()
    await passes(world, 0.5, step=30)
    await passes(world, 8)
    assert (await now(world))[1] is None   # nothing rings without a game
    await world.pc.open()
    assert (await now(world))[1]["id"] == session["ring_question_id"]


async def test_the_phone_rang_by_itself_while_it_was_closed(world):
    session, _ = await reply(world, await asked(world), "60")
    await passes(world, 56)
    await world.pc.close()
    await passes(world, 0.5, step=30)
    await passes(world, 5)
    session, q = await reply(world, session["ring_question_id"], "doing")
    assert (session["state"], q["text"]) == ("paused", "Paused for Laundry")
    _, q = await reply(world, q, "completed")
    assert q is None   # you're not playing
    await passes(world, 11)
    assert await now(world) == (None, None) and await nudges(world) == []


@pytest.mark.parametrize("step", ["time_up", "blocked_by"])
async def test_closed_while_it_rings_or_asks(world, step):
    q = await ringing(world)
    if step == "blocked_by":
        await reply(world, q, "not_this")
    await world.pc.close()
    await passes(world, 0.5, step=30)
    assert await nudges(world) == [("Laundry?", "silent")]
    await world.pc.open()   # and back: it asks again in 5 minutes
    session, q = await now(world)
    assert q is None and session["ring_at"] == at(world, 5) and await nudges(world) == []


async def test_closed_while_it_rings_for_good(world):
    await ringing(world)
    await world.pc.close()
    await passes(world, 12)
    assert await now(world) == (None, (await now(world))[1]) and await nudges(world) == [("Laundry?", "silent")]


async def test_closed_at_how_long(world):
    await asked(world)
    await world.pc.close()
    await passes(world, 2)
    assert (await now(world))[1] is None
    await world.pc.open()
    assert (await now(world))[1]["kind"] == "how_long"
    await world.pc.close()
    await passes(world, 11)
    assert await now(world) == (None, None) and await nudges(world) == []   # no chore was named


async def test_closed_while_you_eat(world):
    await reply(world, await blocked(world), "hungry")
    await world.pc.close()
    await passes(world, 29)
    assert await nudges(world) == []
    await passes(world, 1)
    assert await nudges(world) == [("Done playing? Time for Laundry.", "normal")]


async def test_a_quick_look_at_something_else_changes_nothing(world):
    session, _ = await reply(world, await asked(world), "60")
    pushed(world)
    for _ in range(5):
        await world.pc.close()
        world.clock.advance(seconds=10)
        await world.pc.open()
        await passes(world, 1)
    assert pushed(world) == [] and (await now(world))[0] == session


async def test_a_game_closed_before_20_seconds_leaves_no_trace(world):
    await world.pc.open()
    world.clock.advance(seconds=5)
    await world.pc.close()
    await passes(world, 11)
    assert await now(world) == (None, None) and pushed(world) == []


async def test_the_pc_shuts_down_right_after_the_game(world):
    await reply(world, await asked(world), "60")
    pushed(world)
    world.clock.advance(seconds=3)
    await world.pc.close(stopping=True)
    for _ in range(100):   # at once, though after the reply: there may be no later
        if world.pushes:
            break
        await asyncio.sleep(0.02)
    assert pushed(world) == ["session_closed"]


async def test_only_the_watcher_stops(world):
    session, _ = await reply(world, await asked(world), "60")
    await world.pc.report(stopping=True)   # with the game still in front
    for _ in range(9):
        await world.tick(minutes=1)
    assert (await now(world))[0] == session   # the plan stands
    world.pc.start_watcher()
    await world.pc.report()
    assert (await now(world))[0] == session
    for _ in range(11):
        await world.tick(minutes=1)
    assert (await now(world))[0] is None


async def test_the_pc_was_off_over_the_deadline(world):
    await reply(world, await asked(world), "60")
    await passes(world, 50)
    pushed(world)
    await world.tick(hours=3)
    assert pushed(world) == ["session"] and await now(world) == (None, None)   # nothing old rings
    assert await nudges(world) == []
    assert labels((await world.phone.http.get("/v1/tasks")).json())[0] == "Laundry"


async def test_the_pc_slept_with_the_game_open(world):
    session, _ = await reply(world, await asked(world), "60")
    world.clock.advance(hours=3)
    world.pc.since = world.clock.now
    await world.pc.report()   # the watcher wakes first
    await passes(world, 0.5, step=30)
    again, q = await now(world)
    assert again["id"] != session["id"] and q["kind"] == "how_long"


# ---------- staying quiet ----------

async def test_not_in_quiet_hours_but_a_plan_still_rings(world):
    await put(world, "quiet_hours", {"start": "12:30", "end": "14:00"})
    await reply(world, await asked(world), "60")
    await passes(world, 60)
    _, q = await now(world)
    assert q["kind"] == "time_up"
    _, q = await reply(world, q, "doing")
    session, q = await reply(world, q, "completed")
    assert (session, q) == (None, None)   # no new question
    await passes(world, 61)
    assert (await now(world))[1]["kind"] == "how_long"   # once they end


async def test_no_plan_does_not_ring_in_quiet_hours(world):
    await put(world, "quiet_hours", {"start": "13:00", "end": "14:00"})
    session, _ = await reply(world, await asked(world), "no_plan")
    assert session["ring_at"] == "2026-12-12T20:00:00Z"


async def test_no_plan_does_not_ring_in_a_rest_that_began_since(world):
    session, _ = await reply(world, await asked(world), "no_plan")
    await passes(world, 60)
    until = (await world.phone.http.put("/v1/rest", json={"minutes": 120})).json()["rest_until"]
    await passes(world, 30)
    session, q = await now(world)
    assert q is None and session["ring_at"] == until


async def test_not_while_you_do_a_chore(world):
    q = await world.phone.answer(await nudge(world), "doing")
    await world.pc.open()
    await passes(world, 2)
    assert (await now(world))[1]["id"] == q["id"]
    await world.phone.answer(q, "completed")
    await passes(world, 1)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_ordinary_nudges_wait_for_the_game_to_end(world):
    await put(world, "nudges", 1)
    await put(world, "nudge_again_minutes", 1000)
    await put(world, "explore_percent", 0)
    await reply(world, await asked(world), "120")
    await passes(world, 100)
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'") == [(0,)]
    await world.pc.close()
    await passes(world, 11)
    assert len(await nudges(world)) == 1
    await passes(world, 80)   # and the clock starts over when it ends
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'nudge'") == [(1,)]


async def test_a_nudge_that_was_showing_goes_away(world):
    q = await nudge(world)
    await asked(world)
    assert (await world.phone.get(q["id"]))["status"] == "replaced"


async def test_an_app_that_cannot_show_it_yet(world):
    """It then nudges you as before, in a game too."""
    await connect(world, ["nudge"])
    await world.pc.open()
    await passes(world, 5)
    assert await now(world) == (None, None)
    await put(world, "nudges", 1)
    await put(world, "explore_percent", 0)
    await passes(world, 1)
    session, q = await now(world)
    assert session is None and q["kind"] == "nudge"


async def test_a_phone_that_is_gone_is_not_asked_about_the_next_game(world, google):
    google.status = 404
    await world.pc.open()
    await passes(world, 1)
    assert await rows(world, "SELECT count(*) FROM phone") == [(0,)]
    await passes(world, 5)   # that question runs out
    await put(world, "session_gap_minutes", 0)
    await world.pc.open("notepad.exe")
    await passes(world, 2)
    await world.pc.open()
    await passes(world, 2)
    assert await world.asked("how_long") == []


async def test_a_restart_waits_for_the_ring(world):
    """The updater asks before it restarts the assistant."""
    async def restart_ok():
        return (await world.http["updater"].get("/v1/restart-ok")).json()
    await reply(world, await asked(world), "60")
    assert await restart_ok() == {"ok": True}
    await passes(world, 46)
    assert await restart_ok() == {"ok": False, "after": at(world, 15)}
    await passes(world, 14)
    assert (await now(world))[1]["kind"] == "time_up" and await restart_ok() == {"ok": False, "after": at(world, 1)}


async def test_an_error_while_pushing_does_not_reach_the_watcher(world, monkeypatch):
    async def breaks(now):
        raise RuntimeError("boom")
    monkeypatch.setattr(world.parts.service.pusher, "run", breaks)
    assert (await world.pc.report())["ok"] is True
    await asyncio.sleep(0.2)   # it's pushed after the reply
    (said,) = await world.asked("notice")
    assert "RuntimeError" in said and "boom" not in said


# ---------- chores that change meanwhile ----------

def crossed_off_in_asana(world, gid: str):
    world.asana.tasks[gid].update(completed=True, completed_at=world.clock.now.isoformat())


async def test_the_chore_gets_crossed_off_before_the_ring(world):
    session, _ = await reply(world, await asked(world), "60")
    crossed_off_in_asana(world, "1")
    await world.sync()
    pushed(world)
    await passes(world, 1)
    after, _ = await now(world)
    assert after["chore"]["name"] == "Water plants" and after["ring_at"] == session["ring_at"]
    assert after["heads_up_at"] == session["heads_up_at"] and pushed(world) == ["session"]


async def test_the_chore_gets_crossed_off_while_it_rings(world):
    await ringing(world)
    crossed_off_in_asana(world, "1")
    await world.sync()
    await passes(world, 1)
    assert (await now(world))[1]["kind"] == "how_long"   # that was the break


async def test_done_is_never_pressed(world):
    await reply(world, await ringing(world), "doing")
    await passes(world, 59)
    assert (await now(world))[0]["state"] == "paused"
    await passes(world, 1)
    session, q = await now(world)
    assert (session["state"], q["kind"]) == ("playing", "how_long")


# ---------- answers from a phone that was offline ----------

async def test_stopped(world):
    q = await ringing(world)
    world.pc.game = None
    session, q = await reply(world, q, "stopped")
    assert (session, q) == (None, None) and await nudges(world) == [("Laundry?", "silent")]


async def test_a_late_snooze_counts_from_the_tap(world):
    q = await ringing(world)
    tapped = world.clock.now
    await passes(world, 3)
    session, _ = await reply(world, q, "snooze", at=tapped)
    assert session["ring_at"] == (tapped + timedelta(minutes=15)).strftime(UTC)


async def test_the_same_answer_twice(world):
    q = await asked(world)
    id = str(uuid4())
    first = (await world.phone.post(q, "60", answer_id=id)).json()
    assert (await world.phone.post(q, "60", answer_id=id)).json() == first
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'time_up'") == [(1,)]


async def test_answers_that_make_no_sense(world):
    q = await asked(world)
    for option in ("working", "task", "stopped", "240"):
        assert (await world.phone.post(q, option)).status_code == 400
    _, q = await reply(world, q, "60")
    assert (await world.phone.post(q, "task")).status_code == 400   # no chore named
    assert (await world.phone.post(q, "task", task_gid="999")).status_code == 400


async def test_the_push_fails_and_is_tried_again(world, google):
    google.status = 503
    await reply(world, await asked(world), "60")
    await world.pc.close()
    await passes(world, 1)
    assert pushed(world) == []
    google.status = 200
    await passes(world, 0.5, step=30)
    assert pushed(world) == ["session_closed"]


# ---------- two computers ----------

@pytest.fixture
async def laptop(world):
    async with world.pool.connection() as c:
        key = await keys.new(c, "watcher", "laptop")
    async with httpx.AsyncClient(base_url=world.http["watcher"].base_url, headers={"Authorization": f"Bearer {key}"}) as http:
        yield Computer(world, http)


async def test_the_laptop_does_not_end_the_pcs_game(world, laptop):
    session, _ = await reply(world, await asked(world), "60")
    await passes(world, 30, world.pc, laptop)
    assert (await now(world))[0] == session
    await world.pc.close()
    await laptop.open("Stardew Valley")   # the same sitting, on another computer
    await passes(world, 5, world.pc, laptop)
    assert (await now(world))[0] == session
    await laptop.close(stopping=True)
    assert (await now(world))[0]["state"] == "closed"


async def test_a_laptop_that_goes_silent_does_not_hold_a_game_open(world, laptop):
    await laptop.open()
    await passes(world, 1, world.pc, laptop)
    await reply(world, (await now(world))[1], "60")
    await passes(world, 13)   # its lid is shut, and only the PC reports
    assert (await now(world))[0] is None


async def test_reports_from_both_at_once(world, laptop):
    await world.pc.open()
    await laptop.open()
    world.clock.advance(seconds=30)
    await asyncio.gather(*(c.report() for c in (world.pc, laptop) * 5))
    assert await rows(world, "SELECT count(*) FROM sessions") == [(1,)]
    assert await rows(world, "SELECT count(*) FROM questions") == [(1,)]


# ---------- the reports themselves ----------

async def test_an_old_report_is_ignored(world):
    await world.pc.open()
    late = world.pc.body()
    await world.pc.close()
    assert (await world.pc.http.post("/v1/state", json=late)).json()["ok"] is True
    assert await rows(world, "SELECT front_kind, seq FROM watchers") == [("browser", 2)]
    world.pc.start_watcher()   # a new run counts from the start
    await world.pc.open()
    assert await rows(world, "SELECT front_kind, seq FROM watchers") == [("game", 1)]


@pytest.mark.parametrize("hours", [-5, 5])
async def test_the_pcs_clock_is_off(world, hours):
    skew = timedelta(hours=hours)
    def stamp(ago):
        return (world.clock.now + skew - timedelta(seconds=ago)).strftime(UTC)
    front = {"kind": "game", "program": "x.exe", "name": "X", "site": None, "since": stamp(600)}
    await world.pc.report(sent_at=stamp(0), front=front)
    assert (await now(world))[0]["started_at"] == at(world, -10)


async def test_names_of_anything_but_a_game_are_dropped(world):
    front = {"kind": "browser", "program": "firefox.exe", "name": "Private page", "site": "mybank.example", "since": at(world)}
    await world.pc.report(front=front, playing=[{"site": "mybank.example", "in_front": True, "since": at(world)}])
    ((*row,),) = await rows(world, "SELECT * FROM watchers")
    assert not any(word in str(row) for word in ("Private", "mybank", "firefox"))


@pytest.mark.parametrize("fields", [
    {"run_id": "x"}, {"seq": -1}, {"seq": None}, {"seq": "5"}, {"seq": 2**60}, {"sent_at": "yesterday"}, {"stopping": 1},
    {"front": None}, {"front": "game"}, {"front": {"kind": "movie", "since": "2026-12-12T18:00:00Z"}},
    {"front": {"kind": ["game"], "since": "2026-12-12T18:00:00Z"}}, {"front": {"kind": "game", "since": None}},
    {"front": {"kind": "game", "name": 5, "since": "2026-12-12T18:00:00Z"}},
    {"front": {"kind": "game", "name": "x" * 201, "since": "2026-12-12T18:00:00Z"}},
])
async def test_bad_reports(world, fields):
    assert (await world.pc.report(status=400, **fields))["error"]["code"] == "bad_field"
    assert await rows(world, "SELECT count(*) FROM watchers") == [(0,)]


async def test_a_game_without_a_name(world):
    await world.pc.report(front={"kind": "game", "program": "x.exe", "name": None, "since": at(world, -1)})
    assert (await now(world))[1]["text"] == "How long will you play?"


async def test_only_the_watchers_key(world):
    for part in ("app", "plugin"):
        assert (await world.http[part].post("/v1/state", json={})).status_code == 403
        assert (await world.http[part].get("/v1/watcher/settings")).status_code == 403


# ---------- what it looks for ----------

async def test_the_watchers_settings(world):
    get = world.http["watcher"].get
    first = (await get("/v1/watcher/settings")).json()
    assert {k: v for k, v in first.items() if k != "version"} == {
        "poll_seconds": 5, "report_seconds": 30, "game_programs": [], "ignored_programs": [], "video_sites": ["youtube.com"],
        "blocked_sites": [], "blocked_programs": [], "blocked_words": []}
    assert (await world.pc.report())["settings_version"] == first["version"]
    async with world.pool.connection() as c:
        assert await watcher.run(c, ["add", "game_programs", "My", "Game.EXE"]) == "Added to game_programs: my game.exe"
        await watcher.run(c, ["add", "game_programs", "my game.exe"])
    second = (await get("/v1/watcher/settings")).json()
    assert second["game_programs"] == ["my game.exe"] and second["version"] != first["version"]
    assert (await world.pc.report())["settings_version"] == second["version"]
    async with world.pool.connection() as c:
        assert (await watcher.run(c, [])).splitlines()[0] == "game_programs: my game.exe"
        assert await watcher.run(c, ["remove", "game_programs", "my game.exe"]) == "Removed from game_programs: my game.exe"
        assert await watcher.run(c, ["remove", "game_programs", "x"]) == "game_programs doesn't have x."
        for wrong in (["add"], ["add", "games", "x"], ["add", "game_programs"], ["add", "game_programs", " "], ["--help"]):
            assert "python -m assistant.watcher add" in await watcher.run(c, wrong)
        assert await watcher.run(c, ["add", "blocked_words", "x" * 201]) == "That's too long."
    assert (await get("/v1/watcher/settings")).json() == first


async def test_a_chore_that_runs_by_itself_is_done_while_you_play(world):
    """The game's own questions and chores leave its reminder alone. Only your answer ends it."""
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    doing = await world.phone.answer(await nudge(world, "Bread machine"), "doing")
    await world.phone.answer(doing, "running")
    await world.tick(minutes=121)
    _, reminder = await now(world)
    assert reminder["text"] == "Bread machine should be done by now."
    await reply(world, await asked(world), "60")
    _, q = await now(world)
    await reply(world, q, "task", task_gid="2")
    await passes(world, 60)
    _, q = await now(world)
    _, doing = await reply(world, q, "doing")
    assert doing["text"] == "Paused for Gym"
    assert (await now(world))[1]["id"] == reminder["id"]
    await reply(world, reminder, "completed")
    assert (await now(world))[1]["id"] == doing["id"]


# ---------- answers that arrive after the question ran out ----------

async def late(world, question, option, minutes, **fields):
    """You tap now, with no signal. The answer arrives when it's back."""
    tapped = world.clock.now
    await passes(world, minutes)
    return await world.phone.post(question, option, at=tapped, **fields)


async def test_doing_it_with_no_signal(world):
    q = await ringing(world)
    r = (await late(world, q, "doing", 8)).json()
    assert (r["status"], r["session"]["state"], r["question"]["kind"]) == ("accepted", "paused", "in_progress")
    assert await rings(world, 40) == 0


async def test_how_long_with_no_signal(world):
    """It had made a plan of its own by then. What you chose takes its place, from when you tapped."""
    q, ends = await asked(world), at(world, 60)
    r = (await late(world, q, "60", 7)).json()
    assert (r["status"], r["session"]["ring_at"], r["question"]["kind"]) == ("accepted", ends, "pick_chore")
    await passes(world, 53)
    assert (await now(world))[1]["kind"] == "time_up"


async def test_a_chore_picked_with_no_signal(world):
    session, q = await reply(world, await asked(world), "60")
    r = (await late(world, q, "task", 15, task_gid="2")).json()
    assert (r["status"], r["session"]["ring_at"], r["session"]["chore"]["name"]) == ("accepted", session["ring_at"], "Gym")


async def test_stop_for_now_with_no_signal(world):
    """You were back in the game within the hour, and only the signal wasn't."""
    _, doing = await reply(world, await ringing(world), "doing")
    await passes(world, 58)
    r = (await late(world, doing, "stop", 10)).json()
    assert (r["status"], r["session"]["state"], r["question"]["kind"]) == ("accepted", "playing", "how_long")


@pytest.mark.parametrize("why", [None, "rest", "quiet hours", "hungry"])
async def test_stop_for_now_arrives_when_it_should_be_quiet(world, why):
    """It had set a ring by then. That's gone, and "How long?" waits until it's fine to ask."""
    _, doing = await reply(world, await ringing(world), "doing")   # at 13:00
    await passes(world, 50)
    tapped = world.clock.now
    await passes(world, 20)
    session, _ = await now(world)
    assert session["ring_at"] is not None
    if why == "rest":
        assert (await world.phone.http.put("/v1/rest", json={"minutes": 60})).status_code == 200
    elif why == "quiet hours":
        await put(world, "quiet_hours", {"start": "14:00", "end": "15:10"})
    elif why == "hungry":
        await put(world, "nudge_hold", {"until": at(world, 60), "reason": "hungry"})
    r = await world.phone.post(doing, "stop", at=tapped)
    assert (r.status_code, r.json()["status"]) == (200, "accepted")
    if why is not None:
        assert r.json()["question"] is None
        await passes(world, 40)
        assert await now(world) == (None, None)
        await passes(world, 22)
    session, q = await now(world)
    assert (session["ring_at"], q["kind"]) == (None, "how_long")
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'time_up' AND status = 'open'") == [(0,)]


async def test_stop_for_now_arrives_while_it_asks_how_long(world):
    """You've started a rest, so it takes the question back until that's over."""
    _, doing = await reply(world, await ringing(world), "doing")
    await passes(world, 58)
    tapped = world.clock.now
    await passes(world, 4)
    assert (await now(world))[1]["kind"] == "how_long"
    assert (await world.phone.http.put("/v1/rest", json={"minutes": 60})).status_code == 200
    r = (await world.phone.post(doing, "stop", at=tapped)).json()
    assert (r["status"], r["question"]) == ("accepted", None)
    assert await now(world) == (None, None)
    await passes(world, 62)
    session, q = await now(world)
    assert (session["ring_at"], q["kind"]) == (None, "how_long")
    assert await rows(world, "SELECT count(*) FROM questions WHERE kind = 'time_up' AND status = 'open'") == [(0,)]


@pytest.mark.parametrize("option", ["snooze", "doing"])
async def test_an_answer_that_arrives_hours_late(world, option):
    """The game is still open, but it's the middle of the night by now."""
    q, tapped = await ringing(world), world.clock.now
    await passes(world, 61)
    session, _ = await now(world)
    assert (await world.phone.post(q, option, at=tapped)).json()["status"] == "ignored"
    assert (await now(world))[0] == session


async def test_the_same_late_answer_again(world):
    q, id = await ringing(world), str(uuid4())
    tapped = world.clock.now
    first = (await late(world, q, "snooze", 8, answer_id=id)).json()
    assert first["session"]["ring_at"] == (tapped + timedelta(minutes=15)).strftime(UTC)
    assert first["session"]["snoozes_left"] == 1   # the ring that you did answer took no other
    await passes(world, 1)
    assert (await world.phone.post(q, "snooze", at=tapped, answer_id=id)).json() == first
    assert (await world.phone.post(q, "snooze", at=tapped)).json()["status"] == "ignored"   # from another phone
    assert (await now(world))[0]["ring_at"] == first["session"]["ring_at"]


async def test_no_signal_for_all_three_rings(world):
    """Nobody seemed to be there, so it had gone quiet. You were, so it asks again after the chore."""
    q = await ringing(world)
    r = (await late(world, q, "doing", 50)).json()
    assert (r["status"], r["session"]["state"]) == ("accepted", "paused")
    _, after = await reply(world, r["question"], "stop")
    assert after["kind"] == "how_long"


@pytest.mark.parametrize("days", [3, -3])
async def test_a_wrong_clock_after_the_question_ran_out(world, days):
    """Nothing says that you tapped in time, so what follows from no answer stays."""
    q = await ringing(world)
    await passes(world, 8)
    session, _ = await now(world)
    r = await world.phone.post(q, "doing", at=world.clock.now + timedelta(days=days))
    assert r.json()["status"] == "ignored" and (await now(world))[0] == session


async def test_a_clock_that_is_a_little_off(world):
    q = await ringing(world)
    tapped = world.clock.now - timedelta(seconds=40)   # before it rang, by the phone
    await passes(world, 8)
    assert (await world.phone.post(q, "doing", at=tapped)).json()["status"] == "accepted"


async def test_a_late_answer_does_not_undo_what_you_said_since(world):
    q, tapped = await ringing(world), world.clock.now
    await passes(world, 20)
    _, again = await now(world)
    session, _ = await reply(world, again, "snooze")
    r = (await world.phone.post(q, "doing", at=tapped)).json()
    assert (r["status"], r["session"]) == ("ignored", session)


@pytest.mark.parametrize("closed", ["for now", "for good"])
async def test_the_game_closed_before_the_answer_arrived(world, closed):
    q, tapped = await ringing(world), world.clock.now
    await passes(world, 6)
    await world.pc.close()
    await passes(world, 2 if closed == "for now" else 15)
    assert (await world.phone.post(q, "snooze", at=tapped)).json()["status"] == "ignored"
    assert await rings(world, 30) == 0
