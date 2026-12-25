import asyncio

from assistant import scheduler
from assistant.errors import REPEAT_WINDOW, ErrorReporter
from tests.fakes import FakeMessenger


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


async def test_reports_once_per_window_per_error():
    m, clock = FakeMessenger(), Clock()
    r = ErrorReporter(m, clock)
    await r.report("x", ValueError("password=hunter2"))
    await r.report("x", ValueError("again"))
    await r.report("x", KeyError("k"))  # different error: reported
    await r.report("y", ValueError("v"))  # different place: reported
    clock.t = REPEAT_WINDOW + 1
    await r.report("x", ValueError("later"))
    assert m.sent == [
        "Unexpected error in x: ValueError. Details are in docker compose logs.",
        "Unexpected error in x: KeyError. Details are in docker compose logs.",
        "Unexpected error in y: ValueError. Details are in docker compose logs.",
        "Unexpected error in x: ValueError. Details are in docker compose logs.",
    ]
    assert "hunter2" not in str(m.sent)


async def test_asyncio_handler_reports_unawaited_task_errors():
    m = FakeMessenger()
    r = ErrorReporter(m)
    loop = asyncio.get_running_loop()
    r.asyncio_handler(loop, {"exception": OSError("boom")})
    r.asyncio_handler(loop, {"message": "no exception object"})
    await asyncio.sleep(0)
    assert m.sent == [
        "Unexpected error in a background task: OSError. Details are in docker compose logs.",
        "Unexpected error in a background task: RuntimeError. Details are in docker compose logs.",
    ]


async def test_crashing_scheduled_event_is_reported(conn):
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    async def boom(c, ev, late, now):
        raise LookupError("x")

    m = FakeMessenger()
    now = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)
    await scheduler.schedule(conn, "timer", now)
    await scheduler.tick(conn, {"timer": boom}, now, ZoneInfo("UTC"), reporter=ErrorReporter(m))
    assert m.sent[0].startswith("Unexpected error in the timer event: LookupError")
