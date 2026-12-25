"""The app's task list, completions and pushes, over real HTTP. Google is a stub that checks the
signature and the access token as the real one would."""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest

from assistant import pick, push, settings
from assistant.config import Config, ConfigError
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_integration import ENV
from tests.test_questions import DAY, UTC, Phone, add_tasks, blocked, labels, nudge, rows


@pytest.fixture(scope="module")
def firebase_key():
    return StubFirebase()   # making a key takes a moment


@pytest.fixture
async def world(conn, firebase_key):
    google = StubFirebase.__new__(StubFirebase)
    google.__dict__.update(firebase_key.__dict__, pushes=[], status=200, sign_in_status=200, sign_ins=0, good="")
    async with live_world(conn, add_tasks, firebase=google) as w:
        w.phone, w.google = Phone(w), google
        async with w.pool.connection() as c:
            await settings.put(c, "nudges_a_day", 0)   # only the questions a test asks (see test_nudge.py)
        yield w


async def connect(world, token="phone-1"):
    r = await world.phone.http.put("/v1/device", json={"push_token": token, "app_version": "1.0"})
    assert (r.status_code, r.content) == (204, b"")


async def complete(world, **fields):
    body = {"id": str(uuid4()), "task_gid": "2", "subtask": None, "block_minutes": None,
            "completed_at": world.clock.now.strftime(UTC), **fields}
    return await world.phone.http.post("/v1/completions", json=body)


async def listing(world) -> dict:
    return (await world.phone.http.get("/v1/tasks")).json()


# ---------- the task list ----------

async def test_the_list_is_todays_tasks_in_order(world):
    r = await world.phone.http.get("/v1/tasks")
    assert r.status_code == 200 and set(r.json()) == {"day", "tasks", "others", "adding", "refused"} and r.json()["day"] == DAY
    assert labels(r.json()) == ["Laundry", "Water plants", "read", "study", "Gym"]


async def test_laundry_that_is_running_can_still_be_completed(world):
    doing = await world.phone.answer(await nudge(world), "doing")
    await world.phone.answer(doing, "running")
    assert labels((await world.phone.http.get("/v1/tasks")).json())[0] == "Laundry"
    assert "Laundry" not in labels(await blocked(world, "Gym"))   # but there's nothing to start


async def test_the_day_changes_at_midnight_where_you_live(world):
    await world.tick(hours=9, seconds=-1)   # 23:59:59 in Chicago
    assert (await world.phone.http.get("/v1/tasks")).json()["day"] == DAY
    await world.tick(seconds=1)
    listed = await listing(world)
    assert listed["day"] == "2026-12-13" and {t["due_on"] for t in listed["tasks"] + listed["others"]} == {DAY}


async def test_what_is_never_suggested_can_still_be_completed(world):
    """Blocked, without an estimate, a heading whose parts are listed, pinned, or late."""
    yesterday, asana = "2026-12-11", world.asana
    asana.add("20", "Taxes (30)", "Blocked: yes", due_on=DAY)
    asana.add("21", "Call mom", due_on=yesterday)
    asana.add("22", "Dust (10)", due_on=yesterday)
    asana.add("23", "Thesis (120)", due_on=DAY)
    asana.add("24", "Read a paper (30)", "Category: thesis", due_on=DAY)
    asana.add("25", "Garage (60)", "Subtasks:\n- [ ] find boxes", due_on=DAY)
    asana.add("26", "Tomorrow's", due_on="2026-12-13")
    await world.sync()
    listed = await listing(world)
    assert {"Dust", "Read a paper"} <= set(labels(listed)) and all(t["pick"] for t in listed["tasks"])
    assert [(t["gid"], t["blocked"], t["minutes"], t["due_on"]) for t in listed["others"]] == [
        ("21", False, None, yesterday), ("25", False, 60, DAY), ("5", False, None, DAY), ("20", True, 30, DAY),
        ("23", False, 120, DAY)]
    assert {t["pick"] for t in listed["others"]} == {None}
    assert set(listed["others"][0]) == set(listed["tasks"][0]) and not any(t["blocked"] for t in listed["tasks"])
    assert not {t["gid"] for t in listed["tasks"]} & {t["gid"] for t in listed["others"]}
    for gid in ("5", "20", "21", "25"):
        assert (await complete(world, task_gid=gid)).json()["status"] == "completed"
    assert [t["gid"] for t in (await listing(world))["others"]] == ["23"]
    await world.tick(minutes=1)
    assert sorted(gid for gid, _ in asana.writes) == ["20", "21", "25", "5"]


async def test_completing_a_heading_leaves_its_parts(world):
    """Research is done, but the paper filed under it isn't: it's still there to pick, and counts for itself."""
    world.asana.add("23", "Thesis (120)", due_on=DAY)
    world.asana.add("24", "Read a paper (30)", "Category: thesis", due_on=DAY)
    await world.sync()
    assert "Read a paper" in labels(await listing(world)) and "23" in {t["gid"] for t in (await listing(world))["others"]}
    id = str(uuid4())
    assert (await complete(world, id=id, task_gid="23")).json()["status"] == "completed"
    after = await listing(world)
    assert "Read a paper" in labels(after) and "23" not in {t["gid"] for t in after["tasks"] + after["others"]}
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    assert "23" in {t["gid"] for t in (await listing(world))["others"]}
    await complete(world, task_gid="23")
    await complete(world, task_gid="24")
    await world.tick(minutes=1)
    await world.sync()
    assert sorted(gid for gid, _ in world.asana.writes) == ["23", "24"]
    assert await rows(world, "SELECT kind, external_id, minutes FROM crossed_off ORDER BY id") == [
        ("task", "23", 120), ("task", "24", 30)]


async def test_a_late_task_with_the_start_of_the_day_on(world):
    """It moves late tasks to today itself. One that stays on its date is yours to complete, and isn't suggested."""
    async with world.pool.connection() as c:
        await settings.put(c, "new_day", 1)
    world.asana.add("22", "Dust (10)", "Bump: no", due_on="2026-12-11")
    await world.sync()
    listed = await listing(world)
    assert "Dust" not in labels(listed) and "22" in {t["gid"] for t in listed["others"]}


# ---------- completions ----------

async def test_complete_and_undo(world):
    id = str(uuid4())
    until = (world.clock.now + timedelta(seconds=30)).strftime(UTC)
    for _ in range(3):   # sent again because the reply got lost
        assert (await complete(world, id=id)).json() == {"status": "completed", "undo_until": until}
    assert (await complete(world)).json() == {"status": "already_completed", "undo_until": None}
    assert "Gym" not in labels((await world.phone.http.get("/v1/tasks")).json())
    for _ in range(2):
        assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    assert "Gym" in labels((await world.phone.http.get("/v1/tasks")).json())
    await world.tick(minutes=1)
    assert world.asana.writes == []


async def test_undo_too_late(world):
    id = str(uuid4())
    await complete(world, id=id)
    await world.tick(seconds=31)
    r = await world.phone.http.delete(f"/v1/completions/{id}")
    assert (r.status_code, r.json()["error"]["code"]) == (409, "too_late")
    assert world.asana.tasks["2"]["completed"] is True


async def test_undo_what_an_answer_completed(world):
    """The answer's id is the completion's."""
    id = str(uuid4())
    await world.phone.answer(await world.phone.answer(await nudge(world), "doing"), "completed", answer_id=id)
    assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 200
    await world.tick(minutes=1)
    assert world.asana.writes == []


async def test_a_subtask_that_is_not_there_any_more(world):
    """Renamed in Asana while the phone was offline: it isn't done, and the app has to know."""
    for name in ("read chapter 9 (30)", "studying (30x2)"):
        r = await complete(world, task_gid="3", subtask=name)
        assert (r.status_code, r.json()) == (200, {"status": "not_found", "undo_until": None})
    await world.tick(minutes=1)
    assert world.asana.writes == []


async def test_a_pomodoro_and_a_block(world):
    world.asana.add("9", "Write (t 100)", due_on=DAY)
    await world.sync()
    assert (await complete(world, task_gid="3", subtask="study (30x2)")).json()["status"] == "completed"
    assert (await complete(world, task_gid="3", subtask="study (30x2)")).json()["status"] == "already_completed"
    assert (await complete(world, task_gid="9", block_minutes=30)).json()["status"] == "completed"
    tasks = {t["pick"]["label"]: t for t in (await world.phone.http.get("/v1/tasks")).json()["tasks"]}
    assert tasks["study"]["pick"]["subtask"] == "study (30)"
    assert (tasks["study"]["minutes_done"], tasks["Write"]["minutes_done"]) == (30, 30)
    await world.tick(minutes=1)
    assert [gid for gid, _ in world.asana.writes] == ["3"]


async def test_saved_on_the_phone_for_three_hours(world):
    done = world.clock.now
    await world.tick(hours=3)
    await complete(world, completed_at=done.strftime(UTC))
    assert await rows(world, "SELECT crossed_at FROM crossed_off") == [(done,)]


async def test_completing_closes_the_nudge_about_it(world):
    await nudge(world, "Gym")
    await complete(world)
    assert await world.phone.current() is None


async def test_the_app_and_obsidian_at_the_same_moment(world):
    """One completion, whoever wins, and Asana hears of it once."""
    plugin = world.http["plugin"]
    replies = await asyncio.gather(*(complete(world) for _ in range(5)), *(
        plugin.put("/asana/tasks/2", json={"data": {"completed": True}}) for _ in range(5)))
    assert {r.status_code for r in replies} == {200}
    assert await rows(world, "SELECT count(*) FROM completions") == [(1,)]
    await world.tick(seconds=31)
    assert world.asana.writes == [("2", {"completed": True})]


@pytest.mark.parametrize("fields,status,code", [
    ({"id": None}, 400, "bad_field"), ({"id": "x"}, 400, "bad_field"), ({"task_gid": None}, 400, "bad_field"),
    ({"task_gid": 2}, 400, "bad_field"), ({"completed_at": "yesterday"}, 400, "bad_field"),
    ({"completed_at": None}, 400, "bad_field"), ({"block_minutes": "30"}, 400, "bad_field"),
    ({"block_minutes": True}, 400, "bad_field"), ({"block_minutes": 0}, 400, "bad_field"),
    ({"block_minutes": 30.5}, 400, "bad_field"), ({"block_minutes": 10**30}, 400, "bad_field"),
    ({"block_minutes": 30}, 400, "bad_field"),   # the gym isn't done in blocks
    ({"task_gid": "3", "subtask": "read (30)", "block_minutes": 30}, 400, "bad_field"),
    ({"subtask": ""}, 400, "bad_field"), ({"subtask": ["read (30)"]}, 400, "bad_field"),
    ({"task_gid": "404"}, 404, "not_found"),
])
async def test_a_bad_completion_changes_nothing(world, fields, status, code):
    r = await complete(world, **fields)
    assert (r.status_code, r.json()["error"]["code"]) == (status, code), r.text
    assert await rows(world, "SELECT count(*) FROM completions") == [(0,)]


async def test_undoing_something_unknown(world):
    for id in (str(uuid4()), "x"):
        assert (await world.phone.http.delete(f"/v1/completions/{id}")).status_code == 404


async def test_only_the_apps_key(world):
    for part in ("watcher", "plugin"):
        for method, path in (("GET", "/v1/tasks"), ("POST", "/v1/completions"), ("PUT", "/v1/device"),
                             ("DELETE", f"/v1/completions/{uuid4()}")):
            assert (await world.http[part].request(method, path)).status_code == 403


# ---------- pushes ----------

async def ask(world, name="Laundry"):
    """A nudge the phone hasn't read. Returns its id."""
    async with world.pool.connection() as c:
        unit = next(u for u in await pick.due_today(c, world.clock.now, world.parts.service.tz) if u.name == name)
        return str(await world.parts.service.questions.nudge(c, unit, "Start laundry?", world.clock.now))


async def test_a_push_holds_only_a_type_and_an_id(world):
    await connect(world)
    id = await ask(world)
    await world.tick(seconds=30)
    assert world.google.pushes == [{"token": "phone-1", "data": {"type": "question", "id": id},
                                    "android": {"priority": "HIGH", "ttl": "3600s"}}]
    await world.tick(minutes=5)
    assert len(world.google.pushes) == 1   # once


async def test_no_push_for_what_the_app_already_has(world):
    """It has read it, or got it as the reply to an answer."""
    await connect(world)
    await ask(world)
    question = await world.phone.current()
    await world.tick(seconds=30)
    await world.phone.answer(question, "not_this")
    await world.tick(seconds=30)
    assert world.google.pushes == []


async def test_a_snoozed_nudge_is_pushed_when_it_comes_back(world):
    await connect(world)
    await world.phone.answer(await nudge(world), "snooze")
    await world.tick(minutes=14)
    assert world.google.pushes == []
    await world.tick(minutes=1)
    (sent,) = world.google.pushes
    assert (await world.phone.get(sent["data"]["id"]))["kind"] == "nudge"


async def test_a_phone_that_connects_later_hears_about_it(world):
    await ask(world)
    await world.tick(seconds=30)
    assert world.google.pushes == []
    await connect(world)
    await connect(world, "phone-2")   # a new phone, or the app got a new address: the last one counts
    await world.tick(seconds=30)
    assert [p["token"] for p in world.google.pushes] == ["phone-2"]


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_google_down_for_a_while(world, status):
    await connect(world)
    await ask(world)
    world.google.status = status
    for _ in range(3):
        await world.tick(seconds=30)
    world.google.status = 200
    await world.tick(seconds=30)
    assert len(world.google.pushes) == 1 and await world.asked("notice") == []


@pytest.mark.parametrize("why", ["quiet", "rest"])
async def test_a_nudge_google_missed_is_not_pushed_once_you_want_quiet(world, why):
    await connect(world)
    await ask(world)
    world.google.status = 503
    await world.tick(seconds=30)
    world.google.status = 200
    async with world.pool.connection() as c:
        if why == "quiet":
            await settings.put(c, "quiet_hours", {"start": "00:00", "end": "23:59"})
        else:
            await settings.put(c, "rest_until", (world.clock.now + timedelta(hours=2)).isoformat())
    await world.tick(minutes=5)
    assert world.google.pushes == []


async def test_answered_while_google_was_down(world):
    await connect(world)
    id = await ask(world)
    world.google.sign_in_status = 503
    await world.tick(seconds=30)
    await world.phone.post(id, "doing")
    world.google.sign_in_status = 200
    await world.tick(seconds=30)
    assert world.google.pushes == []


@pytest.mark.parametrize("status", [404, 400])
async def test_an_address_that_no_longer_works(world, caplog, status):
    """The app was removed, say. Opening it again connects it, and it hears what it missed."""
    await connect(world)
    await ask(world)
    world.google.status = status
    for _ in range(3):
        await world.tick(seconds=30)
    assert await rows(world, "SELECT count(*) FROM phone") == [(0,)] and "phone-1" not in caplog.text
    world.google.status = 200
    await connect(world, "phone-2")
    await world.tick(seconds=30)
    assert [p["token"] for p in world.google.pushes] == ["phone-2"]


@pytest.mark.parametrize("wrong", ["status", "sign_in_status"])
async def test_wrong_firebase_settings(world, caplog, wrong):
    """The app says so once, in the list and in the status, and it tries again every hour."""
    async def pushes():
        return (await world.phone.http.get("/v1/status")).json()["pushes"]
    await connect(world)
    await ask(world)
    assert await pushes() == "on"
    setattr(world.google, wrong, 403)
    for minutes in (0.5, 0.5, 60, 60):
        await world.tick(minutes=minutes)
    assert await world.asked("notice") == [push.REFUSED] and await pushes() == "refused" and world.google.pushes == []
    assert "phone-1" not in caplog.text and "secret detail" not in caplog.text
    setattr(world.google, wrong, 200)
    await ask(world)
    await world.tick(minutes=59)
    assert world.google.pushes == []
    await world.tick(minutes=2)
    assert [p["data"]["type"] for p in world.google.pushes] == ["check", "question"]   # and not the notice
    assert await world.asked("notice") == [] and await pushes() == "on"
    setattr(world.google, wrong, 403)   # and once more if it breaks again
    world.google.good = "taken back"
    await ask(world)
    await world.tick(minutes=1)
    assert await world.asked("notice") == [push.REFUSED]


async def test_refused_until_google_takes_a_push(world):
    """Also once the app has seen all that was waiting, so that nothing is left to push."""
    async def pushes():
        return (await world.phone.http.get("/v1/status")).json()["pushes"]
    await connect(world)
    await ask(world)
    world.google.status = 403
    await world.tick(seconds=30)
    await world.phone.http.get("/v1/questions?status=open")   # the app is opened
    for _ in range(3):
        await world.tick(minutes=61)
        assert await pushes() == "refused"
    world.google.status = 503   # not a yes either
    await world.tick(minutes=61)
    assert await pushes() == "refused"
    world.google.status = 200
    await world.tick(seconds=30)
    assert [p["data"] for p in world.google.pushes] == [{"type": "check"}] and await pushes() == "on"
    assert world.google.pushes[0]["android"]["priority"] == "NORMAL" and await world.asked("notice") == []
    await world.tick(minutes=61)
    assert len(world.google.pushes) == 1   # once is enough


async def test_a_phone_that_is_gone_while_google_refuses(world):
    await connect(world)
    await ask(world)
    world.google.status = 403
    await world.tick(seconds=30)
    world.google.status = 404
    for _ in range(2):
        await world.tick(minutes=61)
    assert await rows(world, "SELECT count(*) FROM phone") == [(0,)]
    world.google.status = 200
    await connect(world, "phone-2")
    await ask(world)
    await world.tick(seconds=30)
    assert [p["data"]["type"] for p in world.google.pushes] == ["check", "question"]


async def test_firebase_settings_fixed_and_the_assistant_restarted(world):
    await connect(world)
    await ask(world)
    world.google.status = 403
    await world.tick(seconds=30)
    world.google.status = 200
    await world.restart()
    await ask(world)
    await world.tick(seconds=30)
    assert len(world.google.pushes) == 1 and await world.asked("notice") == []


async def test_one_sign_in_lasts_an_hour(world):
    await connect(world)
    google_time = [1_800_000_000.0]
    world.parts.service.pusher.phone.firebase._clock = lambda: google_time[0]
    for _ in range(3):
        await ask(world)
        await world.tick(seconds=30)
    assert world.google.sign_ins == 1
    google_time[0] += 3600
    await ask(world)
    await world.tick(seconds=30)
    assert world.google.sign_ins == 2
    world.google.good = "taken back"   # Google can end one early
    await ask(world)
    await world.tick(seconds=30)
    assert world.google.sign_ins == 3 and len(world.google.pushes) == 5


async def test_two_loops_at_once_push_once(world):
    await connect(world)
    await ask(world)
    await asyncio.gather(*(world.parts.service.scheduler_once(world.clock.now) for _ in range(4)))
    assert len(world.google.pushes) == 1


async def test_a_quiet_note_does_not_wake_the_phone_urgently(world):
    await connect(world)
    first = await world.phone.answer(await blocked(world), "other", task_gid="2")
    async with world.pool.connection() as c:
        await c.execute("UPDATE questions SET told_at = NULL WHERE id = %s", (first["id"],))
    await world.tick(seconds=30)
    assert world.google.pushes[0]["android"]["priority"] == "NORMAL"


@pytest.mark.parametrize("body", [
    {}, {"push_token": None}, {"push_token": ""}, {"push_token": 5}, {"push_token": "a b"}, {"push_token": "a\nb"},
    {"push_token": "é"}, {"push_token": "x" * 4097}, {"push_token": "x", "app_version": 1},
    {"push_token": "x", "app_version": "1" * 41},
])
async def test_a_bad_address_is_refused(world, body):
    assert (await world.phone.http.put("/v1/device", json=body)).status_code == 400
    assert await rows(world, "SELECT count(*) FROM phone") == [(0,)]


def test_firebase_settings(firebase_key):
    env = firebase_key.env
    config = Config.from_env({**ENV, **env})
    assert config.firebase_project == "fake-project" and "PRIVATE" not in repr(config)
    key = env["FIREBASE_PRIVATE_KEY"]
    for as_written in (f'"{key}"', key.replace("\\n", "\n")):   # quoted, or with Compose reading the \n itself
        assert push.load_key(Config.from_env({**ENV, **env, "FIREBASE_PRIVATE_KEY": as_written}).firebase_key)
    assert Config.from_env(ENV).firebase_key is None
    for wrong in ({"FIREBASE_PRIVATE_KEY": ""}, {"FIREBASE_PROJECT_ID": "a/../b"}, {"FIREBASE_PROJECT_ID": "x"},
                  {"FIREBASE_PRIVATE_KEY": key[:200]}, {"FIREBASE_PRIVATE_KEY": "my secret"}):
        with pytest.raises(ConfigError, match="FIREBASE") as e:
            Config.from_env({**ENV, **env, **wrong})
        assert "secret" not in str(e.value) and key[60:100] not in str(e.value)


async def test_without_firebase_the_app_still_works(conn):
    async with live_world(conn, add_tasks) as w:
        w.phone = Phone(w)
        await connect(w)
        await nudge(w)
        await w.tick(seconds=30)
        assert (await w.phone.current())["kind"] == "nudge"
        async with w.pool.connection() as c:
            assert not await w.parts.service.pusher.phone.shows(c, "nudge")
        for minutes, label in ((1, "Eggs"), (2, "Rice")):   # reminders wait in the app until you open it
            await w.phone.http.post("/v1/timers", json={"id": str(uuid4()), "minutes": minutes, "label": label})
        await w.tick(minutes=2)
        await w.rules()
        await w.tick(hours=5)
        assert {"Timer: Eggs", "Timer: Rice", "Due today: Laundry"} <= set(await w.asked())


@pytest.mark.parametrize("answer", [httpx.ConnectError("no route to 142.0.0.1"), httpx.Response(200, text="<html>"),
                                    httpx.Response(200, json={"expires_in": 5}), httpx.Response(200, json=[])])
async def test_google_unreachable_or_senseless(firebase_key, answer):
    def reply(request):
        if isinstance(answer, Exception):
            raise answer
        return answer
    env = firebase_key.env
    google = push.Firebase("fake-project", "bot@fake-project.example", env["FIREBASE_PRIVATE_KEY"], httpx.MockTransport(reply))
    with pytest.raises(push.PushError) as e:
        await google.send("phone-1", {}, urgent=True)
    assert e.value.transient and "142" not in str(e.value)
    await google.aclose()


async def test_google_refuses_even_a_fresh_sign_in(firebase_key):
    def answer(request):
        signing_in = request.url.host == "oauth2.googleapis.com"
        return httpx.Response(200, json={"access_token": "x", "expires_in": 3599}) if signing_in else httpx.Response(401)
    env = firebase_key.env
    google = push.Firebase("p", "e", env["FIREBASE_PRIVATE_KEY"], httpx.MockTransport(answer))
    with pytest.raises(push.PushError, match="Google answered 401") as e:
        await google.send("phone", {}, urgent=True)
    assert not e.value.transient and not e.value.gone   # your settings are wrong, not the phone's address
