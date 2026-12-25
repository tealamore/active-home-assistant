"""Entry point: Telegram polling plus the background loops, in one process."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import bot, commands, completion, db, push, rules, scheduler, updates, weather
from .commands import timer
from .errors import ErrorReporter
from .workflows import Engine
from .bandit import shadow
from .bandit.shadow import Bandit
from .asana.client import AsanaClient, AsanaError
from .asana.sync import SyncMonitor, sync
from .config import Config
from .messages import Messenger
from .morning import Morning
from .new_day import NewDay
from .notify import Notifier, SendError
from .nudge import Nudger
from .questions import Asker, Questions
from .web import app as web_app, controls, plugin, server, updates as web_updates, watch

log = logging.getLogger(__name__)

SCHEDULER_SECONDS = 30
SYNC_SECONDS = 600
RULES_SECONDS = 300
WEATHER_SECONDS = 3600
API_RETRY_SECONDS = 60   # how soon to try again if the web server can't start
ASANA_OFF = "Asana is turned off (ASANA_ENABLED=false), so there's nothing to sync."


async def every(seconds: float, fn, name: str, reporter=None) -> None:
    """Run fn forever. A crash is reported straight away (see errors.py) and the loop carries on."""
    while True:
        try:
            await fn()
        except Exception as e:
            if reporter is None:
                log.exception("%s loop failed", name)
            else:
                await reporter.report(f"the {name} loop", e)
        await asyncio.sleep(seconds)


class AsanaCopy:
    """Keeps our copy of your Asana tasks up to date. `asana` is None when it's turned off."""

    def __init__(self, pool, asana: AsanaClient | None, messenger, reporter):
        self.pool, self.asana, self.messenger, self.reporter = pool, asana, messenger, reporter
        self.monitor = SyncMonitor()
        self.lock = asyncio.Lock()   # held while Asana is read and copied; see also web/plugin.py

    async def sync_once(self, now: datetime | None = None) -> str:
        if self.asana is None:
            return ASANA_OFF
        async with self.lock:
            return await self._sync(now or datetime.now(timezone.utc))

    async def refresh(self, now: datetime | None = None) -> bool:
        """Sync before showing tasks, so Asana stays the source of truth. False if it failed."""
        await self.sync_once(now)
        return self.asana is not None and self.monitor.failures == 0

    async def _sync(self, now: datetime) -> str:
        try:
            async with self.pool.connection() as conn:
                n = await sync(conn, self.asana, now)
        except Exception as e:  # report, don't crash the loop
            if not isinstance(e, AsanaError):
                await self.reporter.report("the Asana sync", e)  # not an Asana outage: a bug
            reason = str(e) if isinstance(e, AsanaError) else type(e).__name__
            log.warning("Asana sync failed: %s", reason)
            msg = self.monitor.failure(reason)
            if msg:
                await _try_send(self.messenger, msg)
            return f"Asana sync failed: {reason}"
        msg = self.monitor.success(now)
        if msg:
            await _try_send(self.messenger, msg)
        return f"Synced {n} tasks from Asana."


@dataclass
class Service:
    """The background work, with all the parts it needs. `assemble` makes them."""
    pool: object
    tz: ZoneInfo
    copy: AsanaCopy
    notifier: Notifier      # Telegram, for messages with buttons
    messenger: Messenger    # plain messages: to the app, if it can show them
    reporter: ErrorReporter
    handlers: dict          # what to do when a scheduled event is due
    on_failed: Callable     # and when it keeps failing
    workflows: Engine
    bandit: Bandit          # the learned nudges
    questions: Questions    # what the app asks
    pusher: push.Pusher     # wakes the phone for them
    new_day: NewDay         # finishes and moves tasks at 12:01 AM, once it's turned on
    morning: Morning        # adds up the day at 11 AM
    nudger: Nudger          # decides when nothing's getting crossed off
    weather: weather.WeatherClient | None   # None without LATITUDE and LONGITUDE

    async def rules_once(self, now: datetime | None = None):
        """One pass of the nudge rules (R1 to R5), run every RULES_SECONDS. Open workflows
        such as laundry are passed in so the morning brief can mention them."""
        now = now or datetime.now(timezone.utc)
        await self._start_day(now)
        async with self.pool.connection() as conn:
            lines = [self.workflows.describe(w) for w in await self.workflows.open_all(conn)]
            # Once your phone is connected, the app suggests tasks instead (nudge.py).
            suggest = not await self.questions.shown_by_app(conn, "nudge")
            return await rules.run_once(conn, self.notifier, now, self.tz, lines, bandit=self.bandit, suggest=suggest,
                                        app=self.questions)

    async def _start_day(self, now: datetime) -> None:
        """Before anything is sent, so that no list or nudge shows yesterday's tasks. A bug in it is
        reported and must not hold up your timers."""
        try:
            await self.new_day.run(now)
        except Exception as e:
            await self.reporter.report("the start of the day", e)

    async def weather_once(self, now: datetime | None = None) -> bool:
        """Fetch and store the forecast. An outage is only logged: the forecast goes stale and
        suggestions treat the weather as unknown. Anything else is a bug and reaches the reporter."""
        if self.weather is None:
            return False
        try:
            rows = await self.weather.fetch()
        except weather.WeatherError as e:
            log.warning("weather fetch failed: %s", e)
            return False
        async with self.pool.connection() as conn:
            await weather.store(conn, rows, now or datetime.now(timezone.utc))
        return True

    async def tell(self, text: str) -> None:
        """A plain message for you."""
        await _try_send(self.messenger, text)

    async def scheduler_once(self, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        await self._start_day(now)
        async with self.pool.connection() as conn:
            fired = await scheduler.tick(conn, self.handlers, now, self.tz, self.on_failed, self.reporter)
        async with self.pool.connection() as conn:   # its own, so a failure here can't undo what just fired
            await self.questions.settle(conn, now)
        await self.morning.run(now)
        await self.nudger.run(now)
        await self.pusher.run(now)
        return fired


def make_asana(config: Config, transport=None) -> AsanaClient | None:
    """The Asana feature flag: when it's off there is no client, so nothing can call Asana."""
    if not config.asana_enabled:
        return None
    return AsanaClient(config.asana_pat, config.asana_workspace_gid, config.asana_project_gids, transport=transport)


def background_loops(service: Service, reporter) -> list:
    loops = [every(SCHEDULER_SECONDS, service.scheduler_once, "scheduler", reporter),
             every(RULES_SECONDS, service.rules_once, "rules", reporter)]
    if service.copy.asana is not None:
        loops.append(every(SYNC_SECONDS, service.copy.sync_once, "asana sync", reporter))
    if service.weather is not None:
        loops.append(every(WEATHER_SECONDS, service.weather_once, "weather", reporter))
    return loops


@dataclass
class Assembly:
    app: object
    service: Service
    engine: Engine
    asana: AsanaClient | None
    reporter: ErrorReporter
    notifier: Notifier
    api: object   # the web server's Starlette app


EMPTY = """
The database is empty, so I stopped before starting over without your data.

- If you've used the assistant before, your data is still there, under another Docker project name.
  1. docker compose down
  2. docker compose ls --all   (shows the other name)
  3. Add COMPOSE_PROJECT_NAME=that-name to .env
  4. docker compose up -d --build
- If this is a new install, add NEW_DATABASE=true to .env, and run `docker compose up -d`.
"""


def make_weather(config: Config, transport=None) -> weather.WeatherClient | None:
    """Weather is off unless a location is configured."""
    if not config.has_location:
        return None
    return weather.WeatherClient(config.latitude, config.longitude, transport=transport)


def make_firebase(config: Config, transport=None) -> push.Firebase | None:
    """Without its settings, nothing is pushed."""
    if config.firebase_key is None:
        return None
    return push.Firebase(config.firebase_project, config.firebase_email, config.firebase_key, transport)


def assemble(config: Config, pool, telegram_request=None, asana_transport=None,
             weather_transport=None, firebase_transport=None) -> Assembly:
    """Wire everything together. run() uses it as is; the integration tests swap only the HTTP
    layers of the services it calls, so they exercise exactly this wiring."""
    asana = make_asana(config, asana_transport)
    app = bot.build_app(config.telegram_token, config.telegram_chat_id, commands.all_commands(), {
        "pool": pool, "tz": config.tz, "config": config,
    }, telegram_request)

    # What the rest uses to reach you
    notifier = Notifier(app.bot, config.telegram_chat_id)
    phone = push.Phone(make_firebase(config, firebase_transport))
    asker = Asker(phone)
    messenger = Messenger(notifier, pool, asker)
    reporter = ErrorReporter(messenger)
    app.add_error_handler(bot.error_handler(reporter))

    copy = AsanaCopy(pool, asana, messenger, reporter)
    engine = Engine(notifier, config.tz, {"wash_minutes": config.wash_minutes, "dry_minutes": config.dry_minutes}, asker)
    bandit = Bandit(config.tz, (config.latitude, config.longitude) if config.has_location else None, reporter)
    new_day = NewDay(pool, asana, config.tz, copy.refresh, copy.lock)
    morning = Morning(pool, config.tz, asker, new_day, asana, copy.sync_once, copy.lock)
    questions = Questions(config.tz, phone, engine, bandit, morning)
    service = Service(
        pool, config.tz, copy, notifier, messenger, reporter,
        handlers={
            "timer": timer.timer_handler(notifier, asker),
            completion.KIND: completion.handler(asana, messenger),
            completion.SEND: completion.send_handler(asana),
            completion.MESSAGE: completion.message_handler(messenger),
            "nudge_again": rules.nudge_again_handler(notifier, asker),
            shadow.EVENT: bandit.reward_handler(),
            **engine.handlers(),
        },
        on_failed=completion.failed_hook(messenger),
        workflows=engine, bandit=bandit, questions=questions,
        pusher=push.Pusher(phone, pool, questions, messenger),
        new_day=new_day, morning=morning,
        nudger=Nudger(pool, config.tz, questions, bandit, copy.sync_once),
        weather=make_weather(config, weather_transport))
    app.bot_data.update(sync_now=copy.sync_once, refresh=copy.refresh, service=service, notifier=notifier,
                        workflows=engine, asana=asana, bandit=bandit)
    api = server.build_api(
        pool, reporter, [*plugin.routes(copy, config.tz), *web_app.routes(questions), *controls.routes(service),
                         *watch.routes(service), *web_updates.routes(updates.Builds(Path(config.updates_dir)), service)],
        hosts=config.api_hosts, version=updates.own_version())
    return Assembly(app, service, engine, asana, reporter, notifier, api)


def web_loop(config: Config, api, reporter):
    """The web server, started again after a minute if it stops or its port is taken."""
    return every(API_RETRY_SECONDS, lambda: server.serve(api, config.api_host, config.api_port),
                 "web server", reporter)


async def start_app(app) -> None:
    """Start the app inside `async with app`. post_init (which registers the command menu)
    only runs on its own under run_polling(), which we don't use, so call it here."""
    if app.post_init is not None:
        await app.post_init(app)
    await app.start()


async def run() -> None:
    config = Config.from_env()
    pool = await db.open_pool(config.database_url)
    async with pool.connection() as conn:
        if not config.new_database and await db.is_new(conn):
            await pool.close()
            raise SystemExit(EMPTY)
        await db.migrate(conn)
    parts = assemble(config, pool)
    app, service, asana, reporter = parts.app, parts.service, parts.asana, parts.reporter
    asyncio.get_running_loop().set_exception_handler(reporter.asyncio_handler)

    async with app:
        await start_app(app)
        await app.updater.start_polling(allowed_updates=["message", "callback_query"])
        log.info("started, time zone %s, Asana %s, weather %s", config.tz.key, "on" if asana else "off",
                 "on" if service.weather else "off")
        try:
            await asyncio.gather(*background_loops(service, reporter), web_loop(config, parts.api, reporter))
        except Exception as e:  # last resort: report before the container restarts us
            await reporter.report("the main process", e)
            raise
        finally:
            await app.updater.stop()
            await app.stop()
            if asana is not None:
                await asana.aclose()
            if service.weather is not None:
                await service.weather.aclose()
            if service.pusher.phone.firebase is not None:
                await service.pusher.phone.firebase.aclose()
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
