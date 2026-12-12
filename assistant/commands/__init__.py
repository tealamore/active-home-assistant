"""One module per command. `all_commands()` is the menu, in keyboard order."""
from __future__ import annotations

from ..bot import Command
from . import laundry, start, sync, timer


def all_commands() -> list[Command]:
    return [
        start.COMMAND,
        laundry.COMMAND,
        *timer.COMMANDS,
        sync.COMMAND,
    ]
