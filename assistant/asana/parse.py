"""Read tasks the same way as the Asana Today Obsidian plugin.

Conventions (from the plugin's README):
- `Mow back (20)`: a 20-minute estimate, weight 60 / 20 = 3.
- `Research (t 120)`: trackable, offered in 30-minute chunks (30x4).
- A subtask `study (30x2)`: 30 minutes, to do twice. Finishing one makes it `study (30)`.
- Description lines:
    Category: home
    Subtasks:
    - [ ] switch (5)
    - [x] wash (10)
    - [ ] fold (15) (blocked)
    Pick one:
    - kitchen
    - office
- Getting-ahead markers added for this bot:
    Early: no     never suggest before the due date
    Gap: 3d       don't suggest if a same-named task was completed in the last 3 days

Everything here is pure functions so it can be tested without Asana.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CHUNK = 30
_ESTIMATE = re.compile(r"\(\s*(t\s*)?(\d{1,4})\s*\)", re.IGNORECASE)
_REPEAT = re.compile(r"\(\s*(\d{1,4})\s*x\s*(\d{1,3})\s*\)", re.IGNORECASE)
_KEY_LINE = re.compile(r"^\s*([A-Za-z][A-Za-z ]*?)\s*:\s*(.*?)\s*$")
_CHECK = re.compile(r"^\s*[-*]\s*\[( |x|X)\]\s*(.+?)\s*$")
_BULLET = re.compile(r"^\s*[-*]\s+(.+?)\s*$")
_BLOCKED_SUFFIX = re.compile(r"\s*\(blocked\)\s*$", re.IGNORECASE)
_GAP = re.compile(r"^(\d{1,3})\s*d?$", re.IGNORECASE)


@dataclass(frozen=True)
class Estimate:
    minutes: int | None
    trackable: bool = False


def parse_estimate(name: str) -> Estimate:
    """The last `(N)` or `(t N)` in the name. Zero counts as no estimate."""
    matches = list(_ESTIMATE.finditer(name))
    if not matches:
        return Estimate(None)
    m = matches[-1]
    minutes = int(m.group(2))
    if minutes <= 0:
        return Estimate(None)
    return Estimate(minutes, trackable=bool(m.group(1)))


def parse_subtask_estimate(text: str) -> tuple[int | None, int]:
    """(minutes, repeats) for a subtask: `study (30x2)` -> (30, 2). Only subtasks repeat."""
    m = _REPEAT.search(text)
    if not m:
        return parse_estimate(text).minutes, 1
    return int(m.group(1)) or None, max(int(m.group(2)), 1)


def subtask_name(text: str) -> str:
    """A subtask's name without its estimate, to recognize it in a later copy."""
    m = _REPEAT.search(text)
    if m:
        return " ".join((text[: m.start()] + text[m.end():]).split()).casefold()
    return base_name(text)


def base_name(name: str) -> str:
    """The name without its estimate, for matching repeats (Gap:) and top-level categories."""
    matches = list(_ESTIMATE.finditer(name))
    if matches:
        m = matches[-1]
        name = name[: m.start()] + name[m.end():]
    return " ".join(name.split()).casefold()


def chunks(minutes: int) -> list[int]:
    """`(t 100)` -> [30, 30, 30, 10]."""
    full, rest = divmod(minutes, CHUNK)
    return [CHUNK] * full + ([rest] if rest else [])


def weight(minutes: int | None, trackable: bool = False) -> float:
    """60 / minutes; a trackable task adds up its chunks' weights."""
    if not minutes:
        return 0.0
    if trackable:
        return sum(60 / c for c in chunks(minutes))
    return 60 / minutes


@dataclass
class Subtask:
    text: str
    minutes: int | None
    done: bool = False
    blocked: bool = False
    repeats: int = 1

    def as_dict(self) -> dict:
        return {"text": self.text, "minutes": self.minutes, "done": self.done, "blocked": self.blocked,
                "repeats": self.repeats}


@dataclass
class Description:
    category: str | None = None
    subtasks: list[Subtask] = field(default_factory=list)
    pick_options: list[str] = field(default_factory=list)
    early_ok: bool = True
    gap_days: int | None = None
    blocked: bool = False


def parse_description(notes: str | None) -> Description:
    d = Description()
    section: str | None = None  # "subtasks" or "pick" while reading a list
    for raw in (notes or "").splitlines():
        line = raw.rstrip()
        if section == "subtasks":
            m = _CHECK.match(line)
            if m:
                text = m.group(2)
                blocked = bool(_BLOCKED_SUFFIX.search(text))
                text = _BLOCKED_SUFFIX.sub("", text)
                minutes, repeats = parse_subtask_estimate(text)
                d.subtasks.append(Subtask(text, minutes, done=m.group(1) != " ", blocked=blocked, repeats=repeats))
                continue
            if not line.strip():
                continue
            section = None
        elif section == "pick":
            m = _BULLET.match(line)
            if m and not _CHECK.match(line):
                d.pick_options.append(m.group(1))
                continue
            if not line.strip():
                continue
            section = None

        m = _KEY_LINE.match(line)
        if not m:
            continue
        key, value = m.group(1).strip().casefold(), m.group(2)
        if key == "category" and value and d.category is None:
            d.category = value.casefold()
        elif key == "subtasks" and not value:
            section = "subtasks"
        elif key == "pick one" and not value:
            section = "pick"
        elif key == "early":
            d.early_ok = value.casefold() not in ("no", "false", "never")
        elif key == "gap":
            g = _GAP.match(value)
            if g and int(g.group(1)) > 0:
                d.gap_days = int(g.group(1))
        elif key == "blocked":
            d.blocked = value.casefold() in ("", "yes", "true")
    return d


def open_subtasks(subtasks: list[Subtask] | list[dict]) -> list[dict]:
    items = [s.as_dict() if isinstance(s, Subtask) else s for s in subtasks]
    return [s for s in items if not s["done"]]


def is_blocked(desc: Description) -> bool:
    """Blocked by its own marker, or because every open subtask with an estimate is blocked."""
    if desc.blocked:
        return True
    open_ = open_subtasks(desc.subtasks)
    return bool(open_) and all(s["blocked"] for s in open_)
