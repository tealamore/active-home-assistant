"""Videos, from the watchers' reports to the question: what counts as watching, and what's only on in the background."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from tests.test_questions import UTC, ids, nudge, rows
from tests.test_sessions import NOON, at, google, now, nudges, passes, pushed, reply, world   # noqa: F401  (fixtures too)
from tests.test_new_day import put
from tests.test_watcher import laptop   # noqa: F401


class Screen:
    """What a computer's watcher says about its Firefox: a video in the tab you're in, on the other screen, or none."""

    def __init__(self, world, pc):
        self.world, self.pc, self.since, self.typing = world, pc, None, False
        self.touch()

    def play(self, in_front: bool, typing: bool = False, site="youtube.com"):
        if self.since is None:
            self.since = self.world.clock.now
        self.front, self.typing, self.site = in_front, typing, site

    def stop(self):
        self.since = None

    async def report(self, **fields):
        if self.typing:
            self.touch()
        playing = [{"site": self.site, "in_front": self.front, "since": self.since.strftime(UTC)}] if self.since else []
        await self.pc.report(playing=playing, idle_seconds=int((self.world.clock.now - self.used).total_seconds()), **fields)

    def touch(self):
        self.used = self.world.clock.now


@pytest.fixture
def pc(world):   # noqa: F811
    return Screen(world, world.pc)


async def minutes(world, count: float, *screens):   # noqa: F811
    """Time goes by with a report every 30 seconds, as in real life."""
    for _ in range(round(count * 2)):
        world.clock.advance(seconds=30)
        for screen in screens:
            await screen.report()
        await world.tick()


async def asked(world, pc) -> dict:   # noqa: F811
    pc.play(in_front=True)
    await minutes(world, 16, pc)
    _, q = await now(world)
    assert q["kind"] == "how_long"
    return q


# ---------- what counts as watching ----------

async def test_the_video_you_are_in_asks_after_15_minutes(world, pc):
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 14.5, pc)
    assert await now(world) == (None, None) and pushed(world) == []
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (session["kind"], session["state"], q["session_id"]) == ("video", "playing", session["id"])
    assert (q["text"], ids(q)) == ("Watching youtube.com. How long?", ["60", "120", "working"])


async def test_on_the_other_screen_without_touching_anything(world, pc):
    pc.play(in_front=False)
    await minutes(world, 14.5, pc)
    assert (await now(world))[1] is None
    await minutes(world, 1, pc)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_in_the_background_while_you_work_it_never_asks(world, pc):
    pc.play(in_front=False, typing=True)
    await minutes(world, 60, pc)
    assert await now(world) == (None, None)
    assert await rows(world, "SELECT * FROM sessions") == []


async def test_a_new_song_now_and_then_is_not_watching(world, pc):
    """You go to its tab for a minute, and back to work for four."""
    for _ in range(8):
        pc.play(in_front=True, typing=True)
        await minutes(world, 1, pc)
        pc.play(in_front=False, typing=True)
        await minutes(world, 4, pc)
    assert await now(world) == (None, None)


async def test_one_click_somewhere_else_changes_nothing(world, pc):
    """On the other screen, so for 5 minutes after the click it can't tell. You were watching all along."""
    pc.play(in_front=False)
    await minutes(world, 8, pc)
    pc.touch()
    await minutes(world, 7.5, pc)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_paused_does_not_count(world, pc):
    pc.play(in_front=True)
    await minutes(world, 10, pc)
    pc.stop()
    await minutes(world, 3, pc)
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 4, pc)
    assert await now(world) == (None, None) and pushed(world) == []   # 14 minutes of watching so far
    await minutes(world, 1.5, pc)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_a_site_that_is_not_for_videos_is_dropped(world, pc):
    pc.play(in_front=True, site="mybank.example")
    await minutes(world, 20, pc)
    assert await now(world) == (None, None)
    assert await rows(world, "SELECT video, video_since FROM watchers") == [(None, None)]


async def test_the_site_in_front_counts_before_the_others(world):
    async with world.pool.connection() as c:
        await c.execute("INSERT INTO watcher_lists VALUES ('video_sites', 'twitch.tv')")
    for front, expected in ((True, "twitch.tv"), (False, "youtube.com")):
        await world.pc.report(playing=[{"site": "youtube.com", "in_front": False, "since": at(world, -9)},
                                       {"site": "twitch.tv", "in_front": front, "since": at(world, -2)}])
        assert await rows(world, "SELECT video FROM watchers") == [(expected,)]


@pytest.mark.parametrize("fields", [
    {"playing": "youtube.com"}, {"playing": ["youtube.com"]}, {"idle_seconds": -1}, {"idle_seconds": "4"},
    {"playing": [{"site": "youtube.com", "in_front": 1, "since": "2026-12-12T18:00:00Z"}]},
    {"playing": [{"site": 5, "in_front": True, "since": "2026-12-12T18:00:00Z"}]},
    {"playing": [{"site": "youtube.com", "in_front": True, "since": None}]},
])
async def test_bad_reports(world, fields):
    assert (await world.pc.report(status=400, **fields))["error"]["code"] == "bad_field"


async def test_a_watcher_that_says_nothing_about_videos(world):
    await world.pc.report(playing=None, idle_seconds=None)
    assert await now(world) == (None, None)


# ---------- two computers ----------

async def test_typing_on_the_pc_with_a_video_on_the_laptop(world, pc, laptop):
    screen = Screen(world, laptop)
    screen.play(in_front=True)
    pc.typing = True
    await minutes(world, 20, pc, screen)
    assert await now(world) == (None, None)
    pc.typing = False
    await minutes(world, 16, pc, screen)
    assert (await now(world))[1]["kind"] == "how_long"


# ---------- a game wins ----------

async def test_a_game_wins_over_a_video(world, pc):
    """With a controller, so nothing is typed while YouTube runs."""
    pc.play(in_front=False)
    await world.pc.open()
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (session["kind"], q["text"]) == ("game", "Playing The Witcher 3. How long?")


async def test_a_game_ends_the_plan_for_a_video(world, pc):
    video, _ = await reply(world, await asked(world, pc), "60")
    pc.play(in_front=False)
    await world.pc.open()
    await pc.report()
    assert (await now(world))[0]["id"] == video["id"]   # not in the first 20 seconds
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (session["kind"], ids(q)) == ("game", ["60", "120", "no_plan"])
    assert await nudges(world) == []
    world.pc.game = None
    pc.play(in_front=True)
    await minutes(world, 9, pc)
    assert (await now(world))[0]["kind"] == "game"   # it can still come back
    await minutes(world, 20, pc)
    assert (await now(world))[0]["kind"] == "video"


async def test_a_video_after_a_game_gets_its_own_15_minutes(world, pc):
    """It was on the other screen all along, and with a controller nothing is typed."""
    pc.play(in_front=False)
    await world.pc.open()
    await minutes(world, 1, pc)
    await reply(world, (await now(world))[1], "120")
    await minutes(world, 60, pc)
    world.pc.game = None
    await minutes(world, 14, pc)
    session, q = await now(world)
    assert session is None and (q is None or q["kind"] == "nudge")
    await minutes(world, 2, pc)
    assert (await now(world))[1]["text"] == "Watching youtube.com. How long?"


async def test_a_game_that_opens_while_you_do_the_chore(world, pc):
    ring = await ringing(world, pc)
    _, doing = await reply(world, ring, "doing")
    await world.pc.open()
    await minutes(world, 2, pc)
    assert (await now(world))[0]["state"] == "paused"
    await reply(world, doing, "stop")
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (session["kind"], q["kind"]) == ("game", "how_long")


# ---------- the plan, and the end of it ----------

async def ringing(world, pc, option="60") -> dict:
    session, _ = await reply(world, await asked(world, pc), option)
    await minutes(world, (datetime.fromisoformat(session["ring_at"]) - world.clock.now).total_seconds() / 60, pc)
    _, q = await now(world)
    assert (q["kind"], q["alert"]) == ("time_up", "ring")
    return q


async def test_the_chore_and_then_it_asks_again(world, pc):
    _, doing = await reply(world, await ringing(world, pc), "doing")
    await minutes(world, 5, pc)
    session, q = await reply(world, doing, "completed")
    assert (session["state"], q["text"]) == ("playing", "Watching youtube.com. How long?")


async def test_a_video_started_well_after_the_chore_gets_its_15_minutes(world, pc):
    _, doing = await reply(world, await ringing(world, pc), "doing")
    pc.stop()
    await minutes(world, 20, pc)
    await reply(world, doing, "completed")
    await minutes(world, 1, pc)
    assert await now(world) == (None, None)
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 14, pc)
    assert await now(world) == (None, None)
    await minutes(world, 2, pc)
    assert (await now(world))[1]["kind"] == "how_long"


@pytest.mark.parametrize("how,after", [("working", 5), ("stopped", 10)])
async def test_the_end_of_watching(world, pc, how, after):
    """5 minutes of something else with the video on, or 10 without it. The chore gets one quiet mention."""
    session, _ = await reply(world, await asked(world, pc), "60")
    if how == "working":
        pc.play(in_front=False, typing=True)
    else:
        pc.stop()
    await minutes(world, after - 1, pc)
    assert (await now(world))[0]["id"] == session["id"] and await nudges(world) == []
    await minutes(world, 2, pc)
    assert (await now(world))[0] is None
    ((text, alert),) = await nudges(world)
    assert text.startswith("Done watching? Time for ") and alert == "normal"


async def test_a_plan_still_rings_in_the_first_minutes_of_something_else(world, pc):
    session, _ = await reply(world, await asked(world, pc), "60")
    left = (datetime.fromisoformat(session["ring_at"]) - world.clock.now).total_seconds() / 60
    await minutes(world, left - 2, pc)
    pc.play(in_front=False, typing=True)
    pushed(world)
    await minutes(world, 2, pc)
    assert (await now(world))[1]["kind"] == "time_up" and "session_closed" not in pushed(world)


async def test_paused_while_it_rings(world, pc):
    await ringing(world, pc)
    pc.stop()
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (session["state"], q["kind"], q["alert"]) == ("closed", "nudge", "silent")


# ---------- I'm working ----------

async def test_im_working_keeps_videos_quiet_for_an_hour(world, pc):
    pushed(world)
    session, q = await reply(world, await asked(world, pc), "working")
    assert (session, q) == (None, None)
    await minutes(world, 59, pc)
    assert await now(world) == (None, None) and await nudges(world) == []
    await minutes(world, 2, pc)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_games_still_ask_while_youre_working(world, pc):
    await reply(world, await asked(world, pc), "working")
    await world.pc.open()
    await minutes(world, 1, pc)
    assert (await now(world))[1]["text"] == "Playing The Witcher 3. How long?"


async def test_nudges_still_come_when_you_say_it_every_hour(world, pc):
    """Not in the 30 minutes after you've said it. Then one, since nothing's been crossed off today, and
    the next 90 minutes later, or once those 30 minutes are over."""
    await put(world, "nudges", 1)
    await put(world, "explore_percent", 0)
    pc.play(in_front=True)
    said, nudged = [], []
    for minute in range(1, 300):
        await minutes(world, 1, pc)
        _, q = await now(world)
        if q is not None and q["kind"] == "how_long":
            await reply(world, q, "working")
            said.append(minute)
        if len(await rows(world, "SELECT 1 FROM suggestions WHERE rule = 'nudge'")) > len(nudged):
            nudged.append(minute)
    assert said == [15, 75, 135, 195, 255] and nudged == [45, 165, 285]


async def test_im_working_is_only_for_videos(world, pc):
    q = await asked(world, pc)
    assert (await world.phone.post(q, "no_plan")).status_code == 400
    await reply(world, q, "working")
    await world.pc.open()
    await minutes(world, 1, pc)
    assert (await world.phone.post((await now(world))[1], "working")).status_code == 400


async def test_im_working_said_with_no_signal(world, pc):
    """The question had run out by the time it got here. The hour counts from the tap."""
    q, tapped = await asked(world, pc), world.clock.now
    await minutes(world, 20, pc)
    assert (await now(world))[0]["ring_at"] is not None
    assert await reply(world, q, "working", answered_at=tapped.strftime(UTC)) == (None, None)
    assert await rows(world, "SELECT value #>> '{}' FROM settings WHERE key = 'working_since'") == [(tapped.isoformat(),)]


# ---------- left on overnight ----------

async def the_morning(world, pc) -> list[tuple]:
    """Quiet hours are from 13:00 to 15:00. You fall asleep at 13:20 without having said how long.
    Returns what's asked or rings from 15:00 to 16:00."""
    await put(world, "quiet_hours", {"start": "13:00", "end": "15:00"})
    await asked(world, pc)
    await minutes(world, 64, pc)
    pc.touch()
    await minutes(world, 160, pc)
    return await rows(world, "SELECT DISTINCT kind FROM questions WHERE session_id IS NOT NULL AND told_at >= %s",
                      NOON + timedelta(hours=3))


async def test_a_video_left_on_overnight_leaves_the_morning_alone(world, pc):
    assert await the_morning(world, pc) == []
    assert (await now(world))[0] is None
    pc.touch()
    await minutes(world, 14, pc)
    assert (await now(world))[0] is None
    await minutes(world, 2, pc)
    assert (await now(world))[1]["kind"] == "how_long"


async def test_a_video_left_on_overnight_can_count(world, pc):
    await put(world, "overnight_videos", 1)
    assert await the_morning(world, pc) == [("time_up",)]


# ---------- nudges ----------

async def test_nudges_come_with_a_video_in_the_background(world, pc):
    """Music while you work, and its tab for a minute every half hour: that's no break from the list, so
    after the first nudge the next one comes 90 minutes later, as without any music."""
    await put(world, "nudges", 1)
    await put(world, "nudge_again_minutes", 1000)
    await put(world, "explore_percent", 0)
    for _ in range(4):
        pc.play(in_front=True, typing=True)
        await minutes(world, 1, pc)
        pc.play(in_front=False, typing=True)
        await minutes(world, 29, pc)
    assert await rows(world, "SELECT count(*) FROM suggestions WHERE rule = 'nudge'") == [(2,)]


async def test_no_nudge_while_you_watch(world, pc):
    await nudge(world)
    await asked(world, pc)
    assert await nudges(world) == []
