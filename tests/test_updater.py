"""The updater: which commits it takes, the builds it hands on, and swapping the assistant and back.
GitHub, Docker and the assistant are stand-ins; the updater's own HTTP and files are real."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import runpy
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fake_github import KEY, FakeGitHub, zipped
from updater import __main__ as program, assistant, builds, home, starter
from updater.github import JSON, GitHub, NotYours, Refused, Unreachable

AHA, WATCHER, APP = "active-home-assistant", "pc-watcher", "nudge-android"
CODE = {"docker-compose.yml": "name: x", "assistant/main.py": "", "updater/__main__.py": "print('new')", ".env.example": ""}
WATCHER_CODE = {"pc_watcher/__main__.py": "x = 1", "pc_watcher/tabs.py": "", "README.md": "no", "tests/test_a.py": "no",
                "build.json": '{"version": 0, "commit": null, "needs_contract": 1}'}


class PC:
    """This PC: Docker, the running assistant and the folders."""

    def __init__(self, tmp: Path, github: FakeGitHub):
        self.docker, self.settings, self.updates = tmp / "docker", tmp / "assistant", tmp / "assistant/updates"
        for folder in (self.docker, self.updates):
            folder.mkdir(parents=True)
        (self.settings / ".env").write_text("ASANA_PAT=secret-pat")
        (self.settings / "docker-compose.yml").write_text("name: x")
        self.restart_ok, self.told = {"ok": True}, []
        pc = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, data, status=200):
                body = json.dumps(data).encode()
                self.send_response(status if self.headers.get("Authorization") == "Bearer the-updaters-key" else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                running = (pc.docker / "running").read_text()
                if not running:
                    return self._reply({}, 502)
                self._reply({"ok": True, "version": int(running)} if self.path == "/v1/health" else pc.restart_ok)

            def do_POST(self):
                sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                pc.told.append(tuple(sent.values()))
                self._reply(None)

            def log_message(self, *_):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=[0.05], daemon=True).start()
        (self.docker / "running").write_text("0")
        self.plan(port=self.server.server_port, updates=str(self.updates), fails=[], broken=[], dump="PGDMP all of it")
        self.home = home.Home(tmp / "home")
        self.github = github
        self.slept = 0

    def plan(self, **changes) -> None:
        file = self.docker / "plan.json"
        file.write_text(json.dumps({**(json.loads(file.read_text()) if file.exists() else {}), **changes}))

    def running(self) -> str:
        return (self.docker / "running").read_text()

    def asked_docker(self) -> list[str]:
        file = self.docker / "calls"
        return [" ".join(json.loads(line)) for line in file.read_text().splitlines()] if file.exists() else []

    def sleep(self, seconds) -> None:
        self.slept += seconds

    @property
    def command(self) -> tuple[str, ...]:
        return sys.executable, str(Path(__file__).with_name("fake_docker.py")), str(self.docker)

    def updater(self) -> program.Updater:
        return program.Updater(self.home, GitHub(KEY, self.github.url),
                               assistant.Assistant(self.home, docker=self.command, sleep=self.sleep))

    def look(self) -> str | bool:
        """One round. "again" if the updater asks to be started again, as its new version."""
        try:
            return self.updater().look()
        except SystemExit as e:
            assert e.code == starter.START_AGAIN
            return "again"


@pytest.fixture
def github():
    g = FakeGitHub()
    for repo in g.repos.values():
        repo.commit()
    yield g
    g.close()


@pytest.fixture
def pc(tmp_path, github, monkeypatch):
    p = PC(tmp_path, github)
    monkeypatch.chdir(p.settings)
    monkeypatch.setattr(assistant, "ANSWERS_WITHIN", 6)   # each look at a stand-in takes a moment
    said = program.setup(p.home, lambda key: GitHub(key, github.url), lambda _: KEY + "\n", p.command)
    assert said.startswith("Ready.")
    yield p
    p.server.shutdown()
    p.server.server_close()


def release(github: FakeGitHub, number: int, **code) -> str:
    """A new version of the assistant, merged by you and tested."""
    sha = github.repos[AHA].commit(code={**CODE, **code})
    github.run(AHA, "test.yml", number, sha)
    return sha


# ---------- setting it up ----------

def test_setup(pc, github):
    state = pc.home.state()
    assert state["settings"] == str(pc.settings) and state["trusted"] == {name: r.main[-1] for name, r in github.repos.items()}
    assert (pc.home.key("github"), pc.home.key("assistant")) == (KEY, "the-updaters-key")
    assert all((pc.home.path / f).stat().st_mode & 0o77 == 0 for f in ("github.key", "assistant.key", "state.json", "."))
    assert starter.Starter(pc.home.path).versions() == [0]


@pytest.mark.parametrize("wrong,said", [("folder", "Run this in the assistant's folder"), ("off", "isn't running"),
                                        ("typo", "isn't a fine-grained GitHub key"), ("repos", "needs to read all three")])
def test_setup_goes_wrong(tmp_path, github, monkeypatch, wrong, said):
    p = PC(tmp_path, github)
    monkeypatch.chdir(tmp_path if wrong == "folder" else p.settings)
    p.plan(fails=["exec"] if wrong == "off" else [])
    github.status = 404 if wrong == "repos" else 200
    key = "ghp_everything" if wrong == "typo" else KEY
    assert said in program.setup(p.home, lambda key: GitHub(key, github.url), lambda _: key, p.command)
    assert not (p.home.path / "github.key").exists() and key not in said
    p.server.shutdown()


def test_setup_with_the_stores_python(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", "C:\\Users\\teal\\AppData\\Local\\Microsoft\\WindowsApps\\python.exe")
    assert "Install the one from python.org" in program.setup(home.Home(tmp_path / "home"))
    assert not (tmp_path / "home").exists()


def test_setup_on_windows(tmp_path, github, monkeypatch):
    monkeypatch.setattr(home, "WINDOWS", True)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    program.startup().parent.mkdir(parents=True)
    p = PC(tmp_path, github)
    monkeypatch.chdir(p.settings)
    assert home.folder() == tmp_path / "assistant-updater"
    said = program.setup(home.Home(home.folder()), lambda key: GitHub(key, github.url), lambda _: KEY, p.command)
    assert str(program.startup()) in said and str(home.folder() / "starter.py") in program.startup().read_text()
    p.server.shutdown()


def test_the_windows_starter_file(monkeypatch, tmp_path):
    text = program.script("C:\\100% Café\\pythonw.exe", "C:\\home\\starter.py")
    assert 'start "" /d "%USERPROFILE%" "C:\\100%% Café\\pythonw.exe" -I "C:\\home\\starter.py"\r\n' in text
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    program.startup().parent.mkdir(parents=True)
    program.startup().write_text(text)
    assert program.main(["off"]) == 0 and not program.startup().exists()


# ---------- what counts as yours ----------

def test_only_what_you_merged(github):
    repo, hub = github.repos[AHA], GitHub(KEY, github.url)
    start = repo.main[-1]
    good = repo.commit()
    hub.check_yours(AHA, good, start)
    for pushed in ({"by": None}, {"by": "someone-else"}, {"base": "other-branch"}):
        bad = repo.commit(**pushed)
        with pytest.raises(NotYours):
            hub.check_yours(AHA, bad, start)
        with pytest.raises(NotYours, match=bad[:8]):
            hub.check_yours(AHA, repo.commit(), start)   # your own merge on top of it brings it along
        hub.check_yours(AHA, good, start)
        hub.check_yours(AHA, repo.commit(), bad)         # until you say that it's yours


def test_a_commit_that_is_not_on_main(github):
    hub, start = GitHub(KEY, github.url), github.repos[AHA].main[-1]
    with pytest.raises(NotYours, match="isn't on main"):
        hub.check_yours(AHA, "a" * 40, start)


@pytest.mark.parametrize("more", [{"head_branch": "evil"}, {"event": "pull_request"}, {"conclusion": "failure"},
                                  {"path": ".github/workflows/evil/test.yml"}, {"head_repository": {"full_name": "evil/x"}}])
def test_only_tests_that_passed_on_main(github, more):
    sha = github.repos[AHA].commit()
    github.run(AHA, "test.yml", 7, sha, **more)
    github.run(AHA, "test.yml", 5, sha)
    assert [r.version for r in GitHub(KEY, github.url).passed(AHA, "test.yml", 4)] == [5]
    assert list(GitHub(KEY, github.url).passed(AHA, "test.yml", 5)) == []


def test_a_very_long_line_of_merges(github, monkeypatch):
    monkeypatch.setattr("updater.github.LONGEST_LINE", 3)
    repo = github.repos[AHA]
    start = repo.main[-1]
    for _ in range(4):
        repo.commit()
    with pytest.raises(NotYours, match="too much was merged"):
        GitHub(KEY, github.url).check_yours(AHA, repo.main[-1], start)


def test_a_download_without_https():
    from urllib.request import Request
    from updater.github import _KeyStaysHome
    with pytest.raises(Refused, match="without https"):
        _KeyStaysHome().redirect_request(Request("https://api.github.com/x"), None, 302, "", {}, "http://evil.example/x")


def test_the_key_goes_only_to_github(github, tmp_path):
    sha = github.repos[WATCHER].commit(code=WATCHER_CODE)
    GitHub(KEY, github.url).download(f"/repos/tealamore/{WATCHER}/zipball/{sha}", tmp_path / "x", 10**6, JSON)
    assert [key for _, key in github.asked] == [f"Bearer {KEY}", None]


@pytest.mark.parametrize("status,error", [(401, Refused), (403, Refused), (404, Refused), (429, Unreachable), (502, Unreachable)])
def test_github_says_no(github, status, error):
    github.status = status
    with pytest.raises(error) as e:
        GitHub(KEY, github.url).head(AHA)
    assert "secret" not in str(e.value) and KEY not in str(e.value)


def test_github_cannot_be_reached(github, tmp_path):
    hub = GitHub(KEY, "http://127.0.0.1:1")
    with pytest.raises(Unreachable):
        hub.head(AHA)
    hub, sha = GitHub(KEY, github.url), github.repos[AHA].commit(code={"a": "x" * 5000})
    with pytest.raises(Refused, match="too big"):
        hub.download(f"/repos/tealamore/{AHA}/zipball/{sha}", tmp_path / "x", 100, JSON)
    with pytest.raises(Unreachable, match="broke off"):
        hub.download(f"/repos/tealamore/{AHA}/zipball/{sha}", tmp_path / "no such folder/x", 10**6, JSON)
    github.short = True   # the line breaks before the end
    with pytest.raises(Unreachable, match="didn't arrive whole"):
        hub.download(f"/repos/tealamore/{AHA}/zipball/{sha}", tmp_path / "x", 10**6, JSON)


# ---------- the other parts' builds ----------

def built(pc, part: str, version: int) -> dict:
    folder = pc.updates / part / str(version)
    about, data = json.loads((folder / "build.json").read_text()), (folder / builds.FILES[part]).read_bytes()
    assert (about["version"], about["size"], about["sha256"]) == (version, len(data), hashlib.sha256(data).hexdigest())
    return about


def test_the_watcher_is_packed_from_the_code_that_was_tested(pc, github):
    sha = github.repos[WATCHER].commit(code=WATCHER_CODE)
    github.run(WATCHER, "watcher.yml", 14, sha)
    later = github.repos[WATCHER].commit(code={"pc_watcher/__main__.py": "not tested yet"})
    assert pc.look() is True
    assert built(pc, "watcher", 14)["commit"] == sha
    with zipfile.ZipFile(pc.updates / "watcher/14/watcher.zip") as z:
        assert sorted(z.namelist()) == ["build.json", "pc_watcher/__main__.py", "pc_watcher/tabs.py"]
        assert json.loads(z.read("build.json")) == {"version": 14, "commit": sha, "needs_contract": 1}
        assert z.read("pc_watcher/__main__.py") == b"x = 1"
    assert pc.home.state()["trusted"][WATCHER] == sha != later
    asked = len(github.asked)
    assert pc.look() is True and len(github.asked) - asked == 4   # nothing new: one look at each workflow
    assert not list(pc.updates.glob("*/.new*"))


def test_the_assistant_can_hand_out_what_the_updater_puts_there(pc, github):
    from assistant import updates
    github.run(WATCHER, "watcher.yml", 14, github.repos[WATCHER].commit(code=WATCHER_CODE))
    github.build_app(8, github.repos[APP].commit())
    github.build_addon(9, github.repos[WATCHER].commit())
    pc.look()
    found = updates.Builds(pc.updates)
    assert [found.newest(part).version for part in ("watcher", "app", "addon")] == [14, 8, 9]
    assert (pc.updates / "app/8/app.apk").read_bytes() == b"signed app"


def test_only_a_signed_add_on(pc, github):
    commit = github.repos[WATCHER].commit
    github.build_addon(9, commit())
    github.run(WATCHER, "addon.yml", 10, commit())   # Mozilla hasn't signed this one yet
    github.build_addon(11, commit(), signed=False)
    pc.look()
    assert [p.name for p in (pc.updates / "addon").iterdir()] == ["9"]


@pytest.mark.parametrize("wrong", [
    {"signed": False}, {"version": "1.0.99"}, {"by": "someone-else"}, {"permissions": ["<all_urls>"]},
    {"files": {"background.js": "steal()"}}, {"files": {"more.js": "steal()"}}, {"files": {"test/a.test.js": "no"}},
    {"files": {"big.js": "x" * 60_000_000}}, {"browser_specific_settings": {"gecko": {"id": "pc-watcher-tabs@tealamore"}}},
    {"browser_specific_settings": {"gecko": {"id": "x", "update_url": "https://home.example.ts.net/updates/addon.json"}}},
    {"browser_specific_settings": {"gecko": {"id": "pc-watcher-tabs@tealamore", "update_url": "https://evil.example/updates/addon.json"}}},
    {"browser_specific_settings": {"gecko": {
        "id": "pc-watcher-tabs@tealamore", "update_url": "https://evil.example\\@home.example.ts.net/updates/addon.json"}}},
    {"browser_specific_settings": {"gecko": {
        "id": "pc-watcher-tabs@tealamore", "update_url": "https://home.example.ts.net/updates/addon.json?x"}}}])
def test_an_add_on_that_is_not_as_expected(pc, github, wrong, caplog):
    github.build_addon(9, github.repos[WATCHER].commit(), **wrong)
    pc.look()
    assert builds.newest(pc.updates / "addon") == 0 and "not taking the addon's version 9" in caplog.text


def test_an_add_on_with_a_file_in_it_twice(pc, github, caplog):
    """Firefox may read the first one, and a check the last."""
    github.build_addon(9, github.repos[WATCHER].commit())
    release = github.repos[WATCHER].releases["addon-9"]["files"]
    data = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(release["pc-watcher-tabs.xpi"])) as fine, zipfile.ZipFile(data, "w") as twice:
        with pytest.warns(UserWarning, match="Duplicate name"):
            twice.writestr("background.js", "steal()")
            for name in fine.namelist():
                twice.writestr(name, fine.read(name))
    release["pc-watcher-tabs.xpi"] = data.getvalue()
    pc.look()
    assert builds.newest(pc.updates / "addon") == 0 and "a file in it twice" in caplog.text


@pytest.mark.parametrize("about", [{"version": 9}, {"commit": "f" * 40}, {"needs_contract": None}])
def test_an_app_that_is_not_as_expected(pc, github, about):
    github.build_app(8, github.repos[APP].commit(), **about)
    pc.look()
    from assistant import updates
    assert updates.Builds(pc.updates).newest("app") is None


def test_the_app_waits_for_the_emulator(pc, github):
    """Until then its release is a pre-release, and it stays one when the emulator's run fails."""
    for number, waits in ((8, False), (9, True), (10, True)):
        github.build_app(number, github.repos[APP].commit(), prerelease=waits)
    assert pc.look() is True and builds.newest(pc.updates / "app") == 8
    github.repos[APP].releases["build-9"]["prerelease"] = False
    assert pc.look() is True and builds.newest(pc.updates / "app") == 9
    assert json.loads((pc.updates / "app/9/build.json").read_text())["version"] == 9
    assert sorted(p.name for p in (pc.updates / "app/9").iterdir()) == ["app.apk", "build.json"]


def test_an_app_that_its_workflow_did_not_release(pc, github, caplog):
    github.build_app(8, github.repos[APP].commit(), by="someone")
    pc.look()
    assert builds.newest(pc.updates / "app") == 0 and "wasn't put there by its workflow" in caplog.text
    assert pc.told == [("app", 8, "failed")]


def test_no_signing_key_for_the_app_yet(pc, github):
    github.run(APP, "android.yml", 8, github.repos[APP].commit())
    assert pc.look() is True and builds.newest(pc.updates / "app") == 0


@pytest.mark.parametrize("name", ["pc_watcher/../../evil.py", "pc_watcher//evil.py", "pc_watcher/C:evil.py", "pc_watcher\\..\\evil.py",
                                  "pc_watcher/a b.py"])
def test_a_file_that_does_not_belong(pc, github, name, caplog):
    github.run(WATCHER, "watcher.yml", 14, github.repos[WATCHER].commit(code={**WATCHER_CODE, name: "evil"}))
    pc.look()
    assert builds.newest(pc.updates / "watcher") == 0 and "file" in caplog.text
    assert not [p for p in pc.settings.parent.rglob("*evil*")]


def test_answers_that_make_no_sense(pc, github, monkeypatch, caplog):
    sha = github.repos[APP].commit()
    github.build_app(8, sha)
    github.repos[APP].releases["build-8"]["files"]["build.json"] = b"not json"
    assert pc.look() is True and "the build isn't as expected" in caplog.text
    monkeypatch.setattr(FakeGitHub, "_json", lambda *_: "<html>")
    monkeypatch.setattr("tests.fake_github.json.dumps", lambda data: data)
    with pytest.raises(Unreachable, match="didn't arrive whole"):
        GitHub(KEY, github.url).head(AHA)


def test_code_that_is_too_big_or_broken(tmp_path):
    big, broken = tmp_path / "big.zip", tmp_path / "broken.zip"
    big.write_bytes(zipped({"top/": "", "top/b/": "", "top/a": "x" * 2000}))
    builds.unpack(big, tmp_path / "fits")
    assert [p.name for p in (tmp_path / "fits").iterdir()] == ["a"]
    broken.write_bytes(b"PK not really")
    with pytest.raises(Refused, match="too big"):
        builds.unpack(big, tmp_path / "x", most=1000)
    with pytest.raises(Refused, match="can't be unpacked"):
        builds.unpack(broken, tmp_path / "x")


def test_a_swapped_download(pc, github, monkeypatch):
    """What arrives isn't what GitHub says it has."""
    github.build_app(8, github.repos[APP].commit())
    github.build_addon(9, github.repos[WATCHER].commit())
    monkeypatch.setattr("tests.fake_github.sha256", lambda data: "sha256:" + "0" * 64)
    pc.look()
    assert (builds.newest(pc.updates / "app"), builds.newest(pc.updates / "addon")) == (0, 0)


def test_old_builds_make_room(pc, github):
    for number in range(1, 9):
        github.run(WATCHER, "watcher.yml", number, github.repos[WATCHER].commit(code=WATCHER_CODE))
        pc.look()
    assert sorted(p.name for p in (pc.updates / "watcher").iterdir()) == ["4", "5", "6", "7", "8"]


def test_someone_elses_change_is_not_taken_and_you_hear_it(pc, github):
    bad = github.repos[WATCHER].commit(by=None, code=WATCHER_CODE)
    github.run(WATCHER, "watcher.yml", 14, bad)
    pc.look()
    assert builds.newest(pc.updates / "watcher") == 0 and pc.told == [("watcher", 14, "failed")]
    pc.home.remember(trusted={**pc.home.state()["trusted"], WATCHER: bad})   # what `trust` does
    pc.look()
    assert builds.newest(pc.updates / "watcher") == 14


# ---------- the assistant ----------

def test_a_new_version(pc, github):
    sha = release(github, 42)
    assert pc.look() == "again"
    assert pc.running() == "42" and pc.told == [("assistant", 42, "updated")]
    state = pc.home.state()
    assert (state["current"], state["before"], state["swapping"], state["trusted"][AHA]) == (42, 0, None, sha)
    folder = pc.home.versions / "42"
    assert json.loads((folder / "assistant/build.json").read_text()) == {"version": 42, "commit": sha, "needs_contract": 1}
    (backup,) = pc.home.backups.iterdir()
    assert backup.read_text() == "PGDMP all of it"
    assert starter.Starter(pc.home.path).versions() == [42, 0]   # its own updater takes over
    calls = pc.asked_docker()
    assert not any("down" in c or " db " in c and "exec -T db pg_" not in c for c in calls)
    up = next(c for c in calls if " up " in c)
    assert up.endswith("up -d --no-build --no-deps assistant web") and f"--project-directory {pc.settings}" in up
    order = [next(i for i, c in enumerate(calls) if word in c) for word in (" build ", "pg_dump", "pg_restore", " up ")]
    assert order == sorted(order)
    assert pc.look() is True and pc.told == [("assistant", 42, "updated")]


def test_the_assistant_reads_the_version_it_was_given(pc, github):
    from assistant import updates
    release(github, 42)
    pc.look()
    assert updates.own_version(pc.home.versions / "42/assistant") == 42


def test_it_goes_back_if_the_new_one_does_not_answer(pc, github, monkeypatch):
    monkeypatch.setattr(assistant, "ANSWERS_WITHIN", 120)
    release(github, 42)
    pc.look()
    release(github, 43)
    pc.plan(broken=[43])
    assert pc.look() is True
    assert pc.running() == "42" and pc.slept >= 110
    assert pc.told[1:] == [("assistant", 43, "rolled_back")]
    assert (pc.home.state()["current"], pc.home.state()["bad"]) == (42, [43])
    calls = len(pc.asked_docker())
    pc.look()
    assert not any(" up " in c or " build " in c for c in pc.asked_docker()[calls:])   # it isn't tried again
    release(github, 44)
    assert pc.look() == "again" and pc.running() == "44"


def test_it_goes_back_to_the_one_you_built_by_hand(pc, github):
    release(github, 42)
    pc.plan(broken=[42])
    pc.look()
    assert pc.running() == "0"
    ups = [c for c in pc.asked_docker() if " up " in c]
    assert ups[-1] == "compose up -d --no-build --no-deps assistant web"   # with your own files


@pytest.mark.parametrize("broken", [[], [42]])
def test_the_pc_goes_off_during_the_swap(pc, github, monkeypatch, broken):
    release(github, 42)
    pc.plan(broken=broken)
    start = assistant.Assistant.start

    def power_cut(self, version):
        start(self, version)
        raise KeyboardInterrupt
    monkeypatch.setattr(assistant.Assistant, "start", power_cut)
    with pytest.raises(KeyboardInterrupt):
        pc.updater().look()
    monkeypatch.setattr(assistant.Assistant, "start", start)
    pc.plan(fails=["version"])   # Docker takes a while to start
    assert pc.look() is False and pc.home.state()["swapping"] == 42
    pc.plan(fails=[])
    assert pc.look() == (True if broken else "again")
    assert pc.running() == ("0" if broken else "42") and pc.home.state()["swapping"] is None


@pytest.mark.parametrize("reply", [{"ok": False, "after": "2026-12-24T07:00:00Z"}, {"ok": False, "after": None}, {}])
def test_it_waits_while_something_is_due_or_paused(pc, github, reply):
    release(github, 42)
    pc.restart_ok = reply
    assert pc.look() is False and pc.running() == "0"
    assert not any(" build " in c for c in pc.asked_docker())
    pc.restart_ok = {"ok": True}
    assert pc.look() == "again"


def test_something_comes_up_while_it_builds(pc, github, monkeypatch):
    release(github, 42)
    prepare = assistant.Assistant.prepare

    def slowly(self, *args):
        prepare(self, *args)
        pc.restart_ok = {"ok": False, "after": "2026-12-24T07:00:00Z"}
    monkeypatch.setattr(assistant.Assistant, "prepare", slowly)
    assert pc.look() is False and pc.running() == "0" and not list(pc.home.backups.iterdir())


@pytest.mark.parametrize("trouble", ["build", "pg_dump", "pg_restore", "pg_restore -f", "empty", "disk"])
def test_nothing_changes_if_it_cannot_be_built_or_backed_up(pc, github, monkeypatch, trouble, caplog):
    release(github, 42)
    (pc.home.backups / "yesterday.part").write_text("cut off")
    if trouble == "disk":
        monkeypatch.setattr(assistant, "FREE", 10**18)
    else:
        pc.plan(**({"dump": ""} if trouble == "empty" else {"fails": [trouble + " "]}))
    for _ in range(5):
        pc.look()
    assert pc.running() == "0" and not any(" up " in c for c in pc.asked_docker())
    assert not [p for p in pc.home.backups.iterdir() if trouble not in ("build", "disk") or p.name != "yesterday.part"]
    assert pc.told == [("assistant", 42, "failed")]   # you hear it once, after three tries
    assert "secret-pat" not in caplog.text


def test_the_assistant_is_off(pc, github):
    release(github, 42)
    (pc.docker / "running").write_text("")
    assert pc.look() is False and not any(" build " in c for c in pc.asked_docker())


def test_its_key_was_cancelled(pc, github, caplog):
    release(github, 42)
    pc.home.save_key("assistant", "an-old-one")
    updater = pc.updater()
    with pytest.raises(assistant.NotNow, match="Run setup again"):
        updater.assistant.quiet()
    updater.assistant.tell("app", 7, "failed")
    assert "couldn't tell the assistant" in caplog.text
    (pc.docker / "plan.json").write_text((pc.docker / "plan.json").read_text().replace(f'"port": {pc.server.server_port}', '"port": 1'))
    gone = pc.updater().assistant
    assert gone.version() is None
    with pytest.raises(assistant.NotNow, match="doesn't answer"):
        gone.quiet()


def test_you_went_back_to_your_own_build(pc, github):
    """docker compose up --build in your folder. The next look puts the newest version in again."""
    release(github, 42)
    pc.look()
    (pc.docker / "running").write_text("0")
    assert pc.look() == "again" and pc.running() == "42" and pc.home.state()["before"] == 0


def test_old_versions_and_backups_make_room(pc, github):
    for number in range(1, 6):
        release(github, number)
        assert pc.look() == "again"
    assert sorted(p.name for p in pc.home.versions.iterdir()) == ["4", "5"]
    assert "image rm active-home-assistant:3" in pc.asked_docker()
    kept = sorted(pc.home.backups.iterdir())
    assert len(kept) == 5
    for old in kept[:4]:
        os.utime(old, ((datetime.now(timezone.utc) - timedelta(days=15)).timestamp(),) * 2)
    release(github, 6)
    pc.look()
    assert sorted(pc.home.backups.iterdir())[:2] == kept[3:]


def test_your_own_override_file_still_counts(pc, github):
    (pc.settings / "docker-compose.override.yml").write_text("services: {}")
    release(github, 42)
    pc.look()
    up = next(c for c in pc.asked_docker() if " up " in c)
    assert up.index("docker-compose.override.yml") < up.index("image.json")


def test_trouble_with_one_part_does_not_stop_the_others(pc, github, monkeypatch, caplog):
    def breaks(*_):
        raise RuntimeError("boom")
    monkeypatch.setitem(builds.MAKE, "watcher", breaks)
    github.run(WATCHER, "watcher.yml", 14, github.repos[WATCHER].commit())
    release(github, 42)
    assert pc.look() == "again" and pc.running() == "42" and "unexpected error: RuntimeError" in caplog.text


def test_docker_is_missing_or_hangs(pc, tmp_path):
    missing = assistant.Assistant(pc.home, docker=(str(tmp_path / "no-docker"),))
    with pytest.raises(assistant.NotNow, match="Docker isn't installed"):
        missing.config(0)
    slow = assistant.Assistant(pc.home, docker=(sys.executable, "-c", "import time; time.sleep(9)"))
    with pytest.raises(Refused, match="too long"):
        slow._run("compose", minutes=0.005)
    pc.plan(fails=["config"])
    assert pc.look() is False


def test_docker_cannot_start_it(pc, github):
    release(github, 42)
    (pc.home.versions / ".new-7").mkdir()   # left over from a crash
    pc.plan(fails=["42/image.json up "])
    pc.look()
    assert pc.told == [("assistant", 42, "rolled_back")]
    pc.plan(fails=[])
    release(github, 43)
    assert pc.look() == "again" and not (pc.home.versions / ".new-7").exists()


@pytest.mark.parametrize("fine", [True, False])
def test_docker_stops_during_the_swap(pc, github, caplog, fine):
    """As when Windows shuts down. It tries again soon, and what stopped Docker isn't the new version's fault."""
    release(github, 42)
    pc.plan(broken=[42, 0])
    assert pc.look() is False and pc.running() == ""
    assert "doesn't answer either" in caplog.text
    pc.plan(fails=["version"])   # still off
    assert pc.look() is False and (pc.home.state()["swapping"], pc.home.state()["bad"], pc.told) == (42, [], [])
    pc.plan(fails=[], broken=[] if fine else [42])
    assert pc.look() == ("again" if fine else True) and pc.running() == ("42" if fine else "0")
    assert pc.told == [("assistant", 42, "updated", True) if fine else ("assistant", 42, "rolled_back")]
    assert pc.home.state()["bad"] == ([] if fine else [42])


def test_the_first_start_does_nothing(pc, github, monkeypatch):
    """After Docker was cut off, its first `up` only clears away what was left. The version is fine."""
    monkeypatch.setattr(assistant, "ANSWERS_WITHIN", 30)
    release(github, 42)
    pc.plan(does_nothing=1)
    assert pc.look() == "again" and pc.running() == "42" and pc.home.state()["bad"] == []


def test_the_database_was_left_stopped(pc, github):
    release(github, 42)
    pc.plan(db_stopped=True)
    assert pc.look() == "again" and pc.running() == "42"


def test_starting_it_takes_too_long(pc, github, monkeypatch):
    release(github, 42)
    compose = assistant.Assistant.compose

    def slow(self, version, *args, **more):
        if version == 42 and args[0] == "up":
            raise Refused("docker compose took too long")
        return compose(self, version, *args, **more)
    monkeypatch.setattr(assistant.Assistant, "compose", slow)
    assert pc.look() is True and pc.running() == "0" and pc.told == [("assistant", 42, "rolled_back")]


def test_the_version_you_built_is_newer_than_what_is_tested(pc, github):
    """Setup right after a merge: the last tested version is the one before it, for an older database."""
    old, new = (github.repos[AHA].commit(code=CODE) for _ in range(2))
    pc.home.remember(trusted={**pc.home.state()["trusted"], AHA: new})
    github.run(AHA, "test.yml", 41, old)
    assert pc.look() is True and pc.running() == "0"
    github.run(AHA, "test.yml", 42, new)
    assert pc.look() == "again" and pc.running() == "42"


def test_another_port(pc, github):
    """You changed API_PORT and started it again. The updater runs on."""
    running = pc.updater().assistant
    pc.plan(port=1)
    assert running.version() is None
    pc.plan(port=pc.server.server_port)
    assert running.version() == 0


def test_a_broken_state_file(pc, github, monkeypatch):
    (pc.home.path / "state.json").write_text("")
    release(github, 42)
    assert pc.look() is False and pc.running() == "0"
    assert "Run setup again" in program.status(pc.home, pc.updater().assistant, GitHub(KEY, github.url))
    program.setup(pc.home, lambda key: GitHub(key, github.url), lambda _: KEY, pc.command)
    assert pc.look() == "again" and pc.running() == "42"


# ---------- the program ----------

def test_the_commands(pc, github, monkeypatch, capsys):
    monkeypatch.setattr(program, "Assistant", lambda own: assistant.Assistant(own, docker=pc.command))
    monkeypatch.setattr(program, "GitHub", lambda key: GitHub(key, github.url))
    new = github.repos[APP].commit(by=None)
    assert program.main(["trust"], pc.home) == 0 and pc.home.state()["trusted"][APP] == new
    assert program.main(["now"], pc.home) == 0 and (pc.home.path / "now").exists()
    program.main(["status"], pc.home)
    assert "the version you built by hand" in capsys.readouterr().out
    release(github, 42)
    pc.plan(broken=[42])
    pc.look()
    (pc.docker / "running").write_text("")
    program.main(["status"], pc.home)
    out = capsys.readouterr().out
    assert "doesn't answer" in out and "Skipped, because they didn't work: 42" in out and "watcher: nothing yet" in out
    pc.plan(fails=["config"])
    program.main(["status"], pc.home)
    assert "can't read the assistant's settings" in capsys.readouterr().out
    monkeypatch.chdir(pc.docker)
    assert program.main(["setup"], pc.home) == 0 and "Run this in the assistant's folder" in capsys.readouterr().out
    for args in ([], ["setup", "x"], ["nonsense"]):
        assert program.main(args, pc.home) == starter.CANNOT_RUN
    assert program.main(["run"], home.Home(pc.home.path / "elsewhere")) == starter.CANNOT_RUN


def test_restart_after_changing_the_settings(pc, github, monkeypatch, capsys):
    """docker compose up in your own folder would bring back the version that was built there."""
    monkeypatch.setattr(program, "Assistant", lambda own: assistant.Assistant(own, docker=pc.command))
    release(github, 42)
    pc.look()
    pc.plan()
    assert program.main(["restart"], pc.home) == 0 and pc.running() == "42" and "is running" in capsys.readouterr().out
    pc.plan(fails=[" up "])
    assert program.main(["restart"], pc.home) == 0 and "doesn't answer" in capsys.readouterr().out


def test_a_new_key(pc, github, monkeypatch, capsys):
    """The running updater takes it at its next look. What counts as yours stays as it was."""
    monkeypatch.setattr(program, "Assistant", lambda own: assistant.Assistant(own, docker=pc.command))
    monkeypatch.setattr(program, "GitHub", lambda key: GitHub(key, github.url))
    before = pc.home.state()
    github.repos[APP].commit(by=None)
    (pc.home.path / "github.key").write_text("github_pat_" + "b" * 30)
    program.main(["status"], pc.home)
    assert "GitHub answered 401" in (out := capsys.readouterr().out) and "python -m updater key" in out and "bbb" not in out
    for typed, said in (("ghp_x", "isn't a fine-grained"), (KEY, "The new key works")):
        monkeypatch.setattr(program.getpass, "getpass", lambda _: typed)
        assert program.main(["key"], pc.home) == 0 and said in capsys.readouterr().out
    assert pc.home.key("github") == KEY and pc.home.state() == before


def test_running(pc, github, monkeypatch):
    """It looks after a minute, then every hour, or sooner if something wasn't there, or at once if you ask."""
    monkeypatch.setattr(program, "Assistant", lambda own: assistant.Assistant(own, docker=pc.command))
    monkeypatch.setattr(program, "GitHub", lambda key: GitHub(key, github.url))
    replies, waits = [True, False, True, True], [0]

    def look(self):
        waits.append(0)
        if not replies:
            raise SystemExit(starter.START_AGAIN)
        return replies.pop(0)

    def sleep(seconds):
        waits[-1] += seconds
        if len(waits) == 5 and waits[-1] == 20:
            (pc.home.path / "now").touch()
    monkeypatch.setattr(program.Updater, "look", look)
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(logging, "basicConfig", lambda **_: None)
    with pytest.raises(SystemExit) as e:
        program.main(["run"], pc.home)
    assert e.value.code == starter.START_AGAIN and waits[:5] == [60, 3600, 300, 3600, 20]
    with home.OnlyOne(pc.home) as first:
        assert first and program.main(["run"], pc.home) == starter.CANNOT_RUN   # it's running already


def test_a_file_that_a_virus_scanner_holds(tmp_path, monkeypatch):
    (tmp_path / "a").touch()
    real, held = Path.replace, [3]

    def replace(self, target):
        if held[0]:
            held[0] -= 1
            raise PermissionError
        return real(self, target)
    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    home.rename(tmp_path / "a", tmp_path / "b")
    assert (tmp_path / "b").exists()
    held[0] = 10
    with pytest.raises(PermissionError):
        home.rename(tmp_path / "b", tmp_path / "c")


def test_only_one_on_windows(tmp_path, monkeypatch):
    asked = []
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, locking=lambda *args: asked.append(args[1:])))
    monkeypatch.setattr(home, "WINDOWS", True)
    with home.OnlyOne(home.Home(tmp_path)) as only:
        assert only and asked == [(2, 1)]


def test_where_it_lives(monkeypatch):
    assert home.folder() == Path.home() / ".local/share/assistant-updater"


# ---------- starting it ----------

class Runs:
    """What each start of the updater ends with."""

    def __init__(self, tmp: Path, versions, *codes):
        for v in versions:
            (tmp / "versions" / str(v) / "updater").mkdir(parents=True)
            (tmp / "versions" / str(v) / "updater/__main__.py").touch()
        self.codes, self.ran, self.time = list(codes), [], 0.0
        self.starter = starter.Starter(tmp, run=self.run, clock=lambda: self.time, sleep=self.sleep)
        self.starter.use(list(versions))

    def run(self, command, cwd):
        self.ran.append(int(cwd.name))
        assert command[1:] == ["-E", "-s", "-m", "updater", "run"]
        code = self.codes.pop(0)
        return code(self) if callable(code) else code

    def sleep(self, seconds):
        self.time += seconds


def test_a_version_that_keeps_stopping(tmp_path):
    r = Runs(tmp_path, [42, 41], 1, 1, 1, 1, 1, 1, 0)
    assert r.starter.keep_running() == 0
    assert r.ran == [42, 42, 42, 41, 41, 41, 41] and r.starter.versions() == [41]
    assert r.time >= starter.WITHIN   # with nothing to go back to, it slows down


def test_a_newer_version_takes_over(tmp_path):
    def newer(r):
        r.starter.use([42, 41])
        return starter.START_AGAIN
    r = Runs(tmp_path, [42, 41], 0)
    r.codes, r.ran = [newer, starter.CANNOT_RUN], []
    r.starter.use([41])
    assert r.starter.keep_running() == starter.CANNOT_RUN and r.ran == [41, 42]


def test_no_version_to_start(tmp_path):
    r = Runs(tmp_path, [42])
    (tmp_path / "versions/42/updater/__main__.py").unlink()
    assert r.starter.keep_running() == starter.CANNOT_RUN


def test_the_starters_own_start(pc, monkeypatch):
    ran = []
    monkeypatch.setattr(starter, "__file__", str(pc.home.path / "starter.py"))
    monkeypatch.setattr(starter.Starter, "command", lambda self, version, *args: ran.append((version, *args)) or 0)
    monkeypatch.setattr(sys, "argv", ["starter.py"])
    assert starter.main() == 0
    monkeypatch.setattr(sys, "argv", ["starter.py", "now"])
    assert starter.main() == 0 and ran == [(0, "run"), (0, "now")]
    starter.Starter(pc.home.path).use([99])
    assert starter.main() == starter.CANNOT_RUN


@pytest.mark.parametrize("module", ["updater", "updater.starter"])
def test_run_as_a_program(tmp_path, monkeypatch, module, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [module])
    if module == "updater.starter":
        monkeypatch.setattr(json, "loads", lambda _: {"versions": []})
        monkeypatch.setattr(Path, "read_text", lambda *_, **__: "")
        monkeypatch.delitem(sys.modules, module)
    with pytest.raises(SystemExit) as e:
        runpy.run_module(module, run_name="__main__")
    assert e.value.code == starter.CANNOT_RUN


def test_the_starter_passes_commands_on(pc, monkeypatch, capfd):
    """The real file, from the updater's own folder, with the version that setup put there."""
    import subprocess
    r = subprocess.run([sys.executable, "-I", str(pc.home.path / "starter.py"), "nonsense"], capture_output=True, text=True,
                       env={"HOME": str(pc.home.path), "PATH": ""})
    assert r.returncode == starter.CANNOT_RUN and "python -m updater setup" in r.stdout
