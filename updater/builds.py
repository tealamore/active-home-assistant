"""New builds of the watcher, the add-on and the app, put where the assistant hands them out from.

    updates/watcher/42/watcher.zip, build.json   made here, from the code of the commit that was tested
    updates/app/42/app.apk, build.json           made and signed by that commit's own test run
    updates/addon/42/addon.xpi, build.json       signed by Mozilla, and kept with that build's release
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from .github import OWNER, GitHub, Refused, Run
from .home import rename

MB = 1024 * 1024
KEEP = 5            # of each part, so that a slow device can still fetch the one it asked about
ADDON_ID = "pc-watcher-tabs@tealamore"
FILES = {"watcher": "watcher.zip", "app": "app.apk", "addon": "addon.xpi"}
WATCHER_FILE = re.compile(r"pc_watcher/(\w+/)*\w+\.\w+", re.ASCII)   # pc_watcher/tabs.py, and not ../tabs.py


def clear(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)


def unpack(file: Path, folder: Path, most: int = 50 * MB) -> None:
    """Unpack GitHub's zip of a commit, without the folder that everything in it is in."""
    try:
        with zipfile.ZipFile(file) as package:
            if len(package.infolist()) > 5000 or sum(entry.file_size for entry in package.infolist()) > most:
                raise Refused("the code is far too big")
            for entry in package.infolist():
                parts = entry.filename.split("/")[1:]
                if entry.is_dir() or not parts:
                    continue
                # A link is saved as a file with its target in it, so nothing can lead out of the folder.
                if any(part in ("", ".", "..") or re.search(r'[\\:*?"<>|]', part) for part in parts):
                    raise Refused("the code has a file name that can't be used")
                target = folder.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(package.read(entry))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zipfile.zlib.error):
        raise Refused("the code can't be unpacked") from None


def fetch_code(github: GitHub, run: Run, folder: Path) -> None:
    """The files of exactly this commit."""
    folder.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as temporary:
        file = Path(temporary) / "code.zip"
        github.download(f"/repos/{OWNER}/{run.repo}/zipball/{run.commit}", file, 50 * MB)
        unpack(file, folder)


# Each of these makes the file and returns which contract it needs, or None if there's nothing yet.

def watcher(github: GitHub, run: Run, file: Path) -> int | None:
    code = file.parent / "code"
    fetch_code(github, run, code)
    needs = json.loads((code / "build.json").read_text("utf-8"))["needs_contract"]
    about = {"version": run.version, "commit": run.commit, "needs_contract": needs}
    names = sorted(p.relative_to(code).as_posix() for p in (code / "pc_watcher").rglob("*") if p.is_file())
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as package:
        # A fixed date, so that the same code always gives the same file.
        for name, data in (("build.json", json.dumps(about).encode()), *((n, (code / n).read_bytes()) for n in names)):
            if name != "build.json" and not WATCHER_FILE.fullmatch(name):
                raise Refused(f"the watcher has a file that its updates can't carry: {name}")
            package.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), data, zipfile.ZIP_DEFLATED)
    clear(code)
    return needs


def app(github: GitHub, run: Run, file: Path) -> int | None:
    found = github.get(f"/repos/{OWNER}/{run.repo}/actions/runs/{run.id}/artifacts", name="nudge")["artifacts"]
    signed = [a for a in found if a["name"] == "nudge" and not a["expired"]]
    if not signed:
        return None   # there's no signing key yet
    package = file.with_suffix(".zip")
    sha256 = github.download(f"/repos/{OWNER}/{run.repo}/actions/artifacts/{signed[0]['id']}/zip", package, 200 * MB)
    if signed[0].get("digest") != f"sha256:{sha256}":
        raise Refused("the app isn't the file that its test run made")
    with zipfile.ZipFile(package) as z:
        about = json.loads(z.read("build.json"))
        with z.open("nudge.apk") as apk, file.open("wb") as f:
            shutil.copyfileobj(apk, f)
    package.unlink()
    if (about["version"], about["commit"]) != (run.version, run.commit):
        raise Refused("the app says that it's another version")
    return about["needs_contract"]


def addon(github: GitHub, run: Run, file: Path) -> int | None:
    releases = github.get(f"/repos/{OWNER}/{run.repo}/releases", per_page=30)
    release = next((r for r in releases if r["tag_name"] == f"addon-{run.version}"), None)
    signed = [a for a in release["assets"] if a["name"] == "pc-watcher-tabs.xpi"] if release else []
    if not signed:
        return None   # Mozilla can take a day
    if signed[0]["uploader"]["login"] != "github-actions[bot]":
        raise Refused("the signed add-on wasn't put there by its workflow")
    sha256 = github.download(f"/repos/{OWNER}/{run.repo}/releases/assets/{signed[0]['id']}", file, 20 * MB)
    if signed[0].get("digest") != f"sha256:{sha256}":
        raise Refused("the add-on isn't the file that GitHub has")
    with zipfile.ZipFile(file) as z:
        manifest = json.loads(z.read("manifest.json"))
        is_signed = any(name.startswith("META-INF/") for name in z.namelist())
    if (manifest["version"], manifest["browser_specific_settings"]["gecko"]["id"], is_signed) != (
            f"1.0.{run.version}", ADDON_ID, True):
        raise Refused("the add-on says that it's another version, or isn't signed")
    return 1


MAKE = {"watcher": watcher, "app": app, "addon": addon}


def newest(folder: Path) -> int:
    """The newest version that's there already, or 0."""
    return max((int(p.name) for p in folder.glob("[1-9]*") if p.name.isascii() and p.name.isdigit()), default=0)


def put(github: GitHub, part: str, run: Run, updates: Path) -> bool:
    """Make this build and put it in place, whole or not at all. False if there's nothing to take yet."""
    new = updates / part / f".new-{run.version}"
    clear(new)
    new.mkdir(parents=True)
    try:
        file = new / FILES[part]
        try:
            needs = MAKE[part](github, run, file)
        except (KeyError, TypeError, ValueError, zipfile.BadZipFile) as e:
            raise Refused(f"the build isn't as expected ({type(e).__name__})") from None
        if needs is None:
            return False
        about = {"version": run.version, "commit": run.commit, "needs_contract": needs, "size": file.stat().st_size,
                 "sha256": hashlib.sha256(file.read_bytes()).hexdigest()}
        (new / "build.json").write_text(json.dumps(about), "utf-8")
        rename(new, updates / part / str(run.version))
    finally:
        clear(new)
    for old in sorted((int(p.name) for p in (updates / part).glob("[1-9]*") if p.name.isdigit()), reverse=True)[KEEP:]:
        clear(updates / part / str(old))
    return True
