"""The catch-all for unexpected errors.

Anything that escapes a command, a background loop or a scheduled event ends
up in ErrorReporter.report: it's logged with its traceback and you get a
Telegram message right away. Repeats of the same error from the same place
are held back for 10 minutes so a crash loop can't flood the chat. Only the
error's type goes to Telegram; its text can hold secrets, so that stays in the
logs.
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

REPEAT_WINDOW = 600  # seconds


class ErrorReporter:
    def __init__(self, notifier, clock=time.monotonic):
        self.notifier = notifier
        self.clock = clock
        self._last: dict[tuple[str, str], float] = {}

    async def report(self, where: str, exc: BaseException | None) -> None:
        name = type(exc).__name__ if exc is not None else "unknown error"
        log.error("unexpected error in %s", where, exc_info=exc)
        key = (where, name)
        now = self.clock()
        if key in self._last and now - self._last[key] < REPEAT_WINDOW:
            return
        self._last[key] = now
        try:
            await self.notifier.send(f"Unexpected error in {where}: {name}. Details are in docker compose logs.")
        except Exception:  # Telegram itself may be what's broken
            log.warning("couldn't send the error report")

    def asyncio_handler(self, loop, context: dict) -> None:
        """For loop.set_exception_handler: errors in tasks nobody awaited."""
        exc = context.get("exception") or RuntimeError(context.get("message", "asyncio error"))
        loop.create_task(self.report("a background task", exc))
