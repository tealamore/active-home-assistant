"""Swapping the assistant for a newer version, and back if that one doesn't answer.

Each version is an image and a folder with that version's docker-compose.yml. Your .env and Docker
project stay where they are, so the database and its password are the same for all of them. The
database's own container is never replaced, only started if it was stopped.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import builds, starter
from .github import BROKEN, GitHub, Refused, Run
from .home import Home, rename

log = logging.getLogger("updater")

ANSWERS_WITHIN = 120                 # seconds for a new version to say that it's there
KEEP_BACKUPS = timedelta(days=14)
FREE = 3 * 1024 ** 3                 # bytes an image and a backup may need
OURS = ("assistant", "web")          # and not the database


class NotNow(Exception):
    """Nothing is wrong, but the update has to wait."""


class Assistant:
    def __init__(self, home: Home, *, docker: tuple[str, ...] = ("docker",), sleep=time.sleep):
        self.home, self._docker, self._sleep = home, docker, sleep
        self._address: str | None = None

    # ---------- Docker ----------

    def _run(self, *args: str, minutes: float = 5, **more) -> subprocess.CompletedProcess:
        # No shell. The output can hold settings, so it's never logged.
        window = {"creationflags": subprocess.CREATE_NO_WINDOW} if hasattr(subprocess, "CREATE_NO_WINDOW") else {}
        more = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, **more}
        try:
            return subprocess.run([*self._docker, *args], stderr=subprocess.PIPE, timeout=minutes * 60, **window, **more)
        except FileNotFoundError:
            raise NotNow("Docker isn't installed, or isn't on the PATH") from None
        except subprocess.TimeoutExpired:
            raise Refused(f"docker {args[0]} took too long") from None

    def compose(self, version: int, *args: str, **more) -> subprocess.CompletedProcess:
        """docker compose for that version. 0 is the one you built by hand, in your own folder."""
        settings = self.home.state()["settings"]
        if settings is None:
            raise NotNow("Run setup again: state.json is gone or broken")
        settings = Path(settings)
        if not version:
            return self._run("compose", *args, cwd=settings, **more)
        folder, own = self.home.versions / str(version), settings / "docker-compose.override.yml"
        files = [folder / "docker-compose.yml", *([own] if own.is_file() else []), folder / "image.json"]
        return self._run("compose", "--project-directory", str(settings), *(x for f in files for x in ("-f", str(f))),
                         *args, **more)

    def config(self, version: int) -> dict:
        r = self.compose(version, "config", "--format", "json")
        if r.returncode:
            raise NotNow("Docker can't read the assistant's settings")
        return json.loads(r.stdout)

    def updates_folder(self) -> Path:
        volumes = self.config(self.home.state()["current"])["services"]["assistant"]["volumes"]
        return Path(next(v["source"] for v in volumes if v["target"] == "/updates"))

    def hosts(self) -> list[str]:
        """The names that other devices reach the assistant by, from your .env."""
        names = self.config(self.home.state()["current"])["services"]["assistant"]["environment"].get("API_HOSTS") or ""
        return [name.strip().lower() for name in names.split(",") if name.strip()]

    # ---------- the running one ----------

    def _call(self, path: str, body: dict | None = None):
        if self._address is None:
            port = self.config(self.home.state()["current"])["services"]["web"]["ports"][0]["published"]
            self._address = f"http://127.0.0.1:{int(port)}"
        request = urllib.request.Request(self._address + path, None if body is None else json.dumps(body).encode(), {
            "Authorization": f"Bearer {self.home.key('assistant')}", "Content-Type": "application/json"})
        # Never through a proxy: it's on this PC.
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=10) as r:
                return json.loads(r.read(100_000) or b"null")
        except BROKEN:
            self._address = None   # API_PORT may have changed
            raise

    def version(self) -> int | None:
        """What the running assistant says it is, or None if it doesn't answer."""
        try:
            return int(self._call("/v1/health")["version"])
        except (*BROKEN, ValueError, KeyError, TypeError):
            return None

    def quiet(self) -> None:
        """Raises NotNow if a restart would be in the way."""
        try:
            reply = self._call("/v1/restart-ok")
        except urllib.error.HTTPError as e:
            raise NotNow(f"the assistant answered {e.code}. Run setup again if its key was cancelled") from None
        except (*BROKEN, ValueError) as e:
            raise NotNow(f"the assistant doesn't answer ({type(e).__name__})") from None
        if reply.get("ok") is not True:
            raise NotNow("something is due" if reply.get("after") else "updates are paused")

    def tell(self, part: str, version: int, status: str, **more) -> None:
        try:
            self._call("/v1/updates/result", {"part": part, "version": version, "status": status, **more})
        except (*BROKEN, ValueError) as e:
            log.warning("couldn't tell the assistant how it went (%s)", type(e).__name__)

    # ---------- updating ----------

    def room(self) -> bool:
        return shutil.disk_usage(self.home.path).free > FREE

    def prepare(self, github: GitHub, run: Run) -> None:
        """Get the code and build the image, while the old version keeps running."""
        folder = self.home.versions / str(run.version)
        if not folder.exists():
            new = self.home.versions / f".new-{run.version}"
            builds.clear(new)
            builds.fetch_code(github, run, new)
            # The assistant says this version in /v1/health.
            (new / "assistant" / "build.json").write_text(json.dumps(
                {"version": run.version, "commit": run.commit, "needs_contract": 1}), "utf-8")
            image = {"image": f"active-home-assistant:{run.version}", "build": {"context": str(folder)}}
            (new / "image.json").write_text(json.dumps({"services": {name: image for name in OURS}}), "utf-8")
            rename(new, folder)
        built = self.compose(run.version, "build", "assistant", minutes=30)
        if built.returncode:
            (self.home.path / "build.log").write_bytes(built.stdout + built.stderr)
            raise Refused("the new version can't be built. What Docker said is in build.log")

    def back_up(self, version: int) -> Path:
        """Save the database, and check that it can be read back and has your tasks in it."""
        now = datetime.now(timezone.utc)
        file = self.home.backups / f"{now:%Y-%m-%d-%H%M%S}-before-{version}.dump"
        for cut_off in self.home.backups.glob("*.part"):
            cut_off.unlink()
        part = file.with_suffix(".part")
        current = self.home.state()["current"]
        with part.open("wb") as f:
            dumped = self.compose(current, "exec", "-T", "db", "pg_dump", "-U", "assistant", "-d", "assistant", "-Fc",
                                  stdout=f, minutes=30)
        with part.open("rb") as f:
            listed = self.compose(current, "exec", "-T", "db", "pg_restore", "--list", stdin=f)
        with part.open("rb") as f:   # the list is at the start, so read the rest as well
            whole = self.compose(current, "exec", "-T", "db", "pg_restore", "-f", "/dev/null", stdin=f, minutes=30)
        if dumped.returncode or listed.returncode or whole.returncode or b"TABLE DATA public tasks " not in listed.stdout:
            part.unlink()
            raise Refused("the backup failed, so nothing was changed")
        rename(part, file)
        kept = sorted(self.home.backups.glob("*.dump"))
        for old in kept[:-3]:   # the newest three stay, however old they are
            if now.timestamp() - old.stat().st_mtime > KEEP_BACKUPS.total_seconds():
                old.unlink()
        return file

    def start(self, version: int) -> bool:
        """Put this version's containers in place of the running ones. True once it answers."""
        for i in range(ANSWERS_WITHIN // 2):
            try:
                # Again every 10 seconds: after Docker was cut off, `up` can say that all is well and start nothing.
                if i % 5 == 0:
                    self.compose(version, "start", "db")   # that can leave it stopped. This changes nothing if it runs.
                    if self.compose(version, "up", "-d", "--no-build", "--no-deps", *OURS).returncode:
                        return False
            except Refused as e:   # it took too long
                log.warning("%s", e)
                return False
            if self.version() == version:
                return True
            self._sleep(2)
        return False

    def swap(self, version: int, late: bool = False) -> bool:
        """True if the new version is in. Otherwise the old one is back, or, if neither answers, this
        raises NotNow and `finish` tries again soon."""
        state = self.home.state()
        old = state["current"]
        self.home.remember(swapping=version)   # if the PC goes off now, `finish` sorts it out
        if self.start(version):
            return self._done(version, old, late)
        return self._go_back(version, old)

    def finish(self) -> bool:
        """The PC or Docker went off in the middle of a swap. True if the new version is in now."""
        version = self.home.state()["swapping"]
        if version is None:
            return False
        if self._run("version").returncode:
            raise NotNow("Docker isn't running yet")
        log.info("finishing the swap to version %s", version)
        return self.swap(version, late=True)

    def _done(self, version: int, old: int, late: bool) -> bool:
        start = starter.Starter(self.home.path)
        start.use([version, *(v for v in start.versions() if v != version)][:2])   # the updater in it takes over
        self.home.remember(current=version, before=old, swapping=None)
        log.info("version %s is in", version)
        self.tell("assistant", version, "updated", **({"late": True} if late else {}))
        self._tidy()
        return True

    def _go_back(self, version: int, old: int) -> bool:
        log.warning("version %s doesn't answer, going back to %s", version, old)
        if not self.start(old):   # so it may not be the new version's fault
            log.error("version %s doesn't answer either. Trying again soon", old)
            raise NotNow("Docker may be stopping")
        self.home.remember(swapping=None, bad=sorted({*self.home.state()["bad"], version}))
        self.tell("assistant", version, "rolled_back")
        return False

    def _tidy(self) -> None:
        state = self.home.state()
        for folder in self.home.versions.iterdir():
            if folder.name not in map(str, (state["current"], state["before"], *starter.Starter(self.home.path).versions())):
                builds.clear(folder)
                if folder.name.isdigit():
                    self._run("image", "rm", f"active-home-assistant:{folder.name}")
