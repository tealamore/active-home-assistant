"""Videos, from the watchers' reports to the notification: what counts as watching, and what's only on in the background."""
from __future__ import annotations

from datetime import timedelta

import pytest

from tests.test_new_day import put
from tests.test_questions import UTC, ids, rows
from tests.test_sessions import NOON, at, google, how_often, laptop, now, pushed, world   # noqa: F401  (fixtures too)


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


# ---------- what counts as watching ----------

async def test_the_video_you_are_in(world, pc):
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 29.5, pc)
    session, q = await now(world)
    assert (session["kind"], session["started_at"], q, pushed(world)) == ("video", at(world, -29.5), None, [])
    await minutes(world, 1, pc)
    session, q = await now(world)
    assert (q["text"], q["alert"], q["session_id"]) == ("You've been watching for 30 minutes. Start laundry?", "normal", session["id"])
    assert ids(q) == ["doing", "another"] and pushed(world) == ["question"]
    await minutes(world, 180, pc)
    assert await how_often(world) == 1 and pushed(world) == []


async def test_on_the_other_screen_without_touching_anything(world, pc):
    pc.play(in_front=False)
    await minutes(world, 29.5, pc)
    assert (await now(world))[1] is None
    await minutes(world, 1, pc)
    assert (await now(world))[1]["kind"] == "nudge"


async def test_in_the_background_while_you_work_it_never_says_a_thing(world, pc):
    pc.play(in_front=False, typing=True)
    await minutes(world, 60, pc)
    assert await now(world) == (None, None)
    assert await rows(world, "SELECT * FROM sessions") == []


async def test_a_new_song_now_and_then_is_not_watching(world, pc):
    """You go to its tab for a minute, and back to work for four."""
    for _ in range(12):
        pc.play(in_front=True, typing=True)
        await minutes(world, 1, pc)
        pc.play(in_front=False, typing=True)
        await minutes(world, 4, pc)
    assert (await now(world))[1] is None and pushed(world) == []


async def test_one_click_somewhere_else_changes_nothing(world, pc):
    """On the other screen, so for 5 minutes after the click it can't tell. You were watching all along."""
    pc.play(in_front=False)
    await minutes(world, 20, pc)
    pc.touch()
    await minutes(world, 10.5, pc)
    assert (await now(world))[1]["kind"] == "nudge"


async def test_paused_does_not_count(world, pc):
    pc.play(in_front=True)
    await minutes(world, 20, pc)
    pc.stop()
    await minutes(world, 3, pc)
    assert (await now(world))[1] is None
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 9, pc)
    assert (await now(world))[1] is None and pushed(world) == []   # 29 minutes of watching so far
    await minutes(world, 1.5, pc)
    assert (await now(world))[1]["kind"] == "nudge"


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
    await minutes(world, 40, pc, screen)
    assert await now(world) == (None, None)
    pc.typing = False
    await minutes(world, 31, pc, screen)
    assert (await now(world))[1]["kind"] == "nudge"


# ---------- a game wins ----------

async def test_a_game_wins_over_a_video(world, pc):
    """With a controller, so nothing is typed while YouTube runs."""
    pc.play(in_front=False)
    await world.pc.open()
    await minutes(world, 30, pc)
    session, q = await now(world)
    assert (session["kind"], q["text"]) == ("game", "You've been playing for 30 minutes. Start laundry?")


async def test_a_game_and_then_a_video_is_one_sitting(world, pc):
    """It was on the other screen all along, and with a controller nothing is typed. The time in both counts together."""
    pc.play(in_front=False)
    await world.pc.open()
    await minutes(world, 20, pc)
    playing, _ = await now(world)
    world.pc.game = None
    await minutes(world, 9.5, pc)
    session, q = await now(world)
    assert (session["id"], session["kind"], q, pushed(world)) == (playing["id"], "video", None, [])
    await minutes(world, 1, pc)
    assert (await now(world))[1]["text"] == "You've been playing and watching for 30 minutes. Start laundry?"
    await minutes(world, 120, pc)
    assert await how_often(world) == 1


async def back_and_forth(world, pc, video: float, game: float, times: int) -> None:
    pc.play(in_front=True)
    for _ in range(times):
        world.pc.game = None
        await minutes(world, video, pc)
        await world.pc.open()
        await minutes(world, game, pc)
    world.pc.game = None


@pytest.mark.parametrize("video, game", [(31, 0.5), (31, 5), (31, 15), (31, 40), (5, 31)])
async def test_a_look_at_the_other_brings_nothing_more(world, pc, video, game):
    await back_and_forth(world, pc, video, game, 3)
    await minutes(world, 31, pc)
    assert await how_often(world) == 1
    assert await rows(world, "SELECT count(*) FROM sessions") == [(1,)]


async def test_short_ones_add_up(world, pc):
    """Videos with a minute of a game now and then."""
    await back_and_forth(world, pc, 14, 1, 1)
    await minutes(world, 14, pc)
    assert (await now(world))[1] is None
    await minutes(world, 1.5, pc)
    assert (await now(world))[1]["text"].startswith("You've been playing and watching for 30 minutes.")


async def test_after_a_real_break_from_both_the_next_one_counts(world, pc):
    await back_and_forth(world, pc, 31, 5, 1)
    pc.stop()
    await minutes(world, 11, pc)
    assert (await now(world))[0] is None
    pc.play(in_front=True)
    pc.touch()
    await minutes(world, 29, pc)
    assert await how_often(world) == 1
    await minutes(world, 1.5, pc)
    assert await how_often(world) == 2
    assert (await now(world))[1]["text"].startswith("You've been watching for 30 minutes.")


# ---------- left on overnight ----------

async def the_morning(world, pc) -> int:
    """Quiet hours are from 13:00 to 15:00. You fall asleep at 13:20. Returns how many notifications come from 15:00 to 16:00."""
    await put(world, "quiet_hours", {"start": "13:00", "end": "15:00"})
    await minutes(world, 45, pc)
    pc.play(in_front=True)
    await minutes(world, 35, pc)
    pc.touch()
    await minutes(world, 100, pc)
    assert world.clock.now == NOON + timedelta(hours=3) and await how_often(world) == 0
    await minutes(world, 60, pc)
    return await how_often(world)


async def test_a_video_left_on_overnight_leaves_the_morning_alone(world, pc):
    assert await the_morning(world, pc) == 0
    assert (await now(world))[0] is None
    pc.touch()
    await minutes(world, 29, pc)
    assert (await now(world))[1] is None
    await minutes(world, 2, pc)
    assert (await now(world))[1]["kind"] == "nudge"
