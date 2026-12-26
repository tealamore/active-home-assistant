"""Chores outside aren't suggested in the dark, or with rain, snow or a storm before they'd be done."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from assistant import pick, settings, weather
from assistant.possible import BAD, DARK, DARK_SOON, Possible
from tests.helpers import add_task
from tests.live import live_world
from tests.test_app_calls import listing
from tests.test_home import evening, is_home
from tests.test_integration import ENV, START
from tests.test_new_day import put
from tests.test_questions import DAY, Phone, labels, nudge, rows
from tests.test_reminders import connect
from tests.test_sessions import KINDS, Computer, asked, now, reply
from tests.stubs import StubFirebase

CHI, HERE = ZoneInfo("America/Chicago"), (41.88, -87.63)
NOON = datetime(2026, 6, 13, 12, tzinfo=CHI)   # a long light day, so only the weather matters
CLEAR, SNOW, HEAVY_RAIN, STORM, FOG = 0, 73, 65, 95, 45


async def forecast(conn, now, codes=None, chances=None, hours=48, old=timedelta()):
    """The weather by the hours from now: {1: SNOW} is snow in the hour that ends an hour from the last full one."""
    begins = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    await weather.store(conn, [weather.ForecastHour(begins + timedelta(hours=i), (chances or {}).get(i, 0), 0.0, (codes or {}).get(i, CLEAR))
                               for i in range(hours)], now - old)


async def suggested(conn, now=NOON, location=HERE, at=None) -> list[str]:
    units, _ = await pick.candidates(conn, now, CHI, location, at)
    return sorted(u.name for u in units)


async def yard(conn, day="2026-06-13", minutes=60):
    await add_task(conn, f"Mow ({minutes})", due=day, category="outside")
    await add_task(conn, "Sweep (10)", due=day, category="home")


# ---------- the weather ----------

@pytest.mark.parametrize("codes, chances, fine", [
    ({}, {}, True), ({1: SNOW}, {}, False), ({1: HEAVY_RAIN}, {}, False), ({1: STORM}, {}, False), ({1: FOG}, {}, True),
    ({}, {1: 50}, False), ({}, {1: 49}, True),
    ({0: SNOW}, {0: 100}, True),     # that hour is over at noon
    ({2: SNOW}, {}, False),          # from 1 PM, and mowing takes until 1:20
    ({3: SNOW}, {3: 100}, True)])    # from 2 PM, when it's done
async def test_nothing_may_fall_until_it_is_done(conn, codes, chances, fine):
    await yard(conn)
    now = NOON + timedelta(minutes=20)
    await forecast(conn, now, codes, chances)
    assert await suggested(conn, now) == (["Mow", "Sweep"] if fine else ["Sweep"])


async def test_an_old_or_missing_forecast_is_no_reason(conn):
    await yard(conn)
    assert await suggested(conn) == ["Mow", "Sweep"]
    await forecast(conn, NOON, dict.fromkeys(range(48), STORM), old=timedelta(hours=3))
    assert await suggested(conn) == ["Sweep"]
    assert await suggested(conn, NOON + timedelta(minutes=1)) == ["Mow", "Sweep"]


async def test_how_likely_counts_can_be_changed(conn):
    await yard(conn)
    await forecast(conn, NOON, chances={1: 30})
    assert await suggested(conn) == ["Mow", "Sweep"]
    await settings.put(conn, "rain_percent", 30)
    assert await suggested(conn) == ["Sweep"]


async def test_a_forecast_without_codes_still_has_the_rain(conn):
    """Open-Meteo leaves them out, or sends something else."""
    body = {"time": [int(NOON.timestamp()) + 3600 * i for i in range(3)], "precipitation_probability": [0, 90, 0],
            "precipitation": [0, 1, 0]}
    for codes in (None, [1], "x"):
        assert [r.code for r in weather.parse({"hourly": {**body, "weather_code": codes}})] == [None] * 3
    parsed = weather.parse({"hourly": {**body, "weather_code": [100, True, 75]}})
    assert [r.code for r in parsed] == [None, None, 75]
    await yard(conn)
    await weather.store(conn, parsed, NOON)
    assert await suggested(conn) == ["Sweep"]


async def test_why_not(conn):
    async def why(now, minutes=60):
        unit = pick.Unit({"category": "outside", "guessed_category": None, "at_home": None}, "", 0.0, minutes)
        return (await Possible.load(conn, now, HERE)).why_not(unit)
    assert await why(NOON) is None and await why(NOON.replace(hour=23)) == DARK
    assert await why(NOON.replace(hour=20)) == DARK_SOON   # the sun sets at 8:27 PM
    assert await why(NOON.replace(hour=20), 20) is None and await why(NOON.replace(hour=20), None) == DARK_SOON
    for code, what in ((HEAVY_RAIN, weather.RAIN), (SNOW, weather.SNOW), (STORM, weather.STORM)):
        await forecast(conn, NOON, {1: code})
        assert await why(NOON) == BAD[what]
    assert await why(NOON, 999_999) == DARK_SOON   # a mistyped estimate


# ---------- the dark ----------

@pytest.mark.parametrize("clock, fine", [("06:50", False), ("07:20", True), ("15:15", True), ("15:30", False), ("18:00", False)])
async def test_only_in_daylight(conn, clock, fine):
    """In December the sun is up from 7:08 to 4:20 there, and mowing takes an hour."""
    await yard(conn, "2026-12-12")
    now = datetime.fromisoformat(f"2026-12-12T{clock}").replace(tzinfo=CHI)
    assert await suggested(conn, now) == (["Mow", "Sweep"] if fine else ["Sweep"])


async def test_without_a_location_it_does_not_know(conn):
    await yard(conn, "2026-12-12")
    assert await suggested(conn, datetime(2026, 12, 12, 23, tzinfo=CHI), location=None) == ["Mow", "Sweep"]


async def test_only_what_is_filed_under_outside(conn):
    for name, more in (("Walk", {}), ("Rake", {"guessed_category": "outside"}), ("Dust", {"category": "home"})):
        await add_task(conn, f"{name} (10)", due="2026-12-12", **more)
    assert await suggested(conn, datetime(2026, 12, 12, 23, tzinfo=CHI)) == ["Dust", "Walk"]


# ---------- in the app ----------

@pytest.fixture(scope="module")
def google():
    return StubFirebase()


@pytest.fixture
async def world(conn, google):
    """3 PM in December, so it's light for another 80 minutes."""
    google.pushes.clear()
    google.status, google.good = 200, ""

    def tasks(asana):
        asana.add("1", "Shovel (10)", "Category: outside", due_on=DAY)
        asana.add("2", "Dishes (45)", due_on=DAY)
        asana.add("3", "Call mom (30)", due_on=DAY)
    env = {**ENV, "LATITUDE": str(HERE[0]), "LONGITUDE": str(HERE[1])}
    async with live_world(conn, tasks, start=START, env=env, firebase=google) as w:
        w.phone, w.pushes = Phone(w), google.pushes
        await connect(w, KINDS)
        await put(w, "explore_percent", 0)
        w.pc = Computer(w, w.http["watcher"])
        yield w


async def sky(world, **kw):
    async with world.pool.connection() as c:
        await forecast(c, world.clock.now, **kw)


async def test_a_snowy_afternoon(world):
    """No nudge, "I'm free" or tiny task about it. It's on the list, and you can start it yourself."""
    await sky(world, codes=dict.fromkeys(range(48), SNOW))
    names = set()
    for _ in range(2):
        q = (await world.phone.http.post("/v1/free", json={})).json()["question"]
        names.add(labels(q)[0])
        await world.phone.answer(await world.phone.answer(q, "not_this"), "not_today")
    assert names == {"Dishes", "Call mom"}
    assert (await world.phone.http.post("/v1/free", json={})).json()["question"] is None
    (shovel,) = [t for t in (await listing(world))["tasks"] if t["name"] == "Shovel"]
    assert shovel["can_start"]
    r = await world.phone.http.post("/v1/starts", json={
        "id": "3f0c9a2e-0000-4000-8000-000000000001", "task_gid": "1", "started_at": world.clock.now.isoformat()})
    assert r.json()["question"]["text"] == "Doing: Shovel"


async def test_a_break_after_sunset(world):
    """At 3 it's light, but not when the hours you chose are over."""
    session, q = await reply(world, await asked(world), "120")
    assert "Shovel" not in labels(q) and session["chore"]["name"] == "Dishes"


async def test_rain_on_the_way_changes_the_next_ring(world):
    await reply(world, await asked(world), "60")
    q = (await now(world))[1]
    session, _ = await reply(world, q, "task", task_gid="1")
    assert session["chore"]["name"] == "Shovel"
    await world.tick(minutes=1)
    assert (await now(world))[0]["chore"]["name"] == "Shovel"
    await sky(world, codes={2: HEAVY_RAIN})
    await world.tick(minutes=1)
    after = (await now(world))[0]
    assert after["chore"]["name"] == "Dishes" and after["ring_at"] == session["ring_at"]


async def test_one_you_snoozed_until_it_rains(world):
    await world.phone.answer(await nudge(world, "Shovel"), "snooze")
    await sky(world, codes={1: HEAVY_RAIN})
    await world.tick(minutes=15)
    assert await rows(world, "SELECT status FROM questions WHERE name = 'Shovel' ORDER BY created_at") == [("answered",), ("expired",)]


async def test_the_evening_says_why(world):
    await put(world, "nudges_a_day", 0)
    world.clock.advance(hours=3)
    assert await evening(world) == [("2 tasks are left today (75 minutes). 1 more is outside, and it's dark.",)]


async def test_the_evening_while_you_are_out_in_the_dark(world):
    """Each is counted once: what's at home, outside or not, is for when you're home."""
    await put(world, "nudges_a_day", 0)
    world.asana.add("4", "Walk the lake (40)", "Category: outside\nAt home: no", due_on=DAY)
    await world.sync()
    await is_home(world, False)
    world.clock.advance(hours=3)
    assert await evening(world) == [("1 task is left today (30 minutes). 2 more are for when you're home."
                                      " 1 more is outside, and it's dark.",)]
