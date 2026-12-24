"""Starts the updater, and goes back to the version before if a new one keeps stopping.

`setup` copies this file to the updater's own folder, and Windows starts that copy when you sign in.
No update changes it, so it's small and needs nothing else:

    starter.py          keeps the updater running
    starter.py now      passes a command on to it
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

# How the updater ends. Every version has to keep to these.
STOPPED, CANNOT_RUN, START_AGAIN = 0, 3, 75   # told to; trying again won't help; a newer version is in

TOO_OFTEN, WITHIN, PAUSE = 3, 600, 10         # so many stops in so many seconds is the version's fault


class Starter:
    def __init__(self, home: Path, *, run=subprocess.call, clock=time.monotonic, sleep=time.sleep):
        self._home, self._run, self._clock, self._sleep = home, run, clock, sleep

    def versions(self) -> list[int]:
        """The ones to start, the first unless it keeps stopping."""
        listed = json.loads((self._home / "starter.json").read_text(encoding="utf-8"))["versions"]
        return [v for v in listed if (self._home / "versions" / str(int(v)) / "updater" / "__main__.py").is_file()]

    def use(self, versions: list[int]) -> None:
        new = self._home / "starter.json.new"
        with new.open("w", encoding="utf-8") as f:
            json.dump({"versions": versions}, f)
            f.flush()
            os.fsync(f.fileno())   # or a power cut can leave it empty
        new.replace(self._home / "starter.json")

    def command(self, version: int, *arguments: str) -> int:
        # -E and -s leave out whatever else is set up for Python on this PC.
        return self._run([sys.executable, "-E", "-s", "-m", "updater", *arguments],
                         cwd=self._home / "versions" / str(version))

    def keep_running(self) -> int:
        stops: list[float] = []
        while versions := self.versions():
            code = self.command(versions[0], "run")
            if code in (STOPPED, CANNOT_RUN):
                return code
            if code == START_AGAIN:
                stops = []
                continue
            stops = [moment for moment in stops if self._clock() - moment < WITHIN] + [self._clock()]
            if len(stops) >= TOO_OFTEN and len(versions) > 1:
                self.use(versions[1:])
                stops = []
            else:
                self._sleep(WITHIN if len(stops) >= TOO_OFTEN else PAUSE)
        return CANNOT_RUN


def main() -> int:
    starter = Starter(Path(__file__).resolve().parent)
    if not sys.argv[1:]:
        return starter.keep_running()
    versions = starter.versions()
    return starter.command(versions[0], *sys.argv[1:]) if versions else CANNOT_RUN


if __name__ == "__main__":
    sys.exit(main())
