"""New versions of the app, the watcher and the Firefox add-on, handed out from here.

The updater, a program on this PC, checks what you merged and puts each build in UPDATES_DIR:

    watcher/42/build.json   {"version": 42, "commit": "...", "needs_contract": 1, "size": 81920, "sha256": "..."}
    watcher/42/watcher.zip  (app.apk for the app, addon.xpi for the add-on)

It writes a build under another name, checks it, and renames the folder last, so a folder whose name
is a number is complete. The assistant only reads them, and passes over a file that isn't the size
or doesn't have the SHA-256 that its build.json gives.
"""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import scheduler, settings

log = logging.getLogger(__name__)

CONTRACT = 1   # goes up when another program starts to depend on something new here
FILES = {"app": "app.apk", "watcher": "watcher.zip", "addon": "addon.xpi"}
PARTS = ("assistant", *FILES)
MOST = 2**31 - 1   # what a version can be
QUIET = timedelta(minutes=15)
# A few seconds without the assistant would make these late, or lose your chance to undo.
IN_THE_WAY = ("timer", "wf_step", "wf_prompt", "completion")


def number(value) -> int | None:
    """A version: a whole number from 1."""
    return value if type(value) is int and 1 <= value <= MOST else None


def _read(folder: Path) -> dict | None:
    try:
        build = json.loads((folder / "build.json").read_text("utf-8"))
        return build if number(build["version"]) and number(build["needs_contract"]) else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def own_version(folder: Path = Path(__file__).parent) -> int:
    """This assistant's version, or 0 if you built it by hand."""
    build = _read(folder)
    return build["version"] if build else 0


@dataclass(frozen=True)
class Build:
    version: int
    file: Path
    size: int
    sha256: str


class Builds:
    def __init__(self, folder: Path):
        self.folder = folder
        self._hashes: dict[tuple, str] = {}   # by file and when it last changed, so each is read once

    def newest(self, part: str) -> Build | None:
        """The newest one that this assistant is new enough for."""
        try:
            names = [p.name for p in (self.folder / part).iterdir()]
        except OSError:
            return None   # nothing there yet
        for version in sorted((int(n) for n in names if n.isascii() and n.isdigit() and len(n) < 11), reverse=True):
            build = self.get(part, version)
            if build is not None:
                return build
        return None

    def get(self, part: str, version: int) -> Build | None:
        folder = self.folder / part / str(version)
        about, file = _read(folder), folder / FILES[part]
        if about is None or about["version"] != version or about["needs_contract"] > CONTRACT:
            return None
        try:
            found = file.stat()
            if found.st_size != about.get("size"):
                log.warning("the %s build %s isn't the size it should be", part, version)
                return None
            key = (file, found.st_size, found.st_ino, found.st_mtime_ns, found.st_ctime_ns)
            if key not in self._hashes:
                with file.open("rb") as f:
                    self._hashes[key] = hashlib.file_digest(f, "sha256").hexdigest()
            if self._hashes[key] != about.get("sha256"):
                log.warning("the %s build %s doesn't have its SHA-256", part, version)
                return None
            return Build(version, file, found.st_size, self._hashes[key])
        except OSError as e:
            log.warning("can't read the %s build %s: %s", part, version, type(e).__name__)
            return None


async def paused(conn) -> bool:
    return await settings.get(conn, "updates", "on") == "paused"


async def saw(conn, part: str, device: str, version: int, now: datetime) -> None:
    await conn.execute(
        "INSERT INTO versions VALUES (%s, %s, %s, %s) ON CONFLICT (part, device)"
        " DO UPDATE SET version = EXCLUDED.version, seen_at = EXCLUDED.seen_at", (part, device, version, now))


async def versions(conn) -> list[dict]:
    """What each program on each device last said it has. The assistant's own comes first."""
    cur = await conn.execute("SELECT part, device, version, seen_at FROM versions ORDER BY part, device")
    return [{"part": "assistant", "device": None, "version": own_version(), "seen_at": None}, *await cur.fetchall()]


async def in_the_way(conn, now: datetime) -> datetime | None:
    """When the last of what's coming up is over, if anything is due in the next 15 minutes. That includes
    a game's ring, also while it rings."""
    cur = await conn.execute(
        "SELECT max(at) AS at FROM (SELECT due_at AS at FROM scheduled_events WHERE status = 'pending' AND kind = ANY(%(kinds)s)"
        "  AND NOT payload ? %(held)s"   # that one waits until you're home, however long that is
        " UNION ALL SELECT show_at FROM questions WHERE status = 'open' AND kind = 'time_up') soon WHERE at <= %(soon)s",
        {"kinds": list(IN_THE_WAY), "soon": now + QUIET, "held": scheduler.HELD})
    last = (await cur.fetchone())["at"]
    return last and max(last, now) + timedelta(minutes=1)


async def result(conn, part: str, version: int, status: str, now: datetime, late: bool = False) -> str | None:
    """Keep how an update went. Returns what to tell you, once, if it went wrong. `late` is one that was
    cut off and finished later."""
    cur = await conn.execute("INSERT INTO update_results VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                             (part, version, status, now))
    if await cur.fetchone() is None or (status == "updated" and not late):
        return None
    name = {"app": "The app", "watcher": "The PC watcher", "addon": "The Firefox add-on"}.get(part, "The assistant")
    if status == "updated":
        return f"{name}'s update to version {version} was cut off, so it may have been off for a while. It's in now."
    if status == "rolled_back":
        return f"{name}'s update to version {version} didn't work, so the version before it is back."
    return f"{name}'s update to version {version} couldn't be installed. Nothing changed."
