"""Laundry and deadline reminders: in the app if it can show them, in Telegram if not, never in both."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from assistant.chore import Chore
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_new_day import put
from tests.test_questions import UTC, Phone, check_shape, ids, rows

NOON = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)   # Saturday 12:00 in Chicago
KINDS = ["nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress", "morning", "workflow", "deadline"]


def add_tasks(asana):
    asana.add("1", "Report (60)", due_on="2026-12-12", due_at="2026-12-12T20:30:00+00:00")   # 14:30
    asana.add("2", "Someday")


@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, monkeypatch, google):
    google.pushes.clear()
    google.status, google.good = 200, ""
    async with live_world(conn, monkeypatch, add_tasks, start=NOON, firebase=google) as w:
        w.phone, w.sent = Phone(w), google.pushes
        await connect(w)
        await put(w, "nudges_a_day", 0)
        yield w


async def connect(world, kinds=KINDS):
    body = {"push_token": "phone-1"} | ({"kinds": kinds} if kinds is not None else {})
    assert (await world.phone.http.put("/v1/device", json=body)).status_code == 204


async def start(world, kind="laundry"):
    return (await world.phone.http.post("/v1/workflows", json={"kind": kind})).json()


async def activity(world) -> list[dict]:
    r = (await world.phone.http.get("/v1/activity")).json()
    assert set(r) == {"workflows", "timers"} and all(
        set(w) == {"id", "kind", "text", "due_at", "question_id"} for w in r["workflows"])
    return r["workflows"]


async def listed(world, status="open") -> list[dict]:
    r = await world.phone.http.get(f"/v1/questions?status={status}")
    assert r.status_code == 200 and set(r.json()) == {"questions"}
    return [check_shape(q) for q in r.json()["questions"]]


def texts(questions) -> list[str]:
    return [q["text"] for q in questions]


# ---------- laundry ----------

async def test_a_whole_load_in_the_app(world):
    """WASH_MINUTES and DRY_MINUTES are 2 here."""
    reply = await start(world)
    due = (world.clock.now + timedelta(minutes=2)).strftime(UTC)
    assert reply == {"started": True, "workflow": {
        "id": reply["workflow"]["id"], "kind": "laundry", "text": "Washing", "due_at": due, "question_id": None}}
    assert await start(world) == {**reply, "started": False}

    await world.tick(minutes=2)
    (washed,) = await listed(world)
    assert (washed["kind"], washed["text"], washed["alert"]) == ("workflow", "Washer's done.", "normal")
    assert washed["options"] == [{"id": "dryer", "label": "Moved to dryer"}, {"id": "hang", "label": "Hanging to dry"},
                                 {"id": "snooze", "label": "Snooze 15m"}]
    assert [p["data"]["id"] for p in world.sent] == [washed["id"]]
    assert (await activity(world))[0] | {"id": 0} == {
        "id": 0, "kind": "laundry", "text": "Washer's done.", "due_at": None, "question_id": washed["id"]}

    assert await world.phone.answer(washed, "dryer") is None
    assert (await activity(world))[0]["text"] == "Drying" and await listed(world) == []
    await world.tick(minutes=2)
    (dried,) = await listed(world)
    assert ids(dried) == ["out", "snooze"]
    await world.phone.answer(dried, "out")
    await world.tick(hours=2)
    (put_away,) = await listed(world)
    assert ids(put_away) == ["put_away", "snooze", "not_today"]
    await world.phone.answer(put_away, "put_away")
    assert await activity(world) == [] and len(world.sent) == 3 and world.replies() == []
    assert [n for n, in await rows(world, "SELECT name FROM crossed_off ORDER BY id")] == [
        "laundry: started", "laundry: moved to dryer", "laundry: got them out", "laundry: put away"]


async def test_reminders_replace_each_other_and_stop_after_three(world):
    await start(world)
    await world.tick(minutes=2)
    first = (await listed(world))[0]
    for _ in range(6):
        await world.tick(minutes=30)
    assert texts(await listed(world)) == ["Reminder: Washer's done."]
    assert (await world.phone.get(first["id"]))["status"] == "replaced" and len(world.sent) == 4


async def test_a_tap_that_arrives_after_the_next_reminder(world):
    """Your phone was offline. The dryer still counts from the tap, and it moves on only once."""
    await start(world)
    await world.tick(minutes=2)
    first, tapped = (await listed(world))[0], world.clock.now
    await world.tick(minutes=30)
    (second,) = await listed(world)
    await world.phone.answer(first, "dryer", at=tapped)
    assert (await world.phone.get(second["id"]))["status"] == "answered"
    assert (await activity(world))[0]["due_at"] == (tapped + timedelta(minutes=2)).strftime(UTC)
    await world.phone.answer(first, "dryer", status="ignored")
    await world.phone.answer(second, "dryer", status="ignored")
    await world.tick(minutes=1)
    assert [text.removeprefix("(late, server was down) ") for text in texts(await listed(world))] == ["Dryer's done."]


async def test_snoozing_a_step(world):
    await start(world)
    await world.tick(minutes=2)
    await world.phone.answer((await listed(world))[0], "snooze")
    (load,) = await activity(world)
    assert load["due_at"] == (world.clock.now + timedelta(minutes=15)).strftime(UTC) and load["question_id"] is None
    await world.tick(minutes=14)
    assert await listed(world) == []
    await world.tick(minutes=1)
    assert texts(await listed(world)) == ["Washer's done."]


async def test_the_dryer_counts_from_when_you_tapped(world):
    """You were offline for a minute."""
    await start(world)
    await world.tick(minutes=2)
    q, tapped = (await listed(world))[0], world.clock.now
    world.clock.advance(minutes=1)
    await world.phone.answer(q, "dryer", at=tapped)
    assert (await activity(world))[0]["due_at"] == (tapped + timedelta(minutes=2)).strftime(UTC)


async def day_old_load(world) -> dict:
    del world.asana.tasks["1"]   # or its deadline comes first
    await world.sync()
    await start(world)
    for minutes in (2, 30, 30, 30, 23 * 60):
        await world.tick(minutes=minutes)
    for _ in range(2):   # the morning brief comes first
        await world.rules()
        world.clock.advance(minutes=50)
    (q,) = [q for q in await listed(world) if q["kind"] == "workflow"]
    return q


async def test_still_open_after_a_day(world):
    q = await day_old_load(world)
    assert q["text"] == "Your laundry has been open for over a day. Still going?" and ids(q) == ["still_going", "close"]
    again = await world.phone.answer(q, "still_going")
    assert (again["kind"], ids(again)) == ("workflow", ["dryer", "hang", "snooze"])   # what it was waiting for
    await world.phone.answer(again, "dryer")
    assert (await activity(world))[0]["text"] == "Drying"


async def test_closing_an_old_load(world):
    q = await day_old_load(world)
    assert await world.phone.answer(q, "close") is None
    assert await activity(world) == [] and (await start(world))["started"] is True


async def test_five_taps_on_laundry_start_one_load(world):
    replies = await asyncio.gather(*(start(world) for _ in range(5)))
    assert sorted(r["started"] for r in replies) == [False] * 4 + [True]
    assert len({r["workflow"]["id"] for r in replies}) == 1


async def test_ten_answers_at_once_move_it_one_step(world):
    await start(world)
    await world.tick(minutes=2)
    (q,) = await listed(world)
    await asyncio.gather(*(world.phone.post(q, o) for o in ["dryer", "hang"] * 5))
    assert await rows(world, "SELECT count(*) FROM crossed_off") == [(2,)]


@pytest.mark.parametrize("body", [{}, {"kind": "dishes"}, {"kind": None}, {"kind": ["laundry"]}])
async def test_unknown_workflows(world, body):
    assert (await world.phone.http.post("/v1/workflows", json=body)).status_code == 400
    assert await activity(world) == []


# ---------- one place only ----------

@pytest.mark.parametrize("kinds", [None, [], ["nudge", "deadline"]])
async def test_an_app_that_cannot_show_laundry_leaves_it_in_telegram(world, kinds):
    await connect(world, kinds)
    await start(world)
    await world.tick(minutes=2)
    assert await listed(world) == [] and world.sent == []
    assert world.replies() == ["Washer's done."]
    await world.tap_label("Moved to dryer")
    assert (await activity(world))[0]["text"] == "Drying"


async def test_the_app_is_updated_halfway_through_a_load(world):
    """Every step arrives exactly once, and the old Telegram buttons still work until it moves on."""
    await connect(world, None)
    await start(world)
    await world.tick(minutes=2)
    await connect(world)
    await world.tick(minutes=30)
    assert world.replies() == ["Washer's done."] and texts(await listed(world)) == ["Reminder: Washer's done."]
    await world.tap_label("Moved to dryer")
    assert await listed(world) == []   # answered in Telegram, so gone from the app
    await world.tick(minutes=2)
    assert world.replies() == ["Washer's done."] and texts(await listed(world)) == ["Dryer's done."]


async def test_the_phone_is_gone_and_nothing_is_lost(world):
    await start(world)
    world.firebase.status = 404
    await world.tick(minutes=2)
    assert world.replies() == ["I can't reach the app on your phone any more. Open it once to connect it again.\nWasher's done."]
    await world.tick(minutes=30)
    assert world.replies()[1:] == ["Reminder: Washer's done."]
    await world.tap_label("Moved to dryer")


async def test_google_refuses_the_pushes_and_nothing_is_lost(world):
    await start(world)
    world.firebase.status = 403
    await world.tick(minutes=2)
    (told,) = world.replies()
    assert told.startswith("Google refuses to wake your phone") and told.endswith("\nWasher's done.")
    await world.tick(minutes=30)   # the next one comes with its buttons, and nowhere else
    assert world.replies()[1:] == ["Reminder: Washer's done."] and world.sent == []
    await world.tap_label("Moved to dryer")
    world.firebase.status = 200
    await world.tick(minutes=2)   # still within the hour
    assert world.replies()[-1] == "Dryer's done."
    await world.tick(minutes=61)
    assert world.sent == []
    await world.tick(minutes=31)   # and then in the app again
    assert len(world.sent) == 1 and texts(await listed(world)) == ["Reminder: Dryer's done."]


async def test_several_reminders_at_once_are_all_pushed(world):
    await start(world)
    await world.rules()   # the report is due in under 3 hours
    await world.tick(minutes=2)
    assert len(world.sent) == 2 and {q["kind"] for q in await listed(world)} == {"workflow", "deadline"}


# ---------- deadlines ----------

async def deadline(world) -> dict:
    await world.rules()
    (q,) = await listed(world)
    return q


async def test_a_deadline_in_the_app(world):
    q = await deadline(world)
    assert (q["kind"], q["text"], q["alert"]) == ("deadline", "Due at Sat 14:30: Report", "normal")
    assert q["options"] == [{"id": "completed", "label": "Completed"}, {"id": "snooze", "label": "Snooze 1 hour"},
                            {"id": "dismiss", "label": "Dismiss"}]
    assert [t["gid"] for t in q["tasks"]] == ["1"] and q["tasks"][0]["url"] == "https://app.asana.com/0/0/1"
    assert world.replies() == []


async def test_the_one_hour_reminder_replaces_the_three_hour_one(world):
    first = await deadline(world)
    await world.tick(minutes=100)
    second = await deadline(world)
    assert second["id"] != first["id"] and (await world.phone.get(first["id"]))["status"] == "replaced"


async def test_completing_it_with_undo(world):
    q, id = await deadline(world), str(uuid4())
    assert await world.phone.answer(q, "completed", answer_id=id) is None
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    q = await world.phone.get(q["id"])
    await world.phone.answer(q, "completed", status="accepted")   # late, and it still counts
    await world.tick(seconds=31)
    assert world.asana.writes == [("1", {"completed": True})]


async def test_undoing_it_brings_the_next_reminder(world):
    q, id = await deadline(world), str(uuid4())
    await world.phone.answer(q, "completed", answer_id=id)
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    await world.tick(minutes=91)   # an hour before
    await world.rules()
    assert texts(await listed(world)) == ["Due at Sat 14:30: Report"]


async def test_a_dismissed_one_stays_away_after_another_is_undone(world):
    world.asana.add("3", "Bills (10)", due_on="2026-12-12", due_at="2026-12-12T20:30:00+00:00")
    await world.sync()
    for _ in range(2):   # one at a time
        await world.rules()
        await world.tick(minutes=1)
    report, bills = sorted(await listed(world), key=lambda q: q["tasks"][0]["gid"])
    id = str(uuid4())
    await world.phone.answer(bills, "completed", answer_id=id)
    await world.phone.answer(report, "dismiss")
    await world.phone.http.delete(f"/v1/completions/{id}")
    await world.tick(minutes=91)
    await world.rules()
    assert texts(await listed(world)) == ["Due at Sat 14:30: Bills"]


async def test_snoozing_it_for_an_hour(world):
    await world.phone.answer(await deadline(world), "snooze")
    await world.tick(minutes=59)
    assert await listed(world) == []
    await world.tick(minutes=1)
    assert texts(await listed(world)) == ["Due at Sat 14:30: Report"] and world.replies() == []


async def test_a_snooze_counts_from_when_you_tapped(world):
    q, tapped = await deadline(world), world.clock.now
    world.clock.advance(minutes=20)
    await world.phone.answer(q, "snooze", at=tapped)
    await world.tick(minutes=39)
    assert await listed(world) == []
    await world.tick(minutes=1)
    assert texts(await listed(world)) == ["Due at Sat 14:30: Report"]


async def test_dismissing_it(world):
    await world.phone.answer(await deadline(world), "dismiss")
    await world.tick(minutes=100)
    await world.rules()
    assert await listed(world) == []


async def test_done_somewhere_else(world):
    await deadline(world)
    await world.http["plugin"].put("/asana/tasks/1", json={"data": {"completed": True}})
    assert await listed(world) == []


async def test_a_deadline_does_not_hold_back_or_replace_a_nudge(world):
    await put(world, "nudges_a_day", 6)
    await put(world, "explore_percent", 0)   # or it sometimes waits on purpose
    await deadline(world)
    world.asana.add("3", "Dishes (15)", due_on="2026-12-12")
    await world.tick(seconds=30)
    await world.tick(minutes=90)
    assert {q["kind"] for q in await listed(world)} == {"deadline", "nudge"}


# ---------- lists of questions ----------

async def test_recent_questions(world):
    q = await deadline(world)
    await world.phone.answer(q, "dismiss")
    await start(world)
    await world.tick(minutes=2)
    assert [(q["kind"], q["status"]) for q in await listed(world, "recent")] == [("workflow", "open"), ("deadline", "answered")]


@pytest.mark.parametrize("query", ["", "?status=", "?status=all"])
async def test_a_status_is_needed(world, query):
    assert (await world.phone.http.get(f"/v1/questions{query}")).status_code == 400


@pytest.mark.parametrize("kinds", ["workflow", [5], [None], [""], ["x" * 41], ["x"] * 51])
async def test_bad_kinds(world, kinds):
    r = await world.phone.http.put("/v1/device", json={"push_token": "other", "kinds": kinds})
    assert r.status_code == 400
    assert await rows(world, "SELECT push_token FROM phone") == [("phone-1",)]


async def test_only_the_apps_key(world):
    for part in ("watcher", "plugin"):
        for method, path in (("GET", "/v1/questions?status=open"), ("GET", "/v1/activity"), ("POST", "/v1/workflows")):
            assert (await world.http[part].request(method, path)).status_code == 403


async def test_a_job_from_an_earlier_step_does_nothing(world):
    """It fired just as you answered."""
    engine, now = world.parts.engine, world.clock.now
    async with world.pool.connection() as c:
        await engine.start(c, "laundry", now)
        wf = await engine.open_one(c, "laundry")
        old = {"payload": {"workflow_id": wf["id"], "seq": wf["data"]["seq"] - 1, "count": 1}}
        for job in (engine.on_step, engine.on_prompt, engine.on_renudge):
            await job(c, old, False, now)
        assert await engine.open_one(c, "laundry") == wf
    assert await listed(world) == [] and world.replies() == []


async def test_a_new_address_right_after_the_old_one_stopped_working(world):
    """The app had already told us where it is now, so there's nothing to tell you."""
    await world.parts.service.pusher._gone("phone-0", world.clock.now)
    assert await rows(world, "SELECT push_token FROM phone") == [("phone-1",)] and world.replies() == []


async def test_more_than_twenty_at_once(world):
    async with world.pool.connection() as c:
        for i in range(21):
            await world.parts.service.questions.ask(c, "deadline", Chore(str(i), f"Task {i}"), f"Task {i} is due.", world.clock.now)
    await world.parts.service.pusher.run(world.clock.now)
    assert len(world.sent) == 20   # and the rest half a minute later
    await world.parts.service.pusher.run(world.clock.now)
    assert len(world.sent) == 21
