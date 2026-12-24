"""Reading fields out of a request's JSON. A field that isn't what it should be is a 400 that
names the field and never repeats the value. `read_json` has already refused text and numbers that
can't be stored."""
from __future__ import annotations

import re
from datetime import datetime, timezone
from uuid import UUID

from .server import bad_field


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


def utc(moment: datetime) -> str:
    """A time the way every reply has it."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def typed(value, name: str, longest: int = 200) -> str | None:
    """Text on one line, without stray spaces or control characters. Only spaces counts as nothing."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > longest:
        raise bad_field(f"{name} must be text of at most {longest} characters.")
    return " ".join(UNSEEN.sub(" ", value).split()) or None


def whole(value, name: str, low: int, high: int) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise bad_field(f"{name} must be a whole number from {low} to {high}.")
    return value
