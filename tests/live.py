"""The assistant as it runs, for tests of its calls: main.assemble's wiring, a real server on a real
port, a real Postgres, a clock the test moves, and fakes only for Asana and Telegram."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import httpx

from assistant import db, keys
from assistant.web import server
from tests.conftest import TEST_DB
from tests.test_integration import ENV, START, Clock, World
from tests.test_web import free_port, get_health


@asynccontextmanager
async def live_world(conn, monkeypatch, add_tasks, start=START, env=ENV, firebase=None):
    """A World whose calls can be made with `world.http["app"]` and so on. `add_tasks(asana)` fills
    the fake Asana before the first copy."""
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    w = World(pool, Clock(monkeypatch, start), {**env, **(firebase.env if firebase else {})})
    w.firebase = firebase
    await w.start()
    add_tasks(w.asana)
    await w.sync()
    w.port = free_port()
    w.parts.api.state.now = w.parts.service.messenger.now = lambda: w.clock.now
    serving = asyncio.create_task(server.serve(w.parts.api, "127.0.0.1", w.port))
    await get_health(w.port)
    w.http = {}
    async with pool.connection() as c:
        for part in keys.PARTS:
            w.http[part] = httpx.AsyncClient(base_url=f"http://127.0.0.1:{w.port}", timeout=20,
                                             headers={"Authorization": f"Bearer {await keys.new(c, part)}"})
    try:
        yield w
    finally:
        for client in w.http.values():
            await client.aclose()
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
        await w.stop()
        await pool.close()
