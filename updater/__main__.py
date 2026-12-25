"""Usage, in the assistant's folder:

    python -m updater setup     asks for the GitHub key, and starts the updater when you sign in
    python -m updater status    what's installed, and what's waiting
    python -m updater now       looks for updates right away
    python -m updater restart   starts the assistant again, after you changed .env
    python -m updater trust     counts everything on main now as yours, if something else held it up
    python -m updater key       asks for a new GitHub key, when the old one has expired
    python -m updater off       no longer starts it when you sign in
"""
from __future__ import annotations

import getpass
import logging
import logging.handlers
import os
import re
import shutil
import sys
import time
from pathlib import Path

from . import builds, home, starter
from .assistant import Assistant, NotNow
from .github import GitHub, NotYours, Refused, Unreachable
from .home import Home, OnlyOne

log = logging.getLogger("updater")

ROOT = Path(__file__).resolve().parent.parent
# Which repository each part is in, and the workflow whose run number is its version.
PARTS = {"assistant": ("active-home-assistant", "test.yml"), "watcher": ("pc-watcher", "watcher.yml"),
         "addon": ("pc-watcher", "addon.yml"), "app": ("nudge-android", "android.yml")}
FIRST, HOURLY, SOONER = 60, 3600, 300   # seconds to wait: after a start, usually, and when something wasn't there
TRIES = 3                               # builds of one version, before it's skipped


class Updater:
    def __init__(self, own: Home, github: GitHub, assistant: Assistant):
        self.home, self.github, self.assistant = own, github, assistant

    def look(self) -> bool:
        """Look for everything once. False if something couldn't be reached, so that it's worth trying soon."""
        fine = True
        for step in (self.finish, *(lambda part=part: self.fetch(part) for part in builds.FILES), self.update):
            try:
                step()
            except (Unreachable, NotNow) as e:
                log.info("later: %s", e)
                fine = False
            except Refused as e:
                log.warning("%s", e)
            except Exception as e:   # one part's trouble is no reason to skip the others
                log.exception("unexpected error: %s", type(e).__name__)
        return fine

    def finish(self) -> None:
        if self.assistant.finish():
            raise SystemExit(starter.START_AGAIN)

    def _newer(self, part: str, have: int):
        """Runs newer than that which are yours, newest first."""
        repo, workflow = PARTS[part]
        for run in self.github.passed(repo, workflow, have):
            state = self.home.state()
            try:
                self.github.check_yours(repo, run.commit, state["trusted"][repo])
            except NotYours as e:
                log.warning("not taking the %s's version %s: %s", part, run.version, e)
                self.assistant.tell(part, run.version, "failed")
                continue
            yield run

    def fetch(self, part: str) -> None:
        """Put the newest build of this part where the assistant hands it out."""
        updates = self.assistant.updates_folder()
        for run in self._newer(part, builds.newest(updates / part)):
            try:
                here = builds.put(self.github, part, run, updates, self.assistant.hosts())
            except Refused as e:
                log.warning("not taking the %s's version %s: %s", part, run.version, e)
                self.assistant.tell(part, run.version, "failed")
                continue
            if here:
                log.info("the %s's version %s is here", part, run.version)
                self._trust(run)
                return

    def _trust(self, run) -> None:
        # Only forward: an add-on's newest build can be of an older commit than the watcher's.
        trusted = self.home.state()["trusted"]
        if self.github.is_newer(run.repo, run.commit, trusted[run.repo]):
            self.home.remember(trusted={**trusted, run.repo: run.commit})

    def update(self) -> None:
        """Update the assistant, if there's something newer and nothing is in the way."""
        have, state = self.assistant.version(), self.home.state()
        if have is None:
            raise NotNow("the assistant doesn't answer")
        if have != state["current"]:   # you built or started another one by hand
            state["current"] = have if (self.home.versions / str(have) / "docker-compose.yml").is_file() else 0
            self.home.remember(current=state["current"])
        # Not one from before the last known commit: the one you built by hand can be newer than what's tested.
        run = next((run for run in self._newer("assistant", have) if run.version not in state["bad"]
                    and not self.github.is_newer(run.repo, state["trusted"][run.repo], run.commit)), None)
        if run is None:
            return
        self.assistant.quiet()
        try:
            if not self.assistant.room():
                raise Refused("there's too little room on the disk for an update")
            self.assistant.prepare(self.github, run)
            self.assistant.quiet()   # building takes minutes, so something can be due by now
            self.assistant.back_up(run.version)
        except Refused:
            self._failed(run.version)
            raise
        if self.assistant.swap(run.version):
            self._trust(run)
            raise SystemExit(starter.START_AGAIN)   # this updater came with the version before

    def _failed(self, version: int) -> None:
        tries = {str(version): self.home.state()["tries"].get(str(version), 0) + 1}
        self.home.remember(tries=tries)
        if tries[str(version)] >= TRIES:
            self.home.remember(bad=sorted({*self.home.state()["bad"], version}))
            self.assistant.tell("assistant", version, "failed")


def run(own: Home, updater) -> None:
    wait = FIRST
    while True:
        now = own.path / "now"
        for _ in range(wait // 5):
            if now.exists():
                break
            time.sleep(5)
        now.unlink(missing_ok=True)
        wait = HOURLY if updater().look() else SOONER


# ---------- setting it up ----------

def new_key(own: Home, github, ask) -> dict[str, str]:
    """Ask for the GitHub key and save it if it works. Returns each repository's newest commit."""
    key = ask("Paste the GitHub key (it doesn't show), and press Enter: ").strip()
    if not re.fullmatch(r"github_pat_\w{20,}", key, re.ASCII):
        raise Refused("That isn't a fine-grained GitHub key. docs/updater.md says how to make one.")
    try:
        heads = {repo: github(key).head(repo) for repo, _ in PARTS.values()}
    except (Refused, Unreachable) as e:
        raise Refused(f"{e}. The key needs to read all three repositories. docs/updater.md says how to make it.") from None
    own.save_key("github", key)
    return heads


def setup(own: Home, github=GitHub, ask=getpass.getpass, docker=("docker",)) -> str:
    settings = Path.cwd()
    if "WindowsApps" in sys.executable:   # Windows keeps what it saves where Docker and the sign-in don't look
        return "This Python is the Microsoft Store's, which can't do this. Install the one from python.org and try again."
    if not (settings / ".env").is_file() or not (settings / "docker-compose.yml").is_file():
        return "Run this in the assistant's folder, the one with your .env in it."
    own.make()
    own.remember(settings=str(settings))
    assistant = Assistant(own, docker=docker)
    made = assistant.compose(0, "exec", "-T", "assistant", "python", "-m", "assistant.keys", "new", "updater")
    if made.returncode:
        return "The assistant isn't running. Start it with docker compose up -d --build, and try again."
    own.save_key("assistant", made.stdout.decode().split()[-1])
    try:
        own.remember(trusted=new_key(own, github, ask))
    except Refused as e:
        return str(e)
    first = own.versions / "0"
    shutil.rmtree(first, ignore_errors=True)
    shutil.copytree(ROOT / "updater", first / "updater", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(ROOT / "updater" / "starter.py", own.path / "starter.py")
    starter.Starter(own.path).use([0])
    if not home.WINDOWS:
        return f"Ready. Have this started when you sign in: {sys.executable} {own.path / 'starter.py'}"
    startup().write_text(script(Path(sys.executable).with_name("pythonw.exe"), own.path / "starter.py"), encoding="utf-8", newline="")
    return f"Ready. It starts when you sign in. To start it now, open {startup()}"


def startup() -> Path:
    return Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup" / "assistant-updater.cmd"


def script(python: Path | str, file: Path | str) -> str:
    # In a .cmd file, % starts a variable unless it's doubled. chcp lets it read accents in a path.
    python, file = (str(path).replace("%", "%%") for path in (python, file))
    return ('@echo off\r\n"%SystemRoot%\\System32\\chcp.com" 65001 >nul\r\n'
            f'start "" /d "%USERPROFILE%" "{python}" -I "{file}"\r\n')


def status(own: Home, assistant: Assistant, github: GitHub) -> str:
    try:
        running = assistant.version()
        lines = ["The assistant " + ("doesn't answer." if running is None else f"runs version {running}."
                                     if running else "runs the version you built by hand.")]
        lines += [f"{part}: {builds.newest(assistant.updates_folder() / part) or 'nothing yet'}" for part in builds.FILES]
    except NotNow as e:
        lines = [f"{e}."]
    try:
        github.head(PARTS["assistant"][0])
    except (Refused, Unreachable) as e:
        lines.append(f"{e}. If the key has expired, make a new one and run python -m updater key.")
    if bad := own.state()["bad"]:
        lines.append(f"Skipped, because they didn't work: {', '.join(map(str, bad))}")
    return "\n".join(lines)


def main(args: list[str], own: Home | None = None) -> int:
    own = own or Home(home.folder())
    if args == ["setup"]:
        print(setup(own))
        return 0
    if args == ["off"]:
        startup().unlink(missing_ok=True)
        print("The updater won't start by itself any more.")
        return 0
    if not (own.path / "github.key").is_file() or args not in (["run"], ["now"], ["status"], ["restart"], ["trust"], ["key"]):
        print(__doc__ if args else "Run setup first.\n\n" + __doc__)
        return starter.CANNOT_RUN
    assistant = Assistant(own)
    github = GitHub(own.key("github"))
    if args == ["now"]:
        (own.path / "now").touch()
        print("It looks within a few seconds. What it does is in", own.path / "updater.log")
    elif args == ["status"]:
        print(status(own, assistant, github))
    elif args == ["restart"]:
        answers = assistant.start(own.state()["current"])
        print("The assistant is running." if answers else "The assistant doesn't answer. See docker compose logs assistant.")
    elif args == ["trust"]:
        own.remember(trusted={repo: github.head(repo) for repo, _ in PARTS.values()})
        print("Everything that's on main now counts as yours.")
    elif args == ["key"]:
        try:
            new_key(own, GitHub, getpass.getpass)
            print("The new key works, and the updater uses it from now on.")
        except Refused as e:
            print(e)
    else:
        with OnlyOne(own) as only:
            if not only:
                return starter.CANNOT_RUN
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=[
                logging.handlers.RotatingFileHandler(own.path / "updater.log", maxBytes=200_000, backupCount=1, encoding="utf-8")])
            run(own, lambda: Updater(own, GitHub(own.key("github")), assistant))   # the key can be a new one
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
