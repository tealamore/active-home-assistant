"""I'm free, rest, settings, status and sync, as the app calls them."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from tests.live import live_world
from tests.test_new_day import put
from tests.test_questions import DAY, UTC, Phone, add_tasks, ids, labels, nudge, rows


@pytest.fixture
async def world(conn):
    async with live_world(conn, add_tasks) as w:   # Saturday 15:00 in Chicago
        w.phone = Phone(w)
        yield w


async def call(world, method, path, body=None, status=200):
    r = await world.phone.http.request(method, path, json=body)
    assert r.status_code == status, r.text
    return r.json()


async def free(world):
    return (await call(world, "POST", "/v1/free"))["question"]


# ---------- I'm free ----------

async def test_free_then_something_else(world):
    q = await free(world)
    assert (q["kind"], q["text"], ids(q)) == ("nudge", "Start laundry?", ["doing", "snooze", "not_this", "another"])
    seen = labels(q)
    while (q := await world.phone.answer(q, "another"))["kind"] == "nudge":   # each one is something new
        assert labels(q)[0] not in seen or labels(q)[0] in ("study", "read")
        seen += labels(q)
    assert (q["kind"], q["alert"], q["text"]) == ("notice", "silent", "That's everything I can suggest for now.")
    assert seen[0] == "Laundry" and {"Gym", "Water plants"} <= set(seen)
    assert await free(world) is None


async def test_free_in_quiet_hours_and_rest_since_you_asked(world):
    await call(world, "PUT", "/v1/rest", {"minutes": 60})
    await put(world, "quiet_hours", {"start": "14:00", "end": "16:00"})
    assert (await free(world))["kind"] == "nudge"


async def test_a_nudge_you_did_not_ask_for_has_no_something_else(world):
    q = await nudge(world)
    assert "another" not in ids(q) and (await world.phone.post(q, "another")).status_code == 400


async def test_free_gets_ahead(world):
    for t in world.asana.tasks.values():
        t["due_on"] = "2026-12-14"
    await world.sync()
    assert (await free(world))["text"] == "Start laundry? It's due Monday, so you'd be getting ahead."


async def test_doing_it_and_the_log(world):
    q = await free(world)
    await world.phone.answer(await world.phone.answer(q, "doing"), "completed")
    assert await rows(world, "SELECT rule, response FROM suggestions") == [("free", "none")]
    assert await rows(world, "SELECT model, mode FROM bandit_decisions") == [("choice", "shadow")]


# ---------- rest ----------

async def test_rest_and_back(world):
    until = (world.clock.now + timedelta(hours=2)).strftime(UTC)
    assert await call(world, "PUT", "/v1/rest", {"minutes": 120}) == {"rest_until": until}
    assert (await call(world, "GET", "/v1/status"))["rest_until"] == until
    assert await call(world, "PUT", "/v1/rest", {"minutes": 0}) == {"rest_until": None}
    assert await call(world, "PUT", "/v1/rest", {"tonight": True}) == {"rest_until": "2026-12-13T14:30:00Z"}   # 8:30
    world.clock.advance(hours=8)   # 23:00: tonight ends at the same time
    assert await call(world, "PUT", "/v1/rest", {"tonight": True}) == {"rest_until": "2026-12-13T14:30:00Z"}
    world.clock.advance(days=1)
    assert (await call(world, "GET", "/v1/status"))["rest_until"] is None


async def test_tonight_is_tomorrow_once_todays_quiet_hours_are_over(world):
    await call(world, "PUT", "/v1/settings", {"quiet_hours": {"start": "14:00", "end": "14:30"}})   # it's 3 PM
    assert await call(world, "PUT", "/v1/rest", {"tonight": True}) == {"rest_until": "2026-12-13T20:30:00Z"}


@pytest.mark.parametrize("body", [{}, {"minutes": -1}, {"minutes": "60"}, {"minutes": 10081}, {"tonight": False}, {"tonight": 1.0},
                                  {"tonight": "yes"}, {"minutes": 5, "tonight": True}])
async def test_bad_rests(world, body):
    await call(world, "PUT", "/v1/rest", body, 400)
    assert (await call(world, "GET", "/v1/status"))["rest_until"] is None


# ---------- status and settings ----------

async def test_status(world):
    assert await call(world, "GET", "/v1/status") == {
        "rest_until": None, "quiet_hours": {"start": "22:30", "end": "08:30"}, "quiet_now": False, "nudges_today": 0,
        "nudge_engine": "shadow", "pushes": "off",
        "asana": {"on": True, "last_sync": world.clock.now.strftime(UTC), "failures": 0}, "weather_updated_at": None, "at_home": None,
        "updates": "on", "versions": [{"part": "assistant", "device": None, "version": 0, "seen_at": None}]}


async def test_which_version_each_program_has(world):
    now = world.clock.now.strftime(UTC)
    for part, have in (("watcher", 41), ("app", 7)):
        await world.http[part].get(f"/v1/updates/{part}?have={have}")
    assert (await call(world, "GET", "/v1/status"))["versions"][1:] == [
        {"part": "app", "device": "main", "version": 7, "seen_at": now},
        {"part": "watcher", "device": "main", "version": 41, "seen_at": now}]


async def test_pausing_updates(world):
    assert (await call(world, "PUT", "/v1/settings", {"updates": "paused"}))["updates"] == "paused"
    assert (await world.http["updater"].get("/v1/restart-ok")).json() == {"ok": False, "after": None}
    assert (await call(world, "PUT", "/v1/settings", {"updates": "on"}))["updates"] == "on"
    assert (await world.http["updater"].get("/v1/restart-ok")).json() == {"ok": True}


async def test_two_taps_on_free_leave_one_question(world):
    await asyncio.gather(*(free(world) for _ in range(5)))
    assert await rows(world, "SELECT count(*) FROM questions WHERE status = 'open'") == [(1,)]


async def test_changing_settings(world):
    body = {"quiet_hours": {"start": "14:00", "end": "6:30"}, "nudge_engine": "learned", "color": "blue"}
    s = await call(world, "PUT", "/v1/settings", body)
    assert (s["quiet_hours"], s["quiet_now"], s["nudge_engine"]) == ({"start": "14:00", "end": "06:30"}, True, "learned")
    s = await call(world, "PUT", "/v1/settings", {"nudge_engine": "rules"})
    assert (s["quiet_hours"]["start"], s["nudge_engine"]) == ("14:00", "rules")


@pytest.mark.parametrize("body", [
    {}, {"updates": "off"}, {"updates": False}, {"updates": ["on"]}, {"nudge_engine": "rules", "updates": "x"}, {"nudge_engine": "bandit"}, {"nudge_engine": 5}, {"nudge_engine": ["rules"]}, {"quiet_hours": "23:00-08:00"},
    {"quiet_hours": {}}, {"quiet_hours": {"start": "23:00"}}, {"quiet_hours": {"start": "24:00", "end": "08:00"}},
    {"quiet_hours": {"start": "08:00", "end": "8:00"}}, {"quiet_hours": {"start": 23, "end": 8}},
    {"nudge_engine": "rules", "quiet_hours": {"start": "x", "end": "y"}},
])
async def test_bad_settings_change_nothing(world, body):
    before = await rows(world, "SELECT * FROM settings ORDER BY 1")
    await call(world, "PUT", "/v1/settings", body, 400)
    assert await rows(world, "SELECT * FROM settings ORDER BY 1") == before


# ---------- copying Asana now ----------

async def test_sync_now(world):
    world.clock.advance(minutes=5)
    world.asana.add("9", "Vacuum (20)", due_on=DAY)
    now = world.clock.now.strftime(UTC)
    assert await call(world, "POST", "/v1/sync") == {"status": "ok", "last_sync": now}
    assert "Vacuum" in labels(await call(world, "GET", "/v1/tasks"))
    world.asana.status = 503
    world.clock.advance(minutes=5)
    assert await call(world, "POST", "/v1/sync") == {"status": "failed", "last_sync": now}


async def test_many_syncs_at_once(world):
    replies = await asyncio.gather(*(call(world, "POST", "/v1/sync") for _ in range(8)))
    assert {r["status"] for r in replies} == {"ok"}


async def test_only_the_apps_key(world):
    for part in ("watcher", "plugin"):
        for method, path in (("POST", "/v1/free"), ("PUT", "/v1/rest"), ("PUT", "/v1/settings"), ("GET", "/v1/status"),
                             ("POST", "/v1/sync")):
            assert (await world.http[part].request(method, path)).status_code == 403
