"""Reading fields out of a request's JSON. A field that isn't what it should be is a 400 that
names the field and never repeats the value. `read_json` has already refused text and numbers that
can't be stored."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from uuid import UUID

from .server import bad_field

_GID = re.compile(r"[0-9]{1,32}")
# Characters that can't be seen, and can move or hide the ones around them: \x1b[31m, \u202e
UNSEEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def uuid(value, name: str) -> UUID:
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        parsed = None
    if parsed is None or str(parsed) != value.lower():   # UUID() also takes braces and urn: forms
        raise bad_field(f"{name} must be a uuid.")
    return parsed


def moment(value, name: str) -> datetime:
    """A time with its offset, such as 2026-12-24T01:11:00Z."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or not 2000 <= parsed.year <= 2100:
            raise ValueError
        return parsed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise bad_field(f"{name} must be a UTC time like 2026-12-24T01:11:00Z.") from None


def typed(value, name: str, longest: int = 200) -> str | None:
    """Text on one line, without stray spaces or control characters. Only spaces counts as nothing."""
    if value is None or value == "":
        return None
    return " ".join(UNSEEN.sub(" ", exact(value, name, longest)).split()) or None


def whole(value, name: str, low: int, high: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise bad_field(f"{name} must be a whole number from {low} to {high}.")
    return value


def gid(value, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _GID.fullmatch(value):
        raise bad_field(f"{name} must be a task's gid.")
    return value


def exact(value, name: str, longest: int = 1000) -> str | None:
    """Text used as it is, such as a subtask as written."""
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > longest:
        raise bad_field(f"{name} must be text of 1 to {longest} characters.")
    return value


def several(value, name: str, each, most: int = 200) -> list:
    """A list of ids, each read by `each`. Missing or null counts as empty."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > most or None in value:
        raise bad_field(f"{name} must be a list of at most {most} ids.")
    return [each(item, name) for item in value]
