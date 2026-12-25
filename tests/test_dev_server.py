"""scripts/dev_server.py: what the app, watcher and plugin are tried against."""
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant import db, keys
from assistant.config import Config
from scripts import dev_server
from tests.conftest import TEST_DB
from tests.test_integration import ENV


async def test_a_completion_and_a_nudge_through_the_dev_server(conn):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    dev = dev_server.Dev(Config.from_env(ENV), pool)
    now = datetime.now(ZoneInfo(ENV["TZ"]))
    dev.ahead = now.replace(hour=12) - now   # nothing is pushed in quiet hours
    async with pool.connection() as c:
        key, app_key = await keys.new(c, "plugin"), await keys.new(c, "app")
    try:
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(dev.parts.api), base_url="http://localhost",
                headers={"Authorization": f"Bearer {key}"}) as http:
            assert (await http.put("/_dev/asana", json={"tasks": [{"gid": "9", "name": "Vacuum (20)"}]})).status_code == 204
            assert (await http.put("/asana/tasks/9", json={"data": {"completed": True}})).status_code == 200
            assert (await http.get("/_dev")).json()["asana_writes"] == []
            await http.put("/_dev/clock", json={"advance_seconds": 31})
            assert (await http.get("/_dev")).json()["asana_writes"] == [["9", {"completed": True}]]
            assert (await http.put("/_dev/nudge", json={"text": "Move!"})).status_code == 204
            app = {"Authorization": f"Bearer {app_key}"}
            assert (await http.put("/v1/device", json={"push_token": "x"}, headers=app)).status_code == 204
            await http.put("/_dev/clock", json={"advance_seconds": 1})
            pushed = (await http.get("/_dev")).json()["pushes"]   # the day's reminders are among them
            asked = (await http.get("/v1/questions?status=open", headers=app)).json()["questions"]
            (nudge,) = [q for q in asked if q["kind"] == "nudge"]
            assert nudge["text"] == "Move!" and {"type": "question", "id": nudge["id"]} in pushed
            async with pool.connection() as c:
                await c.execute("DELETE FROM tasks")
            assert (await http.put("/_dev/nudge", json={})).status_code == 409
    finally:
        await dev.parts.asana.aclose()
        await pool.close()


async def test_it_refuses_a_real_database():
    for url in ("postgresql://assistant@db:5432/assistant", ""):
        with pytest.raises(SystemExit):
            await dev_server.run(url)
