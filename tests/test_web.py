"""The web server: keys, limits and errors, over a real socket for the parts that need one."""
import asyncio
import socket
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import db, keys, main
from assistant.config import Config, ConfigError
from assistant.errors import ErrorReporter
from assistant.web import server
from tests.conftest import TEST_DB
from tests.fakes import FakeNotifier, FakePool
from tests.stubs import StubAsana, StubTelegram
from tests.test_integration import ENV


async def echo(request):
    return await server.read_json(request)


async def nothing(request):
    return None


async def refuse(request):
    raise server.ApiError(409, "too_late", "That was sent already.")


async def crash(request):
    raise RuntimeError("secret detail postgres://u:pw@h")


ROUTES = [server.route("POST", "/v1/echo", "app", echo), server.route("PUT", "/v1/nothing", "app", nothing),
          server.route("GET", "/v1/refuse", "app", refuse), server.route("GET", "/v1/crash/{id}", "app", crash)]


class Client:
    """Calls the server in-process. `key` is sent as a bearer key."""

    def __init__(self, conn):
        self.notifier = FakeNotifier()
        self.api = server.build_api(FakePool(conn), ErrorReporter(self.notifier), ROUTES)
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(self.api), base_url="http://127.0.0.1:8420")

    async def __call__(self, method, path, key=None, **kw):
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        return await self.http.request(method, path, headers={**headers, **kw.pop("headers", {})}, **kw)


@pytest.fixture
async def call(conn):
    client = Client(conn)
    yield client
    await client.http.aclose()


def error(response):
    body = response.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    return response.status_code, body["error"]["code"]


async def test_health_needs_no_key(call):
    r = await call("GET", "/v1/health")
    assert (r.status_code, r.json()) == (200, {"ok": True})


async def test_only_the_right_key_opens_a_call(conn, call):
    app_key, watcher_key = await keys.new(conn, "app"), await keys.new(conn, "watcher")
    r = await call("POST", "/v1/echo", app_key, json={"a": 1})
    assert (r.status_code, r.json()) == (200, {"a": 1})
    assert error(await call("POST", "/v1/echo", watcher_key, json={})) == (403, "wrong_part")
    for bad in (None, "", " ", "nope", app_key[:-1], app_key + "x", app_key.swapcase()):
        assert error(await call("POST", "/v1/echo", bad, json={})) == (401, "bad_key")
    for header in (app_key, f"Basic {app_key}", "Bearer"):
        assert error(await call("POST", "/v1/echo", headers={"Authorization": header}, json={})) == (401, "bad_key")
    # The scheme's case doesn't matter (RFC 9110).
    r = await call("POST", "/v1/echo", headers={"Authorization": f"bearer {app_key}"}, json={})
    assert r.status_code == 200


async def test_a_new_key_replaces_the_old_and_revoke_stops_it(conn, call):
    old = await keys.new(conn, "app")
    new = await keys.new(conn, "app")
    assert (await call("PUT", "/v1/nothing", old)).status_code == 401
    r = await call("PUT", "/v1/nothing", new)
    assert (r.status_code, r.content) == (204, b"")
    assert await keys.revoke(conn, "app") and not await keys.revoke(conn, "app")
    assert (await call("PUT", "/v1/nothing", new)).status_code == 401


async def test_the_key_itself_is_never_stored(conn):
    key = await keys.new(conn, "plugin")
    cur = await conn.execute("SELECT * FROM api_keys")
    (row,) = await cur.fetchall()
    assert key not in str(row) and key.encode() not in bytes(row["key_hash"])


@pytest.mark.parametrize("body", [b"", b"{", b"[1]", b'"text"', b"null", b'{"a": NaN}', b'{"a": -Infinity}', b"\xff\xfe", b"[" * 100_000])
async def test_a_body_that_is_not_an_object_is_refused(conn, call, body):
    key = await keys.new(conn, "app")
    assert error(await call("POST", "/v1/echo", key, content=body)) == (400, "bad_field")


async def test_the_size_limit_counts_what_arrives(conn, call):
    key = await keys.new(conn, "app")
    padding = server.MAX_BODY - len(b'{"a":""}')
    exact, over = (b'{"a":"' + b"x" * n + b'"}' for n in (padding, padding + 1))
    assert (await call("POST", "/v1/echo", key, content=exact)).status_code == 200
    assert error(await call("POST", "/v1/echo", key, content=over)) == (413, "too_large")

    async def in_pieces():   # no Content-Length at all
        for _ in range(5):
            yield b"x" * (server.MAX_BODY // 4)
    assert error(await call("POST", "/v1/echo", key, content=in_pieces())) == (413, "too_large")


async def test_errors_have_one_shape(conn, call):
    key = await keys.new(conn, "app")
    assert error(await call("GET", "/v1/refuse", key)) == (409, "too_late")
    assert error(await call("GET", "/v1/nope", key)) == (404, "not_found")
    assert error(await call("DELETE", "/v1/health")) == (405, "wrong_method")
    assert error(await call("GET", "/v1/health/")) == (404, "not_found")   # no redirects


@pytest.mark.parametrize("host,allowed", [
    ("127.0.0.1", True), ("127.0.0.1:8420", True), ("LOCALHOST:1", True), ("my-pc.example.ts.net", True),
    ("evil.example", False), ("evil.example:8420", False), ("127.0.0.1.evil.example", False), ("", False),
    ("127.0.0.1@evil.example", False), ("localhost:8420:8420", False), (":8420", False), ("other.ts.net", False),
])
async def test_only_our_own_names_are_answered(conn, host, allowed):
    """DNS rebinding: a website points its own domain at 127.0.0.1, so the browser calls it same-origin."""
    api = server.build_api(FakePool(conn), None, hosts=("my-pc.example.ts.net",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api), base_url="http://localhost") as http:
        r = await http.get("/v1/health", headers={"Host": host})
        assert r.status_code == 200 if allowed else error(r) == (403, "bad_host")


async def test_websites_are_refused_even_with_the_key(conn, call):
    key = await keys.new(conn, "app")
    for origin in ("https://evil.example", "http://127.0.0.1:8420", "null", "", "https://localhost",
                   "app://obsidian.md.evil.example"):
        r = await call("PUT", "/v1/nothing", key, headers={"Origin": origin})
        assert error(r) == (403, "bad_origin")
        # The browser's preflight gets no permission either.
        r = await call("OPTIONS", "/v1/nothing", headers={"Origin": origin, "Access-Control-Request-Method": "PUT"})
        assert r.status_code == 403 and not any(h.startswith("access-control") for h in r.headers)
    for origin in server.APP_ORIGINS:
        assert (await call("PUT", "/v1/nothing", key, headers={"Origin": origin})).status_code == 204


async def test_guessing_keys_slows_down_the_guesser_not_you(conn, call):
    key = await keys.new(conn, "app")
    codes = [(await call("PUT", "/v1/nothing", f"guess{i}")).status_code for i in range(25)]
    assert codes[:20] == [401] * 20 and set(codes[21:]) == {429}
    r = await call("PUT", "/v1/nothing", "guess")
    assert error(r) == (429, "slow_down") and r.headers["retry-after"] == "60"
    assert (await call("PUT", "/v1/nothing", key)).status_code == 204


def test_the_limiter_refills_and_keeps_programs_apart():
    now = [0.0]
    limiter = server.Limiter(60, clock=lambda: now[0])
    assert [limiter.allow("app") for _ in range(61)] == [True] * 60 + [False]
    assert limiter.allow("watcher")
    now[0] = 1.0   # one a second comes back
    assert [limiter.allow("app") for _ in range(2)] == [True, False]
    now[0] = 10_000.0   # but never more than a minute's worth
    assert sum(limiter.allow("app") for _ in range(100)) == 60


async def test_a_runaway_program_is_stopped(conn, call, monkeypatch):
    app, watcher = await keys.new(conn, "app"), await keys.new(conn, "watcher")
    call.api.state.calls = server.Limiter(3)
    codes = [(await call("PUT", "/v1/nothing", app)).status_code for _ in range(4)]
    assert codes == [204, 204, 204, 429]
    assert (await call("PUT", "/v1/nothing", watcher)).status_code == 403   # its own count, its own answer


async def test_a_body_that_trickles_in_is_given_up_on(conn, call, monkeypatch):
    monkeypatch.setattr(server, "BODY_SECONDS", 0.05)
    key = await keys.new(conn, "app")

    async def forever():
        while True:
            yield b" "
            await asyncio.sleep(0.02)
    assert error(await call("POST", "/v1/echo", key, content=forever())) == (408, "too_slow")


async def test_nothing_private_reaches_the_log(conn, call, caplog):
    caplog.set_level("DEBUG")
    key = await keys.new(conn, "app")
    await call("POST", "/v1/echo", key, json={"text": "Private chore"})
    await call("POST", "/v1/echo", "wrong-key", json={"text": "Private chore"})
    await call("GET", "/v1/crash/private-id", key)
    ours = [r.getMessage() for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]   # the test's client
    assert ours and not any(x in line for line in ours for x in (key, "wrong-key", "Private chore", "private-id"))


async def test_a_crash_is_reported_without_its_details(conn, call):
    key = await keys.new(conn, "app")
    r = await call("GET", "/v1/crash/private-id", key)
    assert error(r) == (500, "internal") and "pw@h" not in r.text
    ((text, _),) = call.notifier.sent
    assert text.startswith("Unexpected error in the web call GET /v1/crash/{id}: RuntimeError")


async def test_no_database_is_a_500_so_clients_retry():
    class Down:
        def connection(self):
            raise OSError("no database")

    api = server.build_api(Down(), ErrorReporter(FakeNotifier()), ROUTES)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api), base_url="http://localhost") as http:
        r = await http.post("/v1/echo", headers={"Authorization": "Bearer x"}, json={})
        assert error(r) == (500, "internal")


async def test_a_client_that_hangs_up_is_not_an_error(conn, call):
    key = await keys.new(conn, "app")
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await call.api({"type": "http", "method": "POST", "path": "/v1/echo", "query_string": b"",
                    "headers": [(b"host", b"localhost"), (b"authorization", f"Bearer {key}".encode())]}, receive, send)
    assert sent[0]["status"] == 400 and call.notifier.sent == []


async def test_the_key_command(conn):
    text = await keys.run(conn, ["new", "watcher"])
    assert await keys.owner(conn, text.splitlines()[-1]) == "watcher"
    assert (await keys.run(conn, ["list"])).startswith("watcher: made 20")
    assert await keys.run(conn, ["revoke", "watcher"]) == "The watcher's key is cancelled."
    assert await keys.run(conn, ["revoke", "watcher"]) == "The watcher has no key."
    assert await keys.run(conn, ["list"]) == "No keys."
    for wrong in ([], ["new"], ["new", "toaster"], ["new", "app", "x"]):
        assert "python -m assistant.keys new app" in await keys.run(conn, wrong)
    with pytest.raises(ValueError):
        await keys.new(conn, "toaster")


async def test_the_key_command_saves_what_it_prints(conn, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", TEST_DB)
    await keys.main(["new", "app"])
    assert await keys.owner(conn, capsys.readouterr().out.split()[-1]) == "app"


def test_port_and_host_settings():
    assert (Config.from_env(ENV).api_host, Config.from_env(ENV).api_port) == ("127.0.0.1", 8420)
    assert Config.from_env({**ENV, "API_PORT": " 9000 "}).api_port == 9000
    for bad in ("0", "65536", "-1", "http", "84.20", "²", "9" * 5000):
        with pytest.raises(ConfigError, match="API_PORT"):
            Config.from_env({**ENV, "API_PORT": bad})


def test_extra_hosts_setting():
    assert Config.from_env(ENV).api_hosts == ()
    assert Config.from_env({**ENV, "API_HOSTS": " My-PC.example.ts.net, ,b "}).api_hosts == ("my-pc.example.ts.net", "b")
    for bad in ("https://my-pc.example.ts.net", "my-pc:8420", "*", "a b", "-x"):
        with pytest.raises(ConfigError, match="API_HOSTS"):
            Config.from_env({**ENV, "API_HOSTS": bad})


def test_docker_opens_the_port_on_this_pc_only():
    """The one line that keeps your network out."""
    lines = [line.strip() for line in Path("docker-compose.yml").read_text().splitlines()]
    published = [lines[i + 2] for i, line in enumerate(lines) if line == "ports:"]
    assert published == ['- "127.0.0.1:${API_PORT:-8420}:${API_PORT:-8420}"']
    assert {"read_only: true", "- no-new-privileges:true", "cap_drop: [ALL]"} <= set(lines)
    assert "privileged: true" not in lines


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]


async def get_health(port: int, attempts: int = 100) -> httpx.Response:
    async with httpx.AsyncClient() as http:
        for _ in range(attempts):
            try:
                return await http.get(f"http://127.0.0.1:{port}/v1/health")
            except httpx.TransportError:
                await asyncio.sleep(0.02)
    raise AssertionError("the server never answered")


async def test_run_starts_everything_and_stops_cleanly(conn, monkeypatch):
    """main.run() itself, with only Telegram's and Asana's HTTP replaced."""
    await conn.commit()
    port = free_port()
    telegram, assemble = StubTelegram(), main.assemble
    monkeypatch.setattr(main.Config, "from_env", lambda: Config(
        telegram_token=ENV["TELEGRAM_TOKEN"], telegram_chat_id=42, asana_pat="pat", asana_workspace_gid="1",
        database_url=TEST_DB, tz=ZoneInfo("America/Chicago"), api_port=port))
    monkeypatch.setattr(main, "assemble", lambda config, pool: assemble(
        config, pool, telegram.request(), StubAsana().transport()))
    running = asyncio.create_task(main.run())
    try:
        assert (await get_health(port)).json() == {"ok": True}
        assert any(method == "setMyCommands" for method, _ in telegram.calls)
    finally:
        running.cancel()
        assert isinstance((await asyncio.gather(running, return_exceptions=True))[0], asyncio.CancelledError)
    with socket.create_server(("127.0.0.1", port)):
        pass   # the port was let go


async def test_the_assembled_app_answers_on_its_port(conn, monkeypatch):
    """Wired as in production: a taken port is reported, and it starts once the port is free."""
    await conn.commit()
    monkeypatch.setattr(main, "API_RETRY_SECONDS", 0.05)
    pool = await db.open_pool(TEST_DB)
    port = free_port()
    config = Config.from_env({**ENV, "API_PORT": str(port)})
    parts = main.assemble(config, pool, StubTelegram().request(), StubAsana().transport())
    parts.reporter.notifier = FakeNotifier()
    taken = socket.create_server(("127.0.0.1", port))
    loop = asyncio.create_task(main.web_loop(config, parts.api, parts.reporter))
    try:
        await asyncio.sleep(0.2)
        assert [t for t, _ in parts.reporter.notifier.sent] == [
            "Unexpected error in the web server loop: OSError. Details are in docker compose logs."]
        taken.close()
        r = await get_health(port)
        assert r.json() == {"ok": True} and "server" not in r.headers
    finally:
        taken.close()
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await parts.asana.aclose()
        await pool.close()
