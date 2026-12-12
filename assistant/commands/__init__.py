"""One module per command. `all_commands()` is the menu, in keyboard order:
Today, Laundry, Rest, Timers, Status."""
from __future__ import annotations

from ..bot import Command
from . import laundry, quiet, rest, start, status, sync, timer, today


def all_commands() -> list[Command]:
    return [
        start.COMMAND,
        today.COMMAND,
        laundry.COMMAND,
        *rest.COMMANDS,
        *timer.COMMANDS,
        quiet.COMMAND,
        status.COMMAND,
        sync.COMMAND,
    ]
