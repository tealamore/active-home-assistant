"""Games, from the watcher's reports to the one notification 30 minutes in: when it comes, when it doesn't, and what you
can do with it. Videos are in test_videos.py."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from assistant import keys, watcher
from assistant.sessions import NOTHING_TODAY
from tests.live import live_world
from tests.stubs import StubFirebase
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, add_tasks, blocked, check_shape, ids, nudge, rows
from tests.test_reminders import connect

NOON = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)   # Saturday 12:00 in Chicago
KINDS = ["nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress", "workflow", "timer", "notice"]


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
        assert set(r["session"]) == {"id", "kind", "started_at", "state"} and r["session"]["state"] == "playing"
    return r["session"], r["question"] and check_shape(r["question"])


def at(world, minutes=0) -> str:
    return (world.clock.now + timedelta(minutes=minutes)).strftime(UTC)


def pushed(world) -> list[str]:
    kinds = [p["data"]["type"] for p in world.pushes]
    world.pushes.clear()
    return kinds


async def told(world) -> dict:
    """Play for 30 minutes and read the notification."""
    await world.pc.open()
    await passes(world, 30)
    _, q = await now(world)
    assert q is not None and q["text"].startswith("You've been playing for 30 minutes. ")
    return q


async def how_often(world) -> int:
    """How many notifications the games and videos so far have brought."""
    return (await rows(world, "SELECT count(*) FROM questions WHERE text LIKE 'You''ve been %%'"))[0][0]


# ---------- the notification ----------

async def test_one_notification_30_minutes_in(world):
    started = at(world)
    await world.pc.open()
    await passes(world, 29.5, step=30)
    session, q = await now(world)
    assert (session["kind"], session["started_at"], q, pushed(world)) == ("game", started, None, [])
    await passes(world, 0.5, step=30)
    assert pushed(world) == ["question"]   # as an ordinary question: nothing rings
    session, q = await now(world)
    assert (q["kind"], q["alert"], q["text"]) == ("nudge", "normal", "You've been playing for 30 minutes. Start laundry?")
    assert [o["label"] for o in q["options"]] == ["Doing it", "Something else", "Dismiss"]
    assert (q["session_id"], q["tasks"][0]["pick"]["label"], q["expires_at"]) == (session["id"], "Laundry", at(world, 60))
    status = (await world.phone.http.get("/v1/status")).json()
    assert status["nudges_today"] == 1


@pytest.mark.parametrize("answer", [None, "dismiss", "completed", "stop"])
async def test_nothing_comes_after_it(world, answer):
    """Whatever you do with it, for as long as you keep playing."""
    q = await told(world)
    if answer == "dismiss":
        assert await world.phone.answer(q, "dismiss") is None
    elif answer:
        doing = await world.phone.answer(q, "doing")
        assert (doing["kind"], doing["text"], doing["alert"]) == ("in_progress", "Doing: Laundry", "silent")
        assert await world.phone.answer(doing, answer) is None
    pushed(world)
    await passes(world, 240)
    assert pushed(world) == [] and (await now(world))[1] is None and await how_often(world) == 1


async def test_what_you_did_is_crossed_off(world):
    doing = await world.phone.answer(await told(world), "doing")
    await world.phone.answer(doing, "completed")
    await world.tick(seconds=31)
    assert world.asana.tasks["1"]["completed"] is True


async def test_something_else(world):
    """It keeps to the same three choices, and says so once there's nothing left."""
    q, seen = await told(world), []
    while q["kind"] == "nudge":
        seen.append(q["tasks"][0]["gid"])
        assert ids(q) == ["doing", "another"]
        q = await world.phone.answer(q, "another")
    assert seen[0] == "1" and len(seen) == len(set(seen)) == 4
    assert (q["kind"], q["alert"], q["text"]) == ("notice", "silent", "That's everything I can suggest for now.")
    await passes(world, 120)
    assert await how_often(world) == 1


async def test_it_can_only_be_answered_with_what_it_offers(world):
    q = await told(world)
    for option in ("snooze", "not_this", "60", "stopped"):
        assert (await world.phone.post(q, option)).status_code == 400
    assert (await now(world))[1]["id"] == q["id"]


async def test_the_chore_gets_done_somewhere_else_meanwhile(world):
    q = await told(world)
    world.asana.tasks["1"]["completed"] = True
    await world.sync()
    assert (await now(world))[1] is None and (await world.phone.get(q["id"]))["status"] == "expired"


async def test_a_late_answer_that_it_never_offered(world):
    q, tapped = await told(world), world.clock.now
    await passes(world, 61)
    assert (await world.phone.post(q, "snooze", at=tapped)).json()["status"] == "ignored"
    assert (await now(world))[1] is None


@pytest.mark.parametrize("minutes,status", [(59, "accepted"), (90, "ignored")])
async def test_doing_it_with_no_signal(world, minutes, status):
    """The tap counts for as long as you could still be doing it."""
    q, tapped = await told(world), world.clock.now
    await passes(world, minutes)
    r = (await world.phone.post(q, "doing", at=tapped)).json()
    assert r["status"] == status and (r["question"] is not None) == (status == "accepted")


# ---------- when there's nothing to suggest ----------

@pytest.mark.parametrize("why", ["all done", "due tomorrow", "all passed over"])
async def test_nothing_to_do_from_todays_list(world, why):
    """What's for another day is no reason to stop playing."""
    if why == "all passed over":
        q = (await world.phone.http.post("/v1/free")).json()["question"]
        while q["kind"] == "nudge":
            q = await world.phone.answer(q, "not_this")
            await world.phone.answer(q, "not_today")
            q = (await world.phone.http.post("/v1/free")).json()["question"] or {"kind": None}
        await world.tick(hours=2)   # it's quiet for a while after Not today
    for task in world.asana.tasks.values():
        if why == "all done":
            task["completed"] = True
        elif why == "due tomorrow":
            task["due_on"] = "2026-12-13"
    await world.sync()
    q = await told(world)
    assert (q["kind"], q["alert"], q["text"]) == ("notice", "normal", f"You've been playing for 30 minutes. {NOTHING_TODAY}")
    assert await world.phone.answer(q, "ok") is None
    await passes(world, 90)
    assert await how_often(world) == 1


async def test_the_notice_goes_away_by_itself(world):
    world.asana.tasks.clear()
    await world.sync()
    await told(world)
    await passes(world, 60)
    assert (await now(world))[1] is None


# ---------- what counts as one sitting ----------

async def test_a_break_of_9_minutes_does_not_count(world):
    """20 minutes, a break, and 10 more. It's still the same sitting, so there's no second one."""
    await world.pc.open()
    await passes(world, 20)
    await world.pc.close()
    await passes(world, 9)
    session, q = await now(world)
    assert session is not None and q is None   # the app still hears of it, so that its own timer stays quiet
    await world.pc.open()
    await passes(world, 9)
    assert (await now(world))[1] is None
    await passes(world, 1)
    assert (await now(world))[1]["kind"] == "nudge"
    await world.pc.close()
    await passes(world, 9)
    await world.pc.open()
    await passes(world, 120)
    assert await how_often(world) == 1


async def test_the_next_sitting_gets_its_own(world):
    first = await told(world)
    await world.phone.answer(first, "dismiss")
    await world.pc.close()
    await passes(world, 11)
    await world.pc.open()
    await passes(world, 29)
    assert (await now(world))[1] is None
    await passes(world, 1)
    session, q = await now(world)
    assert q["session_id"] == session["id"] != first["session_id"]


async def test_closed_before_30_minutes(world):
    await world.pc.open()
    await passes(world, 29)
    await world.pc.close()
    await passes(world, 60)
    assert await now(world) == (None, None) and pushed(world) == []


@pytest.mark.parametrize("away", ["closed", "silent"])
async def test_the_phone_hears_of_the_game_until_the_sitting_is_over(world, away):
    """You also tapped "I'm starting to play". The phone asks 30 minutes later, and only tells you itself if there's no game."""
    await world.pc.open()
    await passes(world, 28)
    session, _ = await now(world)
    if away == "closed":
        await world.pc.close()
        await passes(world, 3)
    else:
        for _ in range(6):
            await world.tick(seconds=30)
    assert await now(world) == (session, None)
    await world.pc.open()
    await passes(world, 3)
    assert await how_often(world) == 1
    await world.pc.close()
    await passes(world, 11)
    assert (await now(world))[0] is None


async def test_another_game_is_the_same_sitting(world):
    await world.pc.open()
    await passes(world, 15)
    await world.pc.open("Stardew Valley")
    await passes(world, 15)
    assert (await now(world))[1]["kind"] == "nudge"
    await world.pc.open("Hades")
    await passes(world, 60)
    assert await how_often(world) == 1 and await rows(world, "SELECT count(*) FROM sessions") == [(1,)]


async def test_a_quick_look_at_something_else_changes_nothing(world):
    await world.pc.open()
    session, _ = await now(world)
    for _ in range(27):
        await world.pc.close()
        world.clock.advance(seconds=10)
        await world.pc.open()
        await passes(world, 1)
    assert (await now(world))[1] is None and pushed(world) == []
    await passes(world, 4)
    again, q = await now(world)
    assert again == session and q["kind"] == "nudge"


async def test_the_pc_slept_with_the_game_open(world):
    await world.pc.open()
    await passes(world, 25)
    session, _ = await now(world)
    await world.tick(hours=3)
    assert await now(world) == (None, None)
    await passes(world, 29)   # the game never closed, but it's a new sitting
    again, q = await now(world)
    assert again["id"] != session["id"] and q is None
    await passes(world, 2)
    assert (await now(world))[1]["kind"] == "nudge"


async def test_the_assistant_was_off_while_you_played(world):
    """It hears from the watcher how long the game has been on."""
    world.pc.game, world.pc.since = "The Witcher 3", world.clock.now
    await world.tick(minutes=45)
    await world.pc.report()
    assert (await now(world))[1]["text"] == "You've been playing for 45 minutes. Start laundry?"


@pytest.mark.parametrize("off", [2, 9])
async def test_the_assistant_restarts_in_the_middle(world, off):
    """Its reports are missed meanwhile, but you were playing all along."""
    await world.pc.open()
    await passes(world, 15)
    world.clock.advance(minutes=off)
    await world.pc.report()
    await passes(world, 14 - off)
    assert (await now(world))[1] is None
    await passes(world, 1)
    assert (await now(world))[1]["kind"] == "nudge"


@pytest.mark.parametrize("closed", [False, True])
async def test_only_the_watcher_stops(world, closed):
    """Updated, or the PC shuts down."""
    await world.pc.open()
    await passes(world, 25)
    if closed:
        await world.pc.close(stopping=True)
    else:
        await world.pc.report(stopping=True)   # with the game still in front
    for _ in range(9):
        await world.tick(minutes=1)
    assert (await now(world))[1] is None
    for _ in range(60):
        await world.tick(minutes=1)
    assert await now(world) == (None, None) and pushed(world) == []


# ---------- when it stays quiet ----------

@pytest.mark.parametrize("why", ["quiet", "rest", "doing", "hungry", "tired", "out"])
async def test_it_is_skipped_and_not_kept_for_later(world, why):
    await world.pc.open()
    await passes(world, 25)
    if why == "quiet":
        await put(world, "quiet_hours", {"start": "12:20", "end": "12:40"})
    elif why == "rest":
        await world.phone.http.put("/v1/rest", json={"minutes": 10})
    elif why == "doing":   # "Still on it?" is what comes then
        doing = await world.phone.answer(await nudge(world, "Gym"), "doing")
    else:
        q = await world.phone.answer(await blocked(world, "Gym"), why)
        if q is not None:   # something tiny
            await world.phone.answer(q, "no")
    await passes(world, 6)
    if why == "doing":
        await world.phone.answer(doing, "completed")
    await passes(world, 24)
    assert await how_often(world) == 0 and (await now(world))[0] is not None   # you're still playing


async def test_a_game_that_started_before_quiet_hours_ended(world):
    """Skipped in the night means skipped for that sitting. The next one counts."""
    await put(world, "quiet_hours", {"start": "11:00", "end": "13:00"})
    await world.pc.open()
    await passes(world, 120)
    assert await how_often(world) == 0
    await world.pc.close()
    await passes(world, 11)
    await told(world)


async def test_a_phone_that_cannot_show_it(world):
    await connect(world, ["timer"])
    await world.pc.open()
    await passes(world, 40)
    assert (await now(world))[1] is None


async def test_it_takes_the_place_of_a_suggestion_that_was_showing(world):
    await world.pc.open()
    await passes(world, 29)
    q = (await world.phone.http.post("/v1/free")).json()["question"]
    await passes(world, 1)
    _, new = await now(world)
    assert new["text"].startswith("You've been") and (await world.phone.get(q["id"]))["status"] == "replaced"


async def test_a_chore_that_runs_by_itself_is_done_while_you_play(world):
    """The game's notification leaves its reminder alone. Only your answer ends it."""
    world.asana.add("9", "Bread machine (10)", due_on=DAY)
    await world.sync()
    await world.phone.answer(await world.phone.answer(await nudge(world, "Bread machine"), "doing"), "running")
    await world.tick(minutes=121)
    _, reminder = await now(world)
    assert reminder["text"] == "Bread machine should be done by now."
    q = await told(world)
    assert "bread machine" not in q["text"].lower()   # that's asked already
    await world.phone.answer(q, "dismiss")
    assert (await now(world))[1]["id"] == reminder["id"]
    assert await world.phone.answer(reminder, "completed") is None


# ---------- when something goes wrong ----------

async def test_the_push_fails_and_is_tried_again(world, google):
    google.status = 503
    await world.pc.open()
    await passes(world, 31)
    assert pushed(world) == []
    google.status = 200
    await passes(world, 0.5, step=30)
    assert pushed(world) == ["question"]


async def test_a_phone_that_is_gone_is_not_told_about_the_next_game(world, google):
    google.status = 404
    await world.pc.open()
    await passes(world, 31)
    assert await rows(world, "SELECT count(*) FROM phone") == [(0,)]
    await world.pc.close()
    await passes(world, 11)
    await world.pc.open()
    await passes(world, 31)
    assert await how_often(world) == 1


async def test_an_error_while_pushing_does_not_reach_the_watcher(world, monkeypatch):
    async def breaks(now):
        raise RuntimeError("boom")
    monkeypatch.setattr(world.parts.service.pusher, "run", breaks)
    assert (await world.pc.report())["ok"] is True
    await asyncio.sleep(0.2)   # it's pushed after the reply
    (said,) = await world.asked("notice")
    assert "RuntimeError" in said and "boom" not in said



async def test_a_restart_is_fine_while_you_play(world):
    """Nothing's timed to the second any more, so the updater doesn't wait for a game."""
    await world.pc.open()
    await passes(world, 29)
    assert (await world.http["updater"].get("/v1/restart-ok")).json() == {"ok": True}


# ---------- two computers ----------

@pytest.fixture
async def laptop(world):
    async with world.pool.connection() as c:
        key = await keys.new(c, "watcher", "laptop")
    async with httpx.AsyncClient(base_url=world.http["watcher"].base_url, headers={"Authorization": f"Bearer {key}"}) as http:
        yield Computer(world, http)


async def test_a_game_on_either_computer(world, laptop):
    await world.pc.open()
    await passes(world, 15, world.pc, laptop)
    await world.pc.close()
    await laptop.open("Stardew Valley")   # the same sitting, on another computer
    await passes(world, 14, world.pc, laptop)
    assert (await now(world))[1] is None
    await passes(world, 1, world.pc, laptop)
    assert (await now(world))[1]["kind"] == "nudge"
    await laptop.close(stopping=True)
    await passes(world, 11)
    assert (await now(world))[0] is None


async def test_a_laptop_that_goes_silent_does_not_keep_you_playing(world, laptop):
    await laptop.open()
    await passes(world, 20, world.pc, laptop)
    await passes(world, 40)   # its lid is shut, and only the PC reports
    assert await now(world) == (None, None) and pushed(world) == []


async def test_reports_from_both_at_once(world, laptop):
    await world.pc.open()
    await laptop.open()
    await passes(world, 29, world.pc, laptop)
    world.clock.advance(minutes=1)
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
    await world.pc.report(front={"kind": "game", "program": "x.exe", "name": None, "since": at(world, -30)})
    assert (await now(world))[1]["text"] == "You've been playing for 30 minutes. Start laundry?"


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
