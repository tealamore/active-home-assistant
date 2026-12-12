"""Entry point: load config, migrate the database, run the service loops."""
from __future__ import annotations

import asyncio
import logging

from . import db
from .config import Config


async def run() -> None:
    config = Config.from_env()
    pool = await db.open_pool(config.database_url)
    async with pool.connection() as conn:
        await db.migrate(conn)
    logging.getLogger(__name__).info("started, time zone %s", config.tz.key)
    try:
        await asyncio.Event().wait()  # service loops are added in later changes
    finally:
        await pool.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs, which include the Telegram bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())


if __name__ == "__main__":
    main()
