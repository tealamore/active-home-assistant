"""Handing out new versions, over real HTTP, from a folder like the updater's."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from assistant import keys, scheduler, settings, updates
from assistant.web import server
from tests.live import live_world
from tests.test_integration import ENV
from tests.test_web import free_port, get_health

APK = os.urandom(300_000)


def put(folder: Path, part: str, version: int, content: bytes = b"build", name: str | None = None, **about):
    """Add a build the way the updater does: under another name, then renamed."""
    draft = folder / part / f"{version}.new"
    draft.mkdir(parents=True)
    (draft / updates.FILES[part]).write_bytes(content)
    (draft / "build.json").write_text(json.dumps({"version": version, "commit": "abc", "needs_contract": 1, "size": len(content),
                                                  "sha256": hashlib.sha256(content).hexdigest(), **about}))
    draft.rename(folder / part / (name or str(version)))


@pytest.fixture
async def world(conn, monkeypatch, tmp_path):
    env = {**ENV, "UPDATES_DIR": str(tmp_path / "updates"), "API_HOSTS": "home.example.ts.net"}
    async with live_world(conn, monkeypatch, lambda asana: None, env=env) as w:
        w.folder = tmp_path / "updates"
        yield w


async def get(world, part, path, status=200, **kw) -> httpx.Response:
    r = await world.http[part].get(path, **kw)
    assert r.status_code == status, r.text
    return r


async def offer(world, part, have=None) -> dict:
    return (await get(world, part, f"/v1/updates/{part}" + (f"?have={have}" if have is not None else ""))).json()


async def rows(world, sql) -> list[tuple]:
    async with world.pool.connection() as c:
        cur = await c.execute(sql)
        return [tuple(r.values()) for r in await cur.fetchall()]


# ---------- the app and the watcher ----------

@pytest.mark.parametrize("part", ["app", "watcher"])
async def test_a_new_version(world, part):
    assert await offer(world, part) == {"version": None}   # no folder at all yet
    put(world.folder, part, 41)
    put(world.folder, part, 42, APK)
    put(world.folder, part, 9)
    found = await offer(world, part, 41)
    assert found == {"version": 42, "sha256": hashlib.sha256(APK).hexdigest(), "size": len(APK)}
    r = await get(world, part, f"/v1/updates/{part}/42/file")
    assert r.content == APK and r.headers["content-length"] == str(len(APK))
    for have in (42, 43):
        assert await offer(world, part, have) == {"version": None}
    assert (await offer(world, part, 1))["version"] == 42


async def test_only_its_own_key(world):
    put(world.folder, "app", 42)
    put(world.folder, "watcher", 42)
    for part, others in (("app", ("watcher", "plugin", "updater")), ("watcher", ("app", "plugin", "updater"))):
        for other in others:
            for path in (f"/v1/updates/{part}", f"/v1/updates/{part}/42/file"):
                await get(world, other, path, 403)
    for part in ("app", "watcher", "plugin"):
        await get(world, part, "/v1/restart-ok", 403)
        assert (await world.http[part].post("/v1/updates/result", json={})).status_code == 403


async def test_it_remembers_what_each_computer_has(world):
    async with world.pool.connection() as c:
        laptop = await keys.new(c, "watcher", "laptop")
    await offer(world, "watcher", 41)
    await offer(world, "watcher", 42)
    await get(world, "watcher", "/v1/updates/watcher?have=40", headers={"Authorization": f"Bearer {laptop}"})
    await offer(world, "watcher")   # doesn't say
    assert await rows(world, "SELECT part, device, version FROM versions ORDER BY device") == [
        ("watcher", "laptop", 40), ("watcher", "main", 42)]


async def test_a_watcher_installed_by_hand_gets_its_first_update(world):
    put(world.folder, "watcher", 1)
    assert (await offer(world, "watcher", 0))["version"] == 1
    assert await rows(world, "SELECT part, version FROM versions") == [("watcher", 0)]


async def test_a_file_damaged_after_it_was_offered(world):
    """Same size and same time, so only reading it again shows it."""
    put(world.folder, "app", 41)
    put(world.folder, "app", 42)
    assert (await offer(world, "app"))["version"] == 42
    file = world.folder / "app" / "42" / "app.apk"
    before = file.stat()
    file.write_bytes(b"BUILD")
    os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
    await get(world, "app", "/v1/updates/app/42/file", 404)
    assert (await offer(world, "app"))["version"] == 41


@pytest.mark.parametrize("have", ["", "x", "-1", "00", "1.5", "²", "99999999999", "2147483648", "1&have=x"])
async def test_a_version_that_is_not_one(world, have):
    r = await get(world, "app", f"/v1/updates/app?have={have}", 400)
    assert r.json()["error"]["code"] == "bad_field"
    assert await rows(world, "SELECT * FROM versions") == []


@pytest.mark.parametrize("version", ["43", "0", "-1", "x", "42.new", "..", "%2e%2e", "..%2f..%2fapp%2f42", "99999999999", "٤٢"])
async def test_a_file_that_is_not_there(world, version):
    put(world.folder, "app", 42)
    put(world.folder, "watcher", 43)
    await get(world, "app", f"/v1/updates/app/{version}/file", 404)
    await get(world, "app", f"/updates/addon/{version}.xpi", 404)


async def test_a_build_that_needs_a_newer_assistant_waits(world):
    put(world.folder, "app", 41)
    put(world.folder, "app", 42, needs_contract=updates.CONTRACT + 1)
    assert (await offer(world, "app"))["version"] == 41
    await get(world, "app", "/v1/updates/app/42/file", 404)


@pytest.mark.parametrize("spoil", [
    lambda f: (f / "build.json").unlink(), lambda f: (f / "build.json").write_text("{"), lambda f: (f / "build.json").write_text("[]"),
    lambda f: (f / "build.json").write_bytes(b"\xff\xfe"), lambda f: (f / "build.json").write_text('{"version": 42}'),
    lambda f: (f / "build.json").write_text('{"version": 41, "needs_contract": 1}'),   # another one's
    lambda f: (f / "build.json").write_text('{"version": 42, "needs_contract": true}'),
    lambda f: (f / "build.json").write_text('{"version": 42, "needs_contract": 1}'),   # nothing to check the file by
    lambda f: (f / "build.json").write_text("[" * 100_000),
    lambda f: (f / "app.apk").write_bytes(b""), lambda f: (f / "app.apk").write_bytes(b"bui"),   # half-written
    lambda f: (f / "app.apk").write_bytes(b"BUILD"),   # the right size
    lambda f: (f / "app.apk").unlink(), lambda f: f.rename(f.with_name("42.new"))])
async def test_a_broken_build_is_passed_over(world, spoil):
    put(world.folder, "app", 41)
    put(world.folder, "app", 42)
    spoil(world.folder / "app" / "42")
    assert (await offer(world, "app"))["version"] == 41


async def test_a_file_that_was_replaced_gets_a_new_hash(world):
    put(world.folder, "app", 42)
    before = await offer(world, "app")
    (world.folder / "app" / "42").rename(world.folder / "app" / "old")
    put(world.folder, "app", 42, b"other build")
    after = await offer(world, "app")
    assert before["sha256"] != after["sha256"] == hashlib.sha256(b"other build").hexdigest()


async def test_paused(world):
    put(world.folder, "app", 42)
    put(world.folder, "addon", 42)
    async with world.pool.connection() as c:
        await settings.put(c, "updates", "paused")
    assert await offer(world, "app", 41) == {"version": None}
    assert (await get(world, "app", "/updates/addon.json")).json()["addons"]["pc-watcher-tabs@tealamore"] == {"updates": []}
    assert (await get(world, "updater", "/v1/restart-ok")).json() == {"ok": False, "after": None}


# ---------- slow downloads ----------

async def test_a_slow_download_gets_through_but_a_stuck_one_is_cut_off(world, monkeypatch):
    """It may take longer than any other call, as long as something still arrives."""
    monkeypatch.setattr(server, "QUIET_SECONDS", 0.2)
    monkeypatch.setattr(server, "CALL_SECONDS", 0.8)
    size = 60_000_000   # more than the sockets hold by themselves
    put(world.folder, "app", 42, bytes(size))
    call = (f"GET /v1/updates/app/42/file HTTP/1.1\r\nHost: localhost\r\n"
            f"Authorization: {world.http['app'].headers['authorization']}\r\nConnection: close\r\n\r\n").encode()

    async def download(pause: float, stop_at: int | None = None) -> int:
        reader, writer = await asyncio.open_connection("127.0.0.1", world.port, limit=2**16)
        writer.write(call)
        got = 0
        try:
            while piece := await reader.read(2_000_000):
                got += len(piece)
                if stop_at is not None and got >= stop_at:
                    await asyncio.sleep(2)
                    stop_at = None
                await asyncio.sleep(pause)
        except ConnectionError:
            pass
        writer.close()
        return got

    started = asyncio.get_running_loop().time()
    assert await download(0.05) > size
    assert asyncio.get_running_loop().time() - started > 0.8
    assert await download(0, stop_at=1) < size


# ---------- the Firefox add-on ----------

async def test_firefox_finds_the_add_on(world):
    put(world.folder, "addon", 41)
    put(world.folder, "addon", 42, b"signed add-on")
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{world.port}") as firefox:   # no key
        r = await firefox.get("/updates/addon.json", headers={"Host": "home.example.ts.net"})
        (update,) = r.json()["addons"]["pc-watcher-tabs@tealamore"]["updates"]
        assert update == {"version": "1.0.42", "update_link": "https://home.example.ts.net/updates/addon/42.xpi",
                          "update_hash": "sha256:" + hashlib.sha256(b"signed add-on").hexdigest()}
        r = await firefox.get("/updates/addon/42.xpi")
        assert r.content == b"signed add-on" and r.headers["content-type"] == "application/x-xpinstall"
        r = await firefox.get("/updates/addon.json")
        assert r.json()["addons"]["pc-watcher-tabs@tealamore"]["updates"][0]["update_link"] == (
            f"http://127.0.0.1:{world.port}/updates/addon/42.xpi")
        # Its address can't be made to point anywhere else, and the other builds do need a key.
        assert (await firefox.get("/updates/addon.json", headers={"Host": "evil.example"})).status_code == 403
        assert (await firefox.get("/v1/updates/app")).status_code == 401


# ---------- the updater ----------

@pytest.mark.parametrize("kind,minutes,blocks", [
    ("timer", 14, True), ("timer", 16, False), ("timer", -1, True), ("wf_step", 5, True), ("completion", 0.5, True),
    ("asana_complete", 5, False), ("bandit_reward", 5, False)])
async def test_when_a_restart_is_all_right(world, kind, minutes, blocks):
    due = world.clock.now + timedelta(minutes=minutes)
    async with world.pool.connection() as c:
        await scheduler.schedule(c, kind, due, {})
    reply = (await get(world, "updater", "/v1/restart-ok")).json()
    after = max(due, world.clock.now) + timedelta(minutes=1)
    assert reply == ({"ok": False, "after": after.strftime("%Y-%m-%dT%H:%M:%SZ")} if blocks else {"ok": True})


async def test_how_it_went(world):
    async def say(part, version, status, **more):
        r = await world.http["updater"].post("/v1/updates/result", json={"part": part, "version": version, "status": status, **more})
        assert r.status_code == 204
    await say("assistant", 41, "updated")
    assert world.replies() == []
    for _ in range(3):   # it didn't hear the reply
        await say("assistant", 42, "rolled_back")
    await say("app", 7, "failed")
    await say("assistant", 43, "updated", late=True)
    assert world.replies() == ["The assistant's update to version 42 didn't work, so the version before it is back.",
                               "The app's update to version 7 couldn't be installed. Nothing changed.",
                               "The assistant's update to version 43 was cut off, so it may have been off for a while. It's in now."]
    assert len(await rows(world, "SELECT * FROM update_results")) == 4


@pytest.mark.parametrize("body", [{}, {"part": "plugin", "version": 1, "status": "failed"}, {"part": ["app"], "version": 1, "status": "failed"},
                                  {"part": "app", "version": True, "status": "failed"}, {"part": "app", "version": "1", "status": "failed"},
                                  {"part": "app", "version": 2**31, "status": "failed"}, {"part": "app", "version": 1, "status": "great"},
                                  {"part": "app", "version": 1, "status": ["failed"]}])
async def test_a_result_that_makes_no_sense(world, body):
    r = await world.http["updater"].post("/v1/updates/result", json=body)
    assert (r.status_code, r.json()["error"]["code"]) == (400, "bad_field") and world.replies() == []


# ---------- its own version ----------

def test_the_assistants_own_version(tmp_path):
    assert updates.own_version() == updates.own_version(tmp_path) == 0   # built by hand
    (tmp_path / "build.json").write_text('{"version": 42, "commit": "abc", "needs_contract": 1}')
    assert updates.own_version(tmp_path) == 42


async def test_health_says_which_version_answers(conn):
    api = server.build_api(None, None, version=42)
    port = free_port()
    serving = asyncio.create_task(server.serve(api, "127.0.0.1", port))
    assert (await get_health(port)).json() == {"ok": True, "version": 42}
    serving.cancel()
    await asyncio.gather(serving, return_exceptions=True)


def test_docker_keeps_its_name_and_only_reads_the_updates():
    lines = [line.strip() for line in Path("docker-compose.yml").read_text().splitlines()]
    assert "name: active-home-assistant" in lines and "- ${UPDATES_DIR:-./updates}:/updates:ro" in lines
    assert "updates" in Path(".dockerignore").read_text().split()
