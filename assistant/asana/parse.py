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
    Bump: no      never move it to the next day by itself
    Gap: 3d       don't suggest if a same-named task was completed in the last 3 days
    At home: yes  only suggest it while you're home. "no" is for what's filed under home but can be done anywhere
  The plugin reads Category and Blocked only at the very top, so these go below them.

Everything here is pure functions so it can be tested without Asana.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

CHUNK = 30
MAX_MINUTES = 999_999
MAX_REPEATS = 999
# Each finds one thing in a name or a line of the description. The first three are exactly the
# plugin's (its breakdown.ts), so that both read every name the same way.
# Anyone who can edit a task writes these lines, so each must also be quick on a very long one.
#
# "Dishes (15)" -> "15": 15 minutes
_ESTIMATE = re.compile(r"\(([0-9]+)\)")
# "Research (t 120)" -> "120": 120 minutes, offered in 30-minute chunks
_TRACKABLE = re.compile(r"\(t\s*([0-9]+)\)", re.IGNORECASE)
# "study (30x2)" -> "30" and "2": 30 minutes, to do twice
_REPEAT = re.compile(r"\(([0-9]+)x([0-9]+)\)", re.IGNORECASE)
# "Category" and "Pick one": what can stand before the colon in "Category: home"
_KEY = re.compile(r"[A-Za-z][A-Za-z ]*")
# "- [x] wash (10)" -> "x" and "wash (10)", and "- [ ] switch (5)" -> " " and "switch (5)"
_CHECK = re.compile(r"^\s*[-*] \[( |x|X)\] (.*\S|.)\s*$")
# "Subtasks:": finds the line that starts the list
_SUBTASKS = re.compile(r"^\s*subtasks:\s*$", re.IGNORECASE)
# "- kitchen" -> "kitchen"
_BULLET = re.compile(r"^\s*[-*]\s+(\S.*)$")
_BLOCKED = "(blocked)"
_YES_OR_NO = {"": True, "yes": True, "true": True, "no": False, "false": False}
# "At home" and "At-home": what can stand before the colon in "At home: yes"
_AT_HOME = re.compile(r"at[ -]home", re.IGNORECASE)
# "3d", "3 d" or "3" -> "3": 3 days
_GAP = re.compile(r"^(\d{1,3})\s*d?$", re.IGNORECASE)


@dataclass(frozen=True)
class Estimate:
    minutes: int | None
    trackable: bool = False


def _number(digits: str, most: int) -> int:
    """`120` -> 120, but never more than `most`: a longer number is a typo, and might not fit in
    the database. Its length is checked first, since Python won't read one with thousands of digits."""
    digits = digits.lstrip("0") or "0"
    return most if len(digits) > len(str(most)) else min(int(digits), most)


def parse_estimate(name: str) -> Estimate:
    """`Research (t 120)` -> 120 minutes and trackable, `Dishes (15)` -> 15 minutes. If a name has
    both, `(t N)` counts. Zero counts as no estimate."""
    trackable = _TRACKABLE.search(name)
    found = trackable or _ESTIMATE.search(name)
    minutes = _number(found[1], MAX_MINUTES) if found else 0
    return Estimate(minutes or None, trackable=trackable is not None and minutes > 0)


def parse_subtask_estimate(text: str) -> tuple[int | None, int]:
    """(minutes, repeats) for a subtask: `study (30x2)` -> (30, 2), `wash (10)` -> (10, 1), and
    `wash` -> (None, 1). Only subtasks repeat, and only tasks can be trackable."""
    repeated = _REPEAT.search(text)
    if repeated:
        return _number(repeated[1], MAX_MINUTES) or None, max(_number(repeated[2], MAX_REPEATS), 1)
    once = _ESTIMATE.search(text)
    return (_number(once[1], MAX_MINUTES) or None) if once else None, 1


def display_name(name: str) -> str:
    """A task's name without its estimate, for showing: `Mow back (20)` -> `Mow back`."""
    return " ".join(_ESTIMATE.sub("", _TRACKABLE.sub("", name, count=1), count=1).split())


def subtask_display_name(text: str) -> str:
    """The same for a subtask, which can repeat: `Study (30x2)` -> `Study`."""
    if _REPEAT.search(text):
        return " ".join(_REPEAT.sub("", text, count=1).split())
    return display_name(text)


def subtask_name(text: str) -> str:
    """`Study (30x2)` -> `study`: a subtask's name without its estimate, to recognize it in a later copy."""
    return subtask_display_name(text).casefold()


def base_name(name: str) -> str:
    """`Mow back (20)` -> `mow back`: the name without its estimate, for matching repeats (Gap:) and
    top-level categories."""
    return display_name(name).casefold()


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
    bump_ok: bool = True
    at_home: bool | None = None   # None: it doesn't say


def _without_blocked(text: str) -> tuple[str, bool]:
    """`fold (15) (blocked)` -> (`fold (15)`, True)."""
    if text[-len(_BLOCKED):].lower() == _BLOCKED:
        return text[:-len(_BLOCKED)].rstrip(), True
    return text, False


def parse_description(notes: str | None) -> Description:
    d = Description()
    section: str | None = None  # "subtasks" or "pick" while reading a list
    subtasks_seen = False   # only the first list counts, and it ends at the first line that isn't an item
    for raw in (notes or "").split("\n"):
        line = raw.rstrip()
        if section == "subtasks":
            m = _CHECK.match(raw)
            if m:
                text, blocked = _without_blocked(m.group(2))
                minutes, repeats = parse_subtask_estimate(text)
                d.subtasks.append(Subtask(text, minutes, done=m.group(1) != " ", blocked=blocked, repeats=repeats))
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

        key, colon, value = (part.strip() for part in line.partition(":"))
        if colon and _AT_HOME.fullmatch(key):
            d.at_home = _YES_OR_NO.get(value.casefold(), d.at_home)
            continue
        if not colon or not _KEY.fullmatch(key):
            continue
        key = key.casefold()
        if key == "category" and value and d.category is None:
            d.category = value.casefold()
        elif key == "subtasks" and not value and not subtasks_seen:
            section, subtasks_seen = "subtasks", True
        elif key == "pick one" and not value:
            section = "pick"
        elif key == "early":
            d.early_ok = value.casefold() not in ("no", "false", "never")
        elif key == "bump":
            d.bump_ok = value.casefold() not in ("no", "false", "never")
        elif key == "gap":
            g = _GAP.match(value)
            if g and int(g.group(1)) > 0:
                d.gap_days = int(g.group(1))
        elif key == "blocked":
            d.blocked = value.casefold() in ("", "yes", "true")
    return d


def tick_subtask(notes: str | None, text: str, left_open: int = 0) -> str | None:
    """The description with this subtask finished once: ticked, or with one repeat fewer
    (`study (30x2)` becomes `study (30)`). `text` is the subtask exactly as written, without
    `(blocked)`. Everything else is kept as it was. None if it isn't there, or already done: no more
    than `left_open` that read the same are still open."""
    lines = (notes or "").split("\n")
    header = next((i for i, line in enumerate(lines) if _SUBTASKS.match(line)), len(lines))
    same = []
    for i in range(header + 1, len(lines)):
        item = _CHECK.match(lines[i])
        if not item:
            break
        if item.group(1) == " " and _without_blocked(item.group(2))[0] == text:
            same.append((i, item.start(1)))
    if len(same) <= left_open:
        return None
    i, mark = same[0]
    if parse_subtask_estimate(text)[1] == 1:
        lines[i] = lines[i][:mark] + "x" + lines[i][mark + 1:]
    else:
        lines[i] = lines[i].replace(text, one_fewer(text), 1)
    return "\n".join(lines)


def one_fewer(text: str) -> str:
    """`study (30x3)` -> `study (30x2)` -> `study (30)`."""
    def fewer(m: re.Match) -> str:
        left = _number(m[2], 1_000_000_000) - 1
        return f"({m[1]}x{left})" if left > 1 else f"({m[1]})"
    return _REPEAT.sub(fewer, text, count=1)


def open_subtasks(subtasks: list[Subtask] | list[dict]) -> list[dict]:
    items = [s.as_dict() if isinstance(s, Subtask) else s for s in subtasks]
    return [s for s in items if not s["done"]]


def is_blocked(desc: Description) -> bool:
    """Blocked by its own marker, or because every open subtask with an estimate is blocked."""
    if desc.blocked:
        return True
    open_ = open_subtasks(desc.subtasks)
    return bool(open_) and all(s["blocked"] for s in open_)
