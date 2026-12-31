"""Questions and answers, as the app sees them: every flow in the spec, over real HTTP."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from assistant import completion, pick, settings, views
from assistant.questions import Answer, Chore, Questions
from tests.live import live_world

DAY = "2026-12-12"
UTC = "%Y-%m-%dT%H:%M:%SZ"
QUESTION = {"id", "kind", "status", "session_id", "alert", "text", "options", "tasks", "allow_text",
            "created_at", "expires_at"}
TASK = {"gid", "name", "minutes", "minutes_done", "due_on", "first_due_on", "self_running", "subtasks", "pick", "url", "blocked", "can_start", "at_home"}


def add_tasks(asana):
    asana.add("1", "Laundry (20)", due_on=DAY)
    asana.add("2", "Gym (60)", due_on=DAY)
    asana.add("3", "Research (120)", "Subtasks:\n- [ ] study (30x2)\n- [ ] read (30)", due_on=DAY)
    asana.add("4", "Water plants (5)", due_on=DAY)
    asana.add("5", "Someday", due_on=DAY)   # no estimate, so it's never offered


class Phone:
    """The app: it shows a question and sends answers."""

    def __init__(self, world):
        self.world, self.http = world, world.http["app"]

    async def current(self) -> dict | None:
        r = await self.http.get("/v1/current")
        assert r.status_code == 200 and set(r.json()) == {"session", "question"} and r.json()["session"] is None
        q = r.json()["question"]
        if q is not None:
            check_shape(q)
        return q

    async def get(self, id) -> dict:
        r = await self.http.get(f"/v1/questions/{id}")
        assert r.status_code == 200, r.text
        return check_shape(r.json())

    async def post(self, question: dict | str, option: str, *, at: datetime | None = None, **fields):
        id = question if isinstance(question, str) else question["id"]
        body = {"answer_id": str(uuid4()), "option": option, "task_gid": None, "subtask": None, "task_gids": [],
                "change_ids": [], "text": None, "answered_at": (at or self.world.clock.now).strftime(UTC), **fields}
        return await self.http.post(f"/v1/questions/{id}/answer", json=body)

    async def answer(self, question, option, status="accepted", **fields) -> dict | None:
        """Answer, and return the next question."""
        r = await self.post(question, option, **fields)
        assert r.status_code == 200, r.text
        assert set(r.json()) == {"status", "session", "question"} and r.json()["status"] == status
        return r.json()["question"] and check_shape(r.json()["question"])


def check_shape(q: dict) -> dict:
    assert set(q) == QUESTION
    UUID(q["id"])
    assert q["alert"] in ("normal", "silent") and q["status"] in ("open", "answered", "replaced", "expired")
    for moment in filter(None, (q["created_at"], q["expires_at"])):
        datetime.strptime(moment, UTC)
    assert q["options"] and all(set(o) == {"id", "label"} for o in q["options"])
    assert [o["label"] for o in q["options"]].count("Dismiss") == 1, f"no way out of {q['text']}"
    for t in q["tasks"]:
        assert set(t) == TASK and set(t["pick"]) == {"label", "minutes", "subtask", "block_minutes"}
    return q


def ids(q: dict) -> list[str]:
    """What it offers besides `dismiss`, which `check_shape` looks for on every question."""
    return [o["id"] for o in q["options"] if o["id"] != "dismiss"]


def labels(q: dict) -> list[str]:
    return [t["pick"]["label"] for t in q["tasks"]]


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks) as w:
        w.phone = Phone(w)
        yield w


async def suggest(world, name="Laundry", **kw) -> str:
    """Suggest the chore with this name, without the phone having read it. Which one it suggests by itself is up to the
    model. Returns the question's id."""
    now, questions = world.clock.now, world.parts.service.questions
    async with world.pool.connection() as c:
        unit = next(u for u in await pick.due_today(c, now, world.parts.service.tz) if u.name == name)
        cur = await c.execute("INSERT INTO suggestions (rule, subject_key, sent_at, text, task_id) VALUES ('app', %s, %s, '', %s)"
                              " RETURNING id", (unit.subject_key, now, unit.task["id"]))
        suggestion = (await cur.fetchone())["id"]
        async with questions.alone(c):
            return str(await questions.ask(c, "nudge", Chore.of(unit), views.phrase(unit), now,
                                           **{"snoozes_left": 2, "suggestion_id": suggestion, **kw}))


async def nudge(world, name="Laundry", **kw) -> dict:
    """The same, as the phone reads it."""
    return await world.phone.get(await suggest(world, name, **kw))


async def rows(world, sql, *args) -> list[tuple]:
    async with world.pool.connection() as c:
        cur = await c.execute(sql, args)
        return [tuple(r.values()) for r in await cur.fetchall()]


async def held_minutes(world) -> int | None:
    async with world.pool.connection() as c:
        until = await settings.held_until(c)
    return until and round((until - world.clock.now).total_seconds() / 60)


# ---------- the nudge ----------

async def test_nothing_to_show(world):
    assert await world.phone.current() is None


async def test_a_nudge_as_the_app_reads_it(world):
    q = await nudge(world)
    assert q == await world.phone.current()
    assert (q["kind"], q["alert"], q["text"], q["status"]) == ("nudge", "normal", "Start laundry?", "open")
    assert q["options"] == [{"id": "doing", "label": "Doing it"}, {"id": "snooze", "label": "Snooze"},
                            {"id": "not_this", "label": "Not this"}, {"id": "dismiss", "label": "Dismiss"}]
    assert q["tasks"] == [{
        "gid": "1", "name": "Laundry", "minutes": 20, "minutes_done": 0, "due_on": DAY, "first_due_on": DAY,
        "self_running": True, "blocked": False, "can_start": True, "at_home": True, "subtasks": [], "url": "https://app.asana.com/0/0/1",
        "pick": {"label": "Laundry", "minutes": 20, "subtask": None, "block_minutes": None}}]


async def test_a_subtask_as_the_app_reads_it(world):
    (task,) = (await nudge(world, "study"))["tasks"]
    assert (task["name"], task["minutes"], task["subtasks"]) == ("Research", 120, ["study (30x2)", "read (30)"])
    assert task["pick"] == {"label": "study", "minutes": 30, "subtask": "study (30x2)", "block_minutes": None}


async def test_a_new_nudge_takes_the_place_of_the_last(world):
    old, new = await nudge(world), await nudge(world, "Gym")
    assert (await world.phone.current())["id"] == new["id"]
    assert (await world.phone.get(old["id"]))["status"] == "replaced"
    assert await world.phone.answer(old, "doing", "ignored") is None


async def test_doing_it_then_completed(world):
    doing = await world.phone.answer(await nudge(world), "doing")
    assert (doing["kind"], doing["alert"], doing["text"]) == ("in_progress", "silent", "Doing: Laundry")
    assert ids(doing) == ["completed", "stop", "running"]
    answer = str(uuid4())
    assert await world.phone.answer(doing, "completed", answer_id=answer) is None
    assert await world.phone.current() is None
    await world.tick(seconds=31)
    assert world.asana.tasks["1"]["completed"] is True
    assert await rows(world, "SELECT id::text, via, task_gid FROM completions") == [(answer, "app", "1")]


async def test_completing_one_pomodoro(world):
    doing = await world.phone.answer(await nudge(world, "study"), "doing")
    await world.phone.answer(doing, "completed")
    await world.tick(seconds=31)
    assert world.asana.tasks["3"]["notes"] == "Subtasks:\n- [ ] study (30)\n- [ ] read (30)"
    assert world.asana.tasks["3"]["completed"] is False
    assert (await nudge(world, "read"))["tasks"][0]["minutes_done"] == 30


async def test_completing_one_block(world):
    world.asana.add("9", "Write paper (t 120)", due_on=DAY)
    await world.sync()
    q = await nudge(world, "Write paper")
    assert q["tasks"][0]["pick"] == {"label": "Write paper", "minutes": 30, "subtask": None, "block_minutes": 30}
    await world.phone.answer(await world.phone.answer(q, "doing"), "completed")
    await world.tick(seconds=31)
    assert world.asana.writes == []   # Asana has nowhere to keep a block
    assert (await nudge(world, "Write paper"))["tasks"][0]["minutes_done"] == 30


async def test_stop_completes_nothing(world):
    await world.phone.answer(await world.phone.answer(await nudge(world), "doing"), "stop")
    await world.tick(minutes=2)
    assert world.asana.writes == [] and await world.phone.current() is None


async def test_two_snoozes_and_then_not_this_is_one_question(world):
    q = await nudge(world)
    assert await world.phone.answer(q, "snooze") is None
    await world.tick(minutes=14, seconds=59)
    assert await world.phone.current() is None
    await world.tick(seconds=1)
    second = await world.phone.current()
    assert (second["kind"], ids(second)) == ("nudge", ["doing", "snooze", "not_this"])
    await world.phone.answer(second, "snooze")
    await world.tick(minutes=5)
    third = await world.phone.current()
    assert ids(third) == ["doing", "not_this"]
    assert (await world.phone.post(third, "snooze")).status_code == 400
    blocked = await world.phone.answer(third, "not_this")
    assert (blocked["kind"], blocked["text"]) == ("blocked_by", "What's blocking you?")
    # The chore that comes first doesn't suit either: that just keeps it for later.
    first = await world.phone.answer(blocked, "other", task_gid="4")
    after = await world.phone.answer(first, "stop")
    assert after["kind"] == "after_blocker"
    await world.phone.answer(after, "60")
    await world.tick(minutes=60)
    back = await world.phone.current()
    assert back["kind"] == "nudge" and await world.phone.answer(back, "not_this") is None
    assert await world.phone.current() is None


# ---------- what's blocking you? ----------

async def blocked(world, name="Laundry") -> dict:
    return await world.phone.answer(await nudge(world, name), "not_this")


async def test_the_question_and_its_choices(world):
    q = await blocked(world, "Gym")
    assert ids(q) == ["shower", "hungry", "tired", "other", "not_today", "out"]
    assert (q["allow_text"], q["alert"]) == (True, "normal")
    assert labels(q) == ["Laundry", "Water plants", "read", "study"]   # not the gym itself, nor "Someday"
    assert q["expires_at"] == (world.clock.now + timedelta(seconds=60)).strftime(UTC)


async def test_shower_first_then_laundry(world):
    shower = await world.phone.answer(await blocked(world), "shower")
    assert (shower["kind"], shower["text"], ids(shower), shower["tasks"]) == ("in_progress", "Shower first.", ["done"], [])
    after = await world.phone.answer(shower, "done")
    assert (after["text"], ids(after)) == ("Laundry now, or in 1 or 2 hours?", ["now", "60", "120"])
    doing = await world.phone.answer(after, "now")
    assert (doing["kind"], doing["tasks"][0]["gid"]) == ("in_progress", "1")


@pytest.mark.parametrize("hours", [1, 2])
async def test_laundry_later(world, hours):
    after = await world.phone.answer(await world.phone.answer(await blocked(world), "shower"), "done")
    assert await world.phone.answer(after, str(60 * hours)) is None
    await world.tick(hours=hours, seconds=-1)
    assert await world.phone.current() is None
    await world.tick(seconds=1)
    assert (await world.phone.current())["tasks"][0]["gid"] == "1"


async def test_hungry_brings_it_back(world):
    assert await world.phone.answer(await blocked(world), "hungry") is None
    assert await held_minutes(world) == 30
    await world.tick(minutes=30)
    assert (await world.phone.current())["text"] == "Laundry?"


async def test_tired_offers_one_tiny_task(world):
    tiny = await world.phone.answer(await blocked(world), "tired")
    assert (tiny["kind"], tiny["alert"], ids(tiny)) == ("tiny_task", "silent", ["doing", "no"])
    assert tiny["text"] == "Resting is fine. If you want something tiny: Water plants?"
    assert await held_minutes(world) == 180
    assert (await world.phone.answer(tiny, "doing"))["text"] == "Doing: Water plants"


async def test_tired_with_nothing_tiny(world):
    world.asana.tasks["4"]["completed"] = True
    await world.sync()
    assert await world.phone.answer(await blocked(world), "tired") is None
    await world.tick(hours=4)
    assert await world.phone.current() is None   # a rest isn't a snooze


async def test_other_from_the_list(world):
    first = await world.phone.answer(await blocked(world), "other", task_gid="3", subtask="read (30)")
    assert (first["text"], first["tasks"][0]["pick"]["subtask"]) == ("read first.", "read (30)")
    after = await world.phone.answer(first, "completed")
    assert after["text"].startswith("Laundry now")
    await world.tick(seconds=31)
    assert "- [x] read (30)" in world.asana.tasks["3"]["notes"]


async def test_other_in_your_own_words(world):
    text = "Vacuum the  litter\troom 🐈"
    first = await world.phone.answer(await blocked(world), "other", text=f" {text} ")
    assert (first["text"], ids(first)) == ("Vacuum the litter room 🐈 first.", ["done"])
    assert (await world.phone.answer(first, "done"))["kind"] == "after_blocker"
    assert await rows(world, "SELECT option, gid, name FROM answers WHERE option = 'other'") == [
        ("other", None, "Vacuum the litter room 🐈")]


async def test_a_chore_you_named_is_near_the_top_next_time(world):
    assert labels(await blocked(world, "Laundry")) == ["Water plants", "read", "study", "Gym"]
    await world.phone.answer(await world.phone.current(), "other", task_gid="2")
    await world.tick(days=1)
    for gid in "1234":
        world.asana.tasks[gid]["due_on"] = "2026-12-13"
    await world.sync()
    assert labels(await blocked(world, "Laundry"))[0] == "Gym"
    # Laundry was put off yesterday, not today.
    assert labels(await blocked(world, "read"))[:2] == ["Laundry", "Gym"]


async def test_a_chore_put_off_today_comes_before_the_short_ones(world):
    await world.phone.answer(await blocked(world, "Gym"), "shower")
    assert labels(await blocked(world, "Laundry"))[0] == "Gym"


@pytest.mark.parametrize("option,minutes", [("not_today", 90), ("out", 120)])
async def test_quiet_for_a_while(world, option, minutes):
    assert await world.phone.answer(await blocked(world), option) is None
    assert await held_minutes(world) == minutes


async def test_not_today_drops_it_until_tomorrow(world):
    await world.phone.answer(await blocked(world), "not_today")
    async with world.pool.connection() as c:
        units, _ = await pick.candidates(c, world.clock.now, world.parts.service.tz)
        assert "Laundry" not in [u.name for u in units]
        world.asana.tasks["1"]["due_on"] = "2026-12-13"
        await world.sync()
        units, _ = await pick.candidates(c, world.clock.advance(days=1), world.parts.service.tz)
        assert "Laundry" in [u.name for u in units]


async def test_ignored_for_a_minute_is_not_today(world):
    q = await blocked(world)
    await world.tick(seconds=59)
    assert (await world.phone.current())["id"] == q["id"]
    await world.tick(seconds=1)
    assert await world.phone.current() is None
    assert await held_minutes(world) == 90
    assert await rows(world, "SELECT response FROM suggestions WHERE rule = 'app'") == [("dismissed",)]
    await world.tick(minutes=2)
    assert await world.phone.answer(q, "shower", "ignored") is None


async def test_what_blocks_you_said_in_time(world):
    """No signal for 10 minutes. It isn't Not today any more, so laundry is asked about after the shower."""
    q, tapped = await blocked(world), world.clock.now
    await world.tick(minutes=10)
    assert await held_minutes(world) == 81
    doing = await world.phone.answer(q, "shower", at=tapped)
    assert await held_minutes(world) is None
    after = await world.phone.answer(doing, "done")
    assert after["text"] == "Laundry now, or in 1 or 2 hours?"


@pytest.mark.parametrize("minutes,status", [(20, "accepted"), (59, "accepted"), (61, "ignored")])
async def test_doing_it_with_no_signal(world, minutes, status):
    """A tap on a nudge counts for as long as "Doing it" would still be showing."""
    q = await nudge(world, lasts=timedelta(hours=1))
    await world.tick(minutes=50)
    tapped = world.clock.now
    await world.tick(minutes=minutes)
    assert (await world.phone.get(q["id"]))["status"] == "expired"
    doing = await world.phone.answer(q, "doing", status, at=tapped)
    assert (doing and doing["kind"]) == (None if status == "ignored" else "in_progress")


async def test_a_tap_from_before_you_crossed_it_off(world):
    q, tapped = await nudge(world), world.clock.now
    await world.tick(minutes=61)
    assert (await world.http["plugin"].put("/asana/tasks/1", json={"data": {"completed": True}})).status_code == 200
    assert await world.phone.answer(q, "doing", "ignored", at=tapped + timedelta(minutes=30)) is None


# ---------- chores that run by themselves ----------

async def test_laundry_is_running(world):
    """The timers the assistant already has take it from here. It doesn't suggest anything for in the meantime."""
    doing = await world.phone.answer(await nudge(world), "doing")
    assert await world.phone.answer(doing, "running") is None and await world.phone.current() is None
    assert await rows(world, "SELECT kind, state FROM workflows WHERE closed_at IS NULL") == [("laundry", "washing")]
    async with world.pool.connection() as c:
        assert not [u for u in await pick.due_today(c, world.clock.now, world.parts.service.tz) if u.self_running]


async def test_it_remembers_what_runs_by_itself(world):
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    assert await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running") is None
    await world.tick(hours=2)
    reminder = await world.phone.current()
    assert (reminder["text"], reminder["alert"]) == ("Bread machine should be done by now.", "normal")
    assert ids(reminder) == ["completed", "stop"]
    await world.phone.answer(reminder, "stop")
    async with world.pool.connection() as c:
        units = await pick.due_today(c, world.clock.now, world.parts.service.tz)
        assert {u.name for u in units if u.self_running} == {"Bread machine", "Laundry"}


# ---------- late, repeated and simultaneous answers ----------

async def test_the_same_answer_gets_the_same_reply(world):
    q, answer = await nudge(world), str(uuid4())
    first = (await world.phone.post(q, "doing", answer_id=answer)).json()
    await world.phone.answer(first["question"], "stop")
    await world.tick(hours=3)
    assert (await world.phone.post(q, "doing", answer_id=answer)).json() == first
    assert await rows(world, "SELECT count(*) FROM questions") == [(2,)]


async def test_ten_taps_at_once(world):
    """The app retrying, and a second tap: one answer counts and one chore starts."""
    q, answer = await nudge(world), str(uuid4())
    same = [world.phone.post(q, "doing", answer_id=answer) for _ in range(5)]
    replies = await asyncio.gather(*same, *[world.phone.post(q, "snooze") for _ in range(5)],
                                   *[world.parts.service.scheduler_once(world.clock.now) for _ in range(3)])
    replies = [r.json() for r in replies[:10]]
    assert all(r == replies[0] for r in replies[:5])
    assert [r["status"] for r in replies].count("accepted") in (1, 5)
    assert await rows(world, "SELECT count(*) FROM questions WHERE status = 'open'") == [(1,)]


async def test_completed_counts_even_when_it_arrives_late(world):
    """Offline for three hours: the note is long gone, but what you did still counts, at the time you did it."""
    doing = await world.phone.answer(await nudge(world), "doing")
    tapped = world.clock.now + timedelta(minutes=20)
    await world.tick(hours=3)
    assert (await world.phone.get(doing["id"]))["status"] == "expired"
    await world.phone.answer(doing, "completed", at=tapped)
    await world.tick(seconds=31)
    assert world.asana.tasks["1"]["completed"] is True
    assert await rows(world, "SELECT crossed_at FROM crossed_off") == [(tapped,)]


async def test_a_late_snooze_counts_from_when_you_tapped(world):
    q, tapped = await nudge(world), world.clock.now
    await world.tick(minutes=40)
    await world.phone.answer(q, "snooze", at=tapped)
    await world.tick(seconds=0)
    assert (await world.phone.current())["kind"] == "nudge"   # 15 minutes have long passed


async def test_a_phone_with_a_wrong_clock(world):
    await world.phone.answer(await nudge(world), "snooze", at=world.clock.now + timedelta(days=3))
    await world.tick(minutes=15)
    q = await world.phone.current()
    assert q["kind"] == "nudge"
    await world.phone.answer(q, "snooze", at=world.clock.now - timedelta(days=3))
    await world.tick(minutes=4)
    assert await world.phone.current() is None
    await world.tick(minutes=1)
    assert ids(await world.phone.current()) == ["doing", "not_this"]


async def test_answers_saved_offline_arrive_in_order(world):
    """You answered three questions with no connection, on questions the phone had already fetched."""
    q = await nudge(world)
    blocking = await world.phone.answer(q, "not_this")
    start = world.clock.now
    await world.tick(minutes=30)   # it has given up on that question by now
    assert await world.phone.answer(blocking, "hungry", at=start + timedelta(seconds=20)) is None
    await world.tick(seconds=20)
    assert (await world.phone.current())["text"] == "Laundry?"   # half an hour to eat, from the tap
    assert await world.phone.answer(q, "doing", "ignored", at=start) is None   # you said Not this after that


async def test_crossed_off_in_obsidian_meanwhile(world):
    """The nudge, and the note for a chore you're doing, go away once it's done somewhere else."""
    q = await nudge(world, "Gym")
    done = {"data": {"completed": True}}
    assert (await world.http["plugin"].put("/asana/tasks/2", json=done)).status_code == 200
    assert await world.phone.current() is None
    assert (await world.phone.get(q["id"]))["status"] == "expired"
    first = await world.phone.answer(await blocked(world, "read"), "other", task_gid="1")
    assert (await world.http["plugin"].put("/asana/tasks/1", json=done)).status_code == 200
    assert (await world.phone.current())["text"] == "read now, or in 1 or 2 hours?"
    assert (await world.phone.get(first["id"]))["status"] == "expired"


async def test_reading_a_snoozed_one_early_does_not_bring_it_back(world):
    await world.phone.answer(await nudge(world), "snooze")
    ((id,),) = await rows(world, "SELECT id::text FROM questions WHERE status = 'open'")
    assert (await world.phone.get(id))["status"] == "open" and await world.phone.current() is None
    await world.tick(minutes=15)
    assert (await world.phone.current())["id"] == id


async def test_a_snoozed_chore_you_did_meanwhile_does_not_come_back(world):
    await world.phone.answer(await nudge(world), "snooze")
    world.asana.tasks["1"].update(completed=True)
    await world.sync()
    await world.tick(minutes=15)
    assert await world.phone.current() is None


async def test_a_task_deleted_while_you_were_doing_it(world):
    doing = await world.phone.answer(await nudge(world), "doing")
    del world.asana.tasks["1"]
    await world.sync()
    assert await world.phone.current() is None
    await world.phone.answer(doing, "completed", status="ignored")   # it isn't saved, so the app mustn't say so
    await world.tick(minutes=1)
    assert world.asana.writes == []


# ---------- quiet hours, rest, restarts ----------

async def test_a_snoozed_nudge_waits_for_the_end_of_quiet_hours(world):
    world.clock.now = datetime(2026, 12, 13, 4, 20, tzinfo=timezone.utc)   # 22:20 in Chicago, quiet from 22:30
    world.asana.tasks["1"]["due_on"] = DAY
    await world.phone.answer(await nudge(world), "snooze")
    await world.tick(minutes=15)
    assert await world.phone.current() is None
    world.clock.now = datetime(2026, 12, 13, 14, 29, tzinfo=timezone.utc)
    await world.tick(seconds=0)
    assert await world.phone.current() is None
    await world.tick(minutes=1)   # 08:30
    assert (await world.phone.current())["kind"] == "nudge"


@pytest.mark.parametrize("why,hours", [("tired", 3), ("not_today", 1.5), ("out", 2)])
async def test_a_snoozed_nudge_waits_until_you_are_ready(world, why, hours):
    """The gym was put off to 15 minutes from now, and then you say you're tired about something else."""
    await world.phone.answer(await nudge(world, "Gym"), "snooze")
    await world.phone.answer(await blocked(world), why)
    async with world.pool.connection() as c:   # not the tiny task it offers
        await c.execute("UPDATE questions SET status = 'answered' WHERE kind = 'tiny_task'")
    await world.tick(minutes=15)
    assert await world.phone.current() is None
    await world.tick(hours=hours, minutes=-16)
    assert await world.phone.current() is None
    await world.tick(minutes=1)
    assert (await world.phone.current())["text"] == "Gym?"


async def test_several_put_off_in_the_evening_come_back_as_one(world):
    world.clock.now = datetime(2026, 12, 13, 4, 15, tzinfo=timezone.utc)   # 22:15 in Chicago, quiet from 22:30
    for name in ("Laundry", "Gym", "Water plants"):
        await world.phone.answer(await nudge(world, name), "snooze")
        await world.tick(minutes=1)
    await world.tick(minutes=15)
    assert await world.phone.current() is None
    world.clock.now = datetime(2026, 12, 13, 14, 30, tzinfo=timezone.utc)
    await world.tick(seconds=0)
    back = await world.phone.current()
    assert back["text"] == "Water plants?"   # the last one you put off
    await world.phone.answer(back, "snooze")
    assert await world.phone.current() is None


async def test_a_snoozed_nudge_waits_out_a_rest(world):
    await world.phone.answer(await nudge(world), "snooze")
    async with world.pool.connection() as c:
        await settings.put(c, "rest_until", (world.clock.now + timedelta(hours=2)).isoformat())
    await world.tick(minutes=30)
    assert await world.phone.current() is None
    await world.tick(minutes=91)
    assert (await world.phone.current())["kind"] == "nudge"


async def test_the_reminder_for_a_running_chore_waits_for_morning(world):
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    world.clock.now = datetime(2026, 12, 13, 4, 0, tzinfo=timezone.utc)
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    await world.tick(hours=3)
    assert await world.phone.current() is None
    await world.tick(hours=7, minutes=30)
    assert (await world.phone.current())["text"] == "Bread machine should be done by now."


async def test_one_that_an_earlier_version_left_ringing(world):
    """After going back to that version and forward again. It's shown like any other."""
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    q = await nudge(world, "Bread machine")
    async with world.pool.connection() as c:
        await c.execute("UPDATE questions SET alert = 'ring' WHERE id = %s", (q["id"],))
    r = await world.phone.http.get("/v1/current")
    assert r.status_code == 200 and r.json()["question"]["id"] == q["id"]


async def test_the_reminder_for_a_running_chore_outlasts_another_chore(world):
    """You start another chore while it shows. It's still there after that."""
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    await world.tick(minutes=121)
    reminder = await world.phone.current()
    assert reminder["text"] == "Bread machine should be done by now."
    doing = await world.phone.answer(await nudge(world, "Gym"), "doing")
    await world.phone.answer(doing, "stop")
    assert (await world.phone.current())["id"] == reminder["id"]


async def test_starting_a_running_chore_again_ends_its_reminder(world):
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    await world.tick(minutes=121)
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    assert await rows(world, "SELECT status FROM questions WHERE reminder ORDER BY show_at") == [("replaced",), ("open",)]


async def test_a_restart_changes_nothing(world):
    q = await blocked(world)
    await world.phone.answer(q, "hungry")
    await world.parts.service.scheduler_once(world.clock.now)
    before = await rows(world, "SELECT id, status, show_at FROM questions ORDER BY id")
    old = world.parts.service.questions
    fresh = Questions(old.tz, old.phone, old.workflows, old.bandit)
    async with world.pool.connection() as c:
        await fresh.settle(c, world.clock.now)
        assert await rows(world, "SELECT id, status, show_at FROM questions ORDER BY id") == before
        # Off for 50 minutes, and the chore still comes back. After most of a day it's old news.
        for off, text in ((timedelta(minutes=50), "Laundry?"), (timedelta(hours=18), None)):
            async with c.transaction(force_rollback=True):
                await fresh.settle(c, world.clock.now + off)
                q = await fresh.current(c, world.clock.now + off)
                assert (q and q["text"]) == text


async def test_the_loudest_then_the_newest(world):
    await world.phone.answer(await nudge(world), "doing")
    questions = world.parts.service.questions
    async with world.pool.connection() as c:
        chore = next(iter(await pick.due_today(c, world.clock.now, world.parts.service.tz)))
        for minutes, alert in ((1, "silent"), (2, "normal"), (3, "normal"), (4, "silent")):
            await questions.ask(c, "in_progress", Chore.of(chore),
                                f"{alert} {minutes}", world.clock.now, alert=alert,
                                show_at=world.clock.now + timedelta(minutes=minutes))
    world.clock.advance(minutes=10)
    assert (await world.phone.current())["text"] == "normal 3"


# ---------- what isn't allowed ----------

@pytest.mark.parametrize("change", [
    {"answer_id": None}, {"answer_id": 5}, {"answer_id": "x"}, {"answer_id": "{" + str(UUID(int=1)) + "}"},
    {"option": None}, {"option": "explode"}, {"option": ["doing"]}, {"option": "done"}, {"option": ""}, {"option": "x" * 21},
    {"answered_at": None}, {"answered_at": "now"}, {"answered_at": 5}, {"answered_at": "2026-12-12T21:00:00"},
    {"answered_at": "0001-01-01T00:00:00+14:00"}, {"answered_at": "9999-12-31T23:59:59-14:00"},
    {"task_gid": 5}, {"task_gid": "5; DROP TABLE tasks"}, {"task_gid": "٣"}, {"task_gid": "1" * 33},
    {"subtask": 5}, {"subtask": "a\0b"}, {"subtask": "x" * 1001},
    {"text": ["x"]}, {"text": "x" * 201}, {"text": "a\0b"}, {"text": "\ud83e"},
])
async def test_a_bad_answer_changes_nothing_and_is_not_repeated_back(world, change):
    q = await nudge(world)
    body = {"answer_id": str(uuid4()), "option": "doing", "answered_at": world.clock.now.strftime(UTC), **change}
    r = await world.phone.http.post(f"/v1/questions/{q['id']}/answer", content=json.dumps(body))
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field"), r.text
    assert "DROP" not in r.text and "explode" not in r.text
    assert (await world.phone.current())["id"] == q["id"]
    assert await rows(world, "SELECT count(*) FROM answers") == [(0,)]


@pytest.mark.parametrize("fields", [{}, {"text": "  \t "}, {"task_gid": "404"}])
async def test_other_needs_something_to_do_first(world, fields):
    q = await blocked(world)
    assert (await world.phone.post(q, "other", **fields)).status_code == 400
    assert (await world.phone.current())["id"] == q["id"]   # still there to answer


async def test_fields_the_assistant_does_not_know_are_ignored(world):
    assert (await world.phone.answer(await nudge(world), "doing", mood="great"))["kind"] == "in_progress"


@pytest.mark.parametrize("id", [str(UUID(int=7)), "nope", "1", "%00", "'--"])
async def test_no_such_question(world, id):
    for r in (await world.phone.http.get(f"/v1/questions/{id}"), await world.phone.post(id, "doing")):
        assert (r.status_code, r.json()["error"]["code"]) == (404, "not_found")


async def test_only_the_apps_key(world):
    q = await nudge(world)
    for part in ("watcher", "plugin"):
        for method, path in (("GET", "/v1/current"), ("GET", f"/v1/questions/{q['id']}"),
                             ("POST", f"/v1/questions/{q['id']}/answer")):
            assert (await world.http[part].request(method, path, json={})).status_code == 403
    assert (await world.phone.http.get("/v1/current", headers={"Authorization": "Bearer x"})).status_code == 401


async def test_task_text_stays_out_of_logs(world, caplog):
    caplog.set_level("DEBUG", logger="assistant")
    q = await blocked(world)
    await world.phone.answer(q, "other", text="call the clinic")
    await world.phone.post(q, "other", text="call the clinic\0")
    ours = [r.getMessage() for r in caplog.records if r.name.startswith("assistant")]
    assert not any("clinic" in line or "Laundry" in line for line in ours)


# ---------- what the models learn from it ----------

async def test_answers_decide_what_is_suggested_again(world):
    """Shower, hungry and tired mean the moment was wrong; Other means another chore had to come first."""
    seen = {}
    for option in ("shower", "hungry", "tired", "other", "not_today", "out"):
        q = await blocked(world, "Gym")
        await world.phone.answer(q, option, **({"task_gid": "4"} if option == "other" else {}))
        seen[option] = (await rows(world, "SELECT response FROM suggestions ORDER BY id DESC LIMIT 1"))[0][0]
    assert seen == {"shower": "snoozed", "hungry": "snoozed", "tired": "snoozed", "other": "snoozed",
                    "not_today": "dismissed", "out": "snoozed"}


async def test_other_can_be_any_task_you_name(world):
    """One without an estimate, and a part that was finished since the phone fetched the list."""
    first = await world.phone.answer(await blocked(world), "other", task_gid="5")
    assert (first["text"], first["tasks"][0]["pick"]["minutes"]) == ("Someday first.", None)
    q = await blocked(world, "Gym")
    done = {"id": uuid4(), "via": "app", "gid": "3", "subtask": "read (30)", "completed_at": world.clock.now,
            "now": world.clock.now}
    async with world.pool.connection() as c:
        await completion.save(c, **done)
    first = await world.phone.answer(q, "other", task_gid="3", subtask="read (30)")
    assert first["text"] == "read first."
    assert (await world.phone.current())["text"].startswith("Gym now")   # that's out of the way already


async def test_a_task_that_left_asana_behind_an_open_question(world):
    q = await blocked(world)
    del world.asana.tasks["1"]
    await world.sync()
    assert (await world.phone.get(q["id"]))["kind"] == "blocked_by"
    assert (await world.phone.answer(q, "shower"))["text"] == "Shower first."


async def test_running_after_the_task_left_asana(world):
    doing = await world.phone.answer(await nudge(world), "doing")
    async with world.pool.connection() as c:   # settle would close the note first, so leave it to the answer
        await c.execute("DELETE FROM tasks WHERE external_id = '1'")
        reply = await world.parts.service.questions.answer(
            c, UUID(doing["id"]), Answer(uuid4(), "running", world.clock.now), world.clock.now)
    assert reply["status"] == "accepted" and reply["question"] is None


async def test_a_later_laundry_step_is_put_plainly(world):
    """While laundry waits to be switched, that comes first, and it isn't "start switch laundry"."""
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO workflows (kind, state) VALUES ('laundry', 'wash_done')")
        await c.execute("UPDATE tasks SET name = 'Switch laundry (5)', minutes = 5 WHERE external_id = '1'")
        (unit,) = [u for u in await pick.due_today(c, world.clock.now, world.parts.service.tz) if u.self_running]
        assert views.phrase(unit) == "Switch laundry?"


async def test_a_question_about_a_task_that_left_asana(world):
    question = await nudge(world)
    async with world.pool.connection() as c:
        await c.execute("DELETE FROM tasks WHERE external_id = %s", (question["tasks"][0]["gid"],))
        q = await world.parts.service.questions.get(c, UUID(question["id"]), world.clock.now)
    assert q["tasks"] == [] and q["text"] == question["text"]


async def test_naming_a_task_that_lost_its_due_date(world):
    """With a list to pick from, which depends on the day."""
    world.asana.add("8", "Errand (10)", "Pick one:\n- Bank\n- Post office")
    await world.sync()
    q = await world.phone.answer(await blocked(world), "other", task_gid="8")
    assert q["kind"] == "in_progress" and q["tasks"][0]["gid"] == "8"


async def test_completed_on_two_phones_counts_a_block_once(world):
    world.asana.add("8", "Write (t 90)", due_on=DAY)
    await world.sync()
    doing = await world.phone.answer(await nudge(world, "Write"), "doing")
    for _ in range(2):
        await world.phone.answer(doing, "completed")
    assert await rows(world, "SELECT name, minutes FROM crossed_off") == [("Write (t 90)", 30)]


async def test_completed_undone_and_completed_again(world):
    doing, id = await world.phone.answer(await nudge(world, "read"), "doing"), str(uuid4())
    await world.phone.answer(doing, "completed", answer_id=id)
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    assert await rows(world, "SELECT * FROM crossed_off") == []
    await world.phone.answer(doing, "completed")
    assert await rows(world, "SELECT name FROM crossed_off") == [("read (30)",)]


async def test_a_subtask_renamed_while_you_were_doing_it(world):
    doing = await world.phone.answer(await nudge(world, "read"), "doing")
    world.asana.tasks["3"]["notes"] = "Subtasks:\n- [ ] study (30x2)\n- [ ] read chapter 2 (30)"
    await world.sync()
    await world.phone.answer(doing, "completed", status="ignored")
    assert await rows(world, "SELECT * FROM crossed_off") == []
