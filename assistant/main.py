"""Entry point: Telegram polling plus the background loops, in one process."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from . import bot, db, scheduler
from .workflows import Engine
from .asana.client import AsanaClient
from .asana.sync import SyncMonitor, sync
from .config import Config
from .notify import Notifier, SendError

log = logging.getLogger(__name__)

SCHEDULER_SECONDS = 30
SYNC_SECONDS = 600


async def every(seconds: float, fn, name: str) -> None:
    while True:
        try:
            await fn()
        except Exception:
            log.exception("%s loop failed", name)
        await asyncio.sleep(seconds)


async def run() -> None:
    config = Config.from_env()
    pool = await db.open_pool(config.database_url)
    async with pool.connection() as conn:
        await db.migrate(conn)
    asana = AsanaClient(config.asana_pat, config.asana_workspace_gid, config.asana_project_gids)
    monitor = SyncMonitor()
    commands = bot.core_commands()
    app = bot.build_app(config.telegram_token, config.telegram_chat_id, commands, {
        "pool": pool, "tz": config.tz, "config": config,
    })
    notifier = Notifier(app.bot, config.telegram_chat_id)
    engine = Engine(notifier, config.tz, {"wash_minutes": config.wash_minutes, "dry_minutes": config.dry_minutes})
    handlers = {"timer": bot.timer_handler(notifier), **engine.handlers()}

    async def sync_once() -> str:
        now = datetime.now(timezone.utc)
        try:
            async with pool.connection() as conn:
                n = await sync(conn, asana, now)
        except Exception as e:  # report, don't crash the loop
            log.warning("Asana sync failed: %s", e)
            msg = monitor.failure(e)
            if msg:
                await _try_send(notifier, msg)
            return f"Asana sync failed: {e}"
        msg = monitor.success(now)
        if msg:
            await _try_send(notifier, msg)
        return f"Synced {n} tasks from Asana."

    async def scheduler_once() -> None:
        async with pool.connection() as conn:
            await scheduler.tick(conn, handlers, datetime.now(timezone.utc), config.tz)

    app.bot_data.update(sync_now=sync_once, monitor=monitor, notifier=notifier, workflows=engine)

    async with app:
        await app.start()
        await app.updater.start_polling(allowed_updates=["message", "callback_query"])
        log.info("started, time zone %s", config.tz.key)
        try:
            await asyncio.gather(
                every(SCHEDULER_SECONDS, scheduler_once, "scheduler"),
                every(SYNC_SECONDS, sync_once, "asana sync"),
            )
        finally:
            await app.updater.stop()
            await app.stop()
            await asana.aclose()
            await pool.close()


async def _try_send(notifier: Notifier, text: str) -> None:
    try:
        await notifier.send(text)
    except SendError as e:
        log.warning("couldn't send warning: %s", e)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs full request URLs, which include the Telegram bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(run())


if __name__ == "__main__":
    main()
