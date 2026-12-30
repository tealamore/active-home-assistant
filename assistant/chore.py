"""What a question in the app is about."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:   # pick needs the workflows, which need this
    from .pick import Unit

# One of these shows at a time: a new one takes the place of the last.
NUDGES = ["nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress"]
BY_ITSELF = "nudge"   # the rule of a suggestion that you didn't ask for (the suggestions table)


@dataclass(frozen=True)
class Chore:
    """What a question is about: a task, a part of one, or something you typed (no gid)."""
    gid: str | None
    name: str
    subtask: str | None = None
    block_minutes: int | None = None

    @classmethod
    def of(cls, unit: Unit) -> Chore:
        return cls(unit.task["external_id"], unit.name, unit.subtask, unit.block_minutes)
