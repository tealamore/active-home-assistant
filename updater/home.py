"""The updater's own folder, in your user folder and outside every version:

    starter.py, starter.json    starts the updater, and which versions it may start
    state.json                  what's installed and what to skip
    github.key, assistant.key   its two keys
    versions/42/                the assistant's code, which this updater comes with too
    backups/                    the database before each update, for 14 days
    updater.log
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path


WINDOWS = os.name == "nt"


def folder() -> Path:
    if WINDOWS:
        return Path(os.environ["LOCALAPPDATA"]) / "assistant-updater"
    return Path.home() / ".local/share/assistant-updater"


class Home:
    def __init__(self, path: Path):
        self.path = path
        self.versions, self.backups = path / "versions", path / "backups"

    def make(self) -> None:
        for folder in (self.path, self.versions, self.backups):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o700)   # on Windows, your user folder is private already

    def _write(self, name: str, text: str) -> None:
        new = self.path / f"{name}.new"
        new.unlink(missing_ok=True)
        with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())   # or a power cut can leave it empty
        rename(new, self.path / name)

    # ---------- what it remembers ----------

    def state(self) -> dict:
        """`settings`: the folder with your .env. `trusted`: per repository, the last commit known to be
        yours. `current` and `before`: the assistant's versions, 0 for one that you built by hand.
        `swapping`: the version being put in right now. `bad`: ones to skip. `tries`: builds that failed."""
        try:
            saved = json.loads((self.path / "state.json").read_text("utf-8"))
        except (FileNotFoundError, ValueError):   # not there yet, or a disk error. `setup` makes a new one.
            saved = {}
        return {"settings": None, "trusted": {}, "current": 0, "before": 0, "swapping": None, "bad": [], "tries": {}, **saved}

    def remember(self, **changes) -> None:
        self._write("state.json", json.dumps({**self.state(), **changes}, indent=2))

    # ---------- keys ----------

    def key(self, name: str) -> str:
        return (self.path / f"{name}.key").read_text("utf-8").strip()

    def save_key(self, name: str, key: str) -> None:
        self._write(f"{name}.key", key)


def rename(old: Path, new: Path) -> None:
    """A virus scanner can hold on to new files for a moment."""
    for _ in range(9):
        try:
            old.replace(new)
            return
        except PermissionError:
            time.sleep(0.5)
    old.replace(new)


class OnlyOne:
    """Two updaters at once would get in each other's way."""

    def __init__(self, home: Home):
        self._file = home.path / "lock"

    def __enter__(self) -> bool:
        self._open = self._file.open("a+")
        try:
            if WINDOWS:
                import msvcrt
                msvcrt.locking(self._open.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._open, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def __exit__(self, *_) -> None:
        self._open.close()
