"""scripts/dev_server.py: what the app, watcher and plugin are tried against."""
import httpx
import pytest

from assistant import db, keys
from assistant.config import Config
from scripts import dev_server
from tests.conftest import TEST_DB
from tests.test_integration import ENV


async def test_a_completion_through_the_dev_server(conn):
    await conn.commit()
    pool = await db.open_pool(TEST_DB)
    dev = dev_server.Dev(Config.from_env(ENV), pool)
    async with pool.connection() as c:
        key = await keys.new(c, "plugin")
    try:
        async with dev.parts.app, httpx.AsyncClient(
                transport=httpx.ASGITransport(dev.parts.api), base_url="http://localhost",
                headers={"Authorization": f"Bearer {key}"}) as http:
            assert (await http.put("/_dev/asana", json={"tasks": [{"gid": "9", "name": "Vacuum (20)"}]})).status_code == 204
            assert (await http.put("/asana/tasks/9", json={"data": {"completed": True}})).status_code == 200
            assert (await http.get("/_dev")).json()["asana_writes"] == []
            await http.put("/_dev/clock", json={"advance_seconds": 31})
            assert (await http.get("/_dev")).json()["asana_writes"] == [["9", {"completed": True}]]
    finally:
        await dev.parts.asana.aclose()
        await pool.close()


async def test_it_refuses_a_real_database():
    for url in ("postgresql://assistant@db:5432/assistant", ""):
        with pytest.raises(SystemExit):
            await dev_server.run(url)
