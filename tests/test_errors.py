import asyncio
from types import SimpleNamespace

from assistant import bot, main, scheduler
from assistant.config import Config
from assistant.errors import REPEAT_WINDOW, ErrorReporter
from tests.fakes import FakeNotifier, make_update
from tests.test_integration import ENV


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


async def test_reports_once_per_window_per_error():
    n, clock = FakeNotifier(), Clock()
    r = ErrorReporter(n, clock)
    await r.report("x", ValueError("password=hunter2"))
    await r.report("x", ValueError("again"))
    await r.report("x", KeyError("k"))  # different error: reported
    await r.report("y", ValueError("v"))  # different place: reported
    clock.t = REPEAT_WINDOW + 1
    await r.report("x", ValueError("later"))
    assert [t for t, _ in n.sent] == [
        "Unexpected error in x: ValueError. Details are in docker compose logs.",
        "Unexpected error in x: KeyError. Details are in docker compose logs.",
        "Unexpected error in y: ValueError. Details are in docker compose logs.",
        "Unexpected error in x: ValueError. Details are in docker compose logs.",
    ]
    assert "hunter2" not in str(n.sent)


async def test_reporter_survives_telegram_being_down():
    class Down:
        async def send(self, text, buttons=None):
            raise RuntimeError("telegram down")

    await ErrorReporter(Down()).report("x", ValueError())  # no exception


async def test_asyncio_handler_reports_unawaited_task_errors():
    n = FakeNotifier()
    r = ErrorReporter(n)
    loop = asyncio.get_running_loop()
    r.asyncio_handler(loop, {"exception": OSError("boom")})
    r.asyncio_handler(loop, {"message": "no exception object"})
    await asyncio.sleep(0)
    assert [t for t, _ in n.sent] == [
        "Unexpected error in a background task: OSError. Details are in docker compose logs.",
        "Unexpected error in a background task: RuntimeError. Details are in docker compose logs.",
    ]


async def test_telegram_error_handler_reports_and_replies():
    n = FakeNotifier()
    handler = bot.error_handler(ErrorReporter(n))
    u = make_update()
    await handler(u, SimpleNamespace(error=ZeroDivisionError()))
    assert n.sent[0][0].startswith("Unexpected error in a Telegram command: ZeroDivisionError")
    assert u.effective_message.replies[0][0] == bot.ERROR_REPLY
    await handler(None, SimpleNamespace(error=ValueError()))  # no update to reply to: still reported
    assert len(n.sent) == 2


async def test_crashing_scheduled_event_is_reported(conn):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    async def boom(c, ev, late, now):
        raise LookupError("x")

    n = FakeNotifier()
    now = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)
    await scheduler.schedule(conn, "timer", now)
    await scheduler.tick(conn, {"timer": boom}, now, ZoneInfo("UTC"), reporter=ErrorReporter(n))
    assert n.sent[0][0].startswith("Unexpected error in the timer event: LookupError")


def test_the_apps_errors_reach_the_reporter():
    app = main.assemble(Config.from_env(ENV), None).app
    assert len(app.error_handlers) == 1
