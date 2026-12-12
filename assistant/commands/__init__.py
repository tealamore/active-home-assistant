"""One module per command. `all_commands()` is the menu, in keyboard order:
Today, Laundry, I'm free, Rest, Timers, Status."""
from __future__ import annotations

from ..bot import Command
from . import free, laundry, quiet, rest, start, status, sync, timer, today


def all_commands() -> list[Command]:
    return [
        start.COMMAND,
        today.COMMAND,
        laundry.COMMAND,
        free.COMMAND,
        *rest.COMMANDS,
        *timer.COMMANDS,
        quiet.COMMAND,
        status.COMMAND,
        sync.COMMAND,
    ]
