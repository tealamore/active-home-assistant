"""One module per command. Each registers itself with the @command decorator
from assistant.bot, so adding a command is just adding a file here.
`all_commands()` imports every module in this folder and returns the commands
sorted by their `order`, which is also the keyboard order."""
from __future__ import annotations

import importlib
import pkgutil

from ..bot import COMMANDS, Command


def all_commands() -> list[Command]:
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")
    return sorted(COMMANDS, key=lambda c: (c.order, c.name))
