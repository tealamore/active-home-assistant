"""What the watchers report: one computer at a time, over real HTTP."""
from __future__ import annotations

import asyncio
import runpy
import sys
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest

from assistant import keys, watcher
from assistant.watcher import Report
from assistant.web import fields
from tests.conftest import TEST_DB
from tests.live import live_world

UTC = "%Y-%m-%dT%H:%M:%SZ"
NOW = datetime(2026, 12, 12, 21, 0, tzinfo=timezone.utc)


class Computer:
    """One PC and its watcher."""

    def __init__(self, world, http):
        self.world, self.http = world, http
        self.start_watcher()

    def start_watcher(self):
        self.run_id, self.seq = str(uuid4()), 0

    def body(self, kind="browser", name=None, minutes=0, **fields) -> dict:
        """What the watcher sends, as in the contract."""
        self.seq += 1
        now = self.world.clock.now
        front = {"kind": kind, "program": name and f"{name}.exe", "name": name, "site": None,
                 "since": (now - timedelta(minutes=minutes)).strftime(UTC)}
        return {"run_id": self.run_id, "seq": self.seq, "sent_at": now.strftime(UTC), "stopping": False, "front": front,
                "playing": [], "idle_seconds": 4, **fields}

    async def report(self, *args, status=200, **kw) -> dict:
        r = await self.http.post("/v1/state", json=self.body(*args, **kw))
        assert r.status_code == status, r.text
        return r.json()


@pytest.fixture
async def world(conn, monkeypatch):
    async with live_world(conn, monkeypatch, lambda asana: None) as w:
        w.pc = Computer(w, w.http["watcher"])
        yield w


@pytest.fixture
async def laptop(world):
    async with world.pool.connection() as c:
        key = await keys.new(c, "watcher", "laptop")
    async with httpx.AsyncClient(base_url=world.http["watcher"].base_url, headers={"Authorization": f"Bearer {key}"}) as http:
        yield Computer(world, http)


async def saved(world, columns="device, front_kind, game") -> list[tuple]:
    async with world.pool.connection() as c:
        cur = await c.execute(f"SELECT {columns} FROM watchers ORDER BY device")
        return [tuple(r.values()) for r in await cur.fetchall()]


# ---------- which computer ----------

async def test_a_game_on_the_pc_and_work_on_the_laptop(world, laptop):
    """`main` is the PC's key here."""
    assert (await world.pc.report("game", "The Witcher 3", 10))["ok"] is True
    await laptop.report("other")
    assert await saved(world) == [("laptop", "other", None), ("main", "game", "The Witcher 3")]
    await laptop.report("game", "Stardew Valley")
    await world.pc.report("none", stopping=True)
    assert await saved(world, "device, game, stopping") == [("laptop", "Stardew Valley", False), ("main", None, True)]


async def test_the_same_run_and_number_from_both_computers(world, laptop):
    """A copied program folder could share a run_id. The key still tells them apart."""
    laptop.run_id = world.pc.run_id
    await world.pc.report("game", "The Witcher 3")
    await laptop.report("other")
    assert await saved(world) == [("laptop", "other", None), ("main", "game", "The Witcher 3")]


async def test_a_report_cannot_name_another_computer(world, laptop):
    await laptop.report("game", "Stardew Valley", device="main")
    assert await saved(world) == [("laptop", "game", "Stardew Valley")]


async def test_a_new_key_for_the_same_computer_carries_on(world, laptop):
    await laptop.report("other")
    async with world.pool.connection() as c:
        new = await keys.new(c, "watcher", "laptop")
    assert (await laptop.http.post("/v1/state", json=laptop.body())).status_code == 401
    laptop.http.headers["Authorization"] = f"Bearer {new}"
    await laptop.report("game", "Stardew Valley")
    assert await saved(world) == [("laptop", "game", "Stardew Valley")]


async def test_many_at_once(world, laptop):
    bodies = [(c, c.body("game", f"Game {i}")) for i in range(10) for c in (world.pc, laptop)]
    replies = await asyncio.gather(*(c.http.post("/v1/state", json=b) for c, b in bodies))
    assert {r.status_code for r in replies} == {200}
    assert await saved(world, "device, game, seq") == [("laptop", "Game 9", 10), ("main", "Game 9", 10)]


# ---------- the reports themselves ----------

async def test_an_old_report_is_ignored(world):
    late = world.pc.body("game", "The Witcher 3")
    await world.pc.report()
    for _ in range(2):
        assert (await world.pc.http.post("/v1/state", json=late)).json()["ok"] is True
    assert await saved(world, "front_kind, seq") == [("browser", 2)]
    world.pc.start_watcher()   # a new run counts from the start
    await world.pc.report("game", "The Witcher 3")
    assert await saved(world, "front_kind, seq") == [("game", 1)]


@pytest.mark.parametrize("hours", [-5, 0, 5])
async def test_the_pcs_clock_is_off(world, hours):
    body = world.pc.body("game", "The Witcher 3")
    there = world.clock.now + timedelta(hours=hours)
    body["sent_at"], body["front"]["since"] = there.strftime(UTC), (there - timedelta(minutes=10)).strftime(UTC)
    await world.pc.http.post("/v1/state", json=body)
    assert await saved(world, "received_at, game_since") == [(world.clock.now, world.clock.now - timedelta(minutes=10))]


@pytest.mark.parametrize("ago,counted", [(timedelta(minutes=-5), timedelta()), (timedelta(days=400), timedelta(hours=24))])
async def test_a_time_that_cannot_be(conn, ago, counted):
    await watcher.save(conn, "pc", Report(uuid4(), 1, NOW, False, "game", "X", NOW - ago), NOW)
    cur = await conn.execute("SELECT game_since FROM watchers")
    assert (await cur.fetchone())["game_since"] == NOW - counted


async def test_names_of_anything_but_a_game_are_dropped(world, caplog):
    caplog.set_level("DEBUG")
    for kind in ("browser", "other", "blocked", "none"):
        body = world.pc.body(kind, "Private page")
        body["front"]["site"] = "mybank.example"
        body["playing"] = [{"site": "mybank.example", "in_front": True, "since": body["sent_at"]}]
        assert (await world.pc.http.post("/v1/state", json=body)).status_code == 200
        ((row),) = await saved(world, "*")
        assert kind in row and "Private" not in str(row) and "mybank" not in str(row)
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    assert not any("Private" in line or "mybank" in line for line in ours)


@pytest.mark.parametrize("front", [{"kind": "none"}, {"kind": "blocked", "since": None, "extra": 1}])
async def test_only_a_game_needs_a_time(world, front):
    await world.pc.report(front=front)
    assert await saved(world, "front_kind") == [(front["kind"],)]


@pytest.mark.parametrize("fields", [
    {"run_id": "x"}, {"seq": -1}, {"seq": None}, {"seq": "5"}, {"seq": True}, {"seq": 2**60}, {"sent_at": "yesterday"},
    {"sent_at": "2026-12-12T18:00:00"}, {"stopping": 1}, {"front": None}, {"front": "game"}, {"front": {"kind": "movie"}},
    {"front": {"kind": ["game"], "since": "2026-12-12T18:00:00Z"}}, {"front": {"kind": "game", "since": None}},
    {"front": {"kind": "game", "name": 5, "since": "2026-12-12T18:00:00Z"}},
    {"front": {"kind": "game", "name": "x" * 201, "since": "2026-12-12T18:00:00Z"}},
])
async def test_bad_reports(world, fields):
    assert (await world.pc.report(status=400, **fields))["error"]["code"] == "bad_field"
    assert await saved(world) == []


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


async def test_the_command_saves_what_it_says(conn, monkeypatch, capsys):
    """As `python -m assistant.watcher add blocked_words Payslip` runs it."""
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    monkeypatch.setattr(sys, "argv", ["watcher", "add", "blocked_words", "Payslip"])
    await conn.commit()
    await asyncio.to_thread(runpy.run_path, watcher.__file__, run_name="__main__")
    assert capsys.readouterr().out == "Added to blocked_words: payslip\n"
    assert (await watcher.lists(conn))["blocked_words"] == ["payslip"]


@pytest.mark.parametrize("name,entry", [
    ("blocked_sites", "mybank.com chase.com"), ("blocked_sites", "mybank.com,chase.com"), ("video_sites", "*"),
    ("video_sites", "https://youtube.com/watch"), ("blocked_sites", "a..com"), ("blocked_sites", "."), ("blocked_sites", "bank.1"),
    ("blocked_programs", "a.exe,b.exe"), ("blocked_programs", "a.exe b.exe"), ("ignored_programs", "*"),
    ("game_programs", ".exe"), ("game_programs", "a.exe/b.exe"), ("game_programs", "c:\\games\\a.exe"),
    ("blocked_words", "a\x1bb"), ("blocked_programs", "a\x00b.exe"),
])
async def test_an_entry_the_watcher_cannot_use_is_refused(conn, name, entry):
    assert (await watcher.run(conn, ["add", name, *entry.split(" ")])).startswith("Not added.")
    assert (await watcher.lists(conn))[name] == (["youtube.com"] if name == "video_sites" else [])


@pytest.mark.parametrize("name,entry", [
    ("blocked_sites", "mybank.com"), ("blocked_sites", "mybank"), ("blocked_sites", "m\u00fcnchen.de"),
    ("video_sites", "10.0.0.5"), ("blocked_programs", "signal"), ("game_programs", "game (2).exe"),
    ("game_programs", "tom's game.exe"), ("blocked_words", "two words, and more"), ("blocked_words", "*"),
])
async def test_an_entry_it_can_use_is_kept(conn, name, entry):
    assert await watcher.run(conn, ["add", name, *entry.split(" ")]) == f"Added to {name}: {entry}"
    assert entry in (await watcher.lists(conn))[name]


async def test_a_bad_entry_from_before_can_be_removed(conn):
    await conn.execute("INSERT INTO watcher_lists VALUES ('blocked_sites', 'mybank.com chase.com')")
    assert (await watcher.run(conn, ["remove", "blocked_sites", "mybank.com", "chase.com"])).startswith("Removed")
    assert (await watcher.lists(conn))["blocked_sites"] == []


@pytest.mark.parametrize("sent,kept", [
    ("The \x1b[31mWitcher\x07 3", "The [31mWitcher 3"), ("a\u202egnp.exe", "a gnp.exe"),
    ("\x00\x01\x9f", None), ("Pok\u00e9mon\u2122 \U0001f468\u200d\U0001f469", "Pok\u00e9mon\u2122 \U0001f468\u200d\U0001f469"),
])
def test_names_lose_what_cannot_be_seen(sent, kept):
    assert fields.typed(sent, "front.name") == kept
