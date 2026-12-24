"""What GitHub says about your repositories, and which commits count as yours.

A version is safe to install if the tests passed on that very commit on main, and if everything that
came onto main since the version before did so through a pull request that you merged.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

OWNER = "tealamore"
API = "https://api.github.com"
LONGEST_LINE = 300                  # merges to look through since the last version
BROKEN = (OSError, http.client.HTTPException)   # what a bad connection ends in
LARGEST_ANSWER = 10 * 1024 * 1024
JSON = "application/vnd.github+json"
MAIN = "heads/main"                 # and not a tag of that name


class Unreachable(Exception):
    """No answer, or not now. Trying again later may work."""


class Refused(Exception):
    """GitHub, or a check here, says no. Never contains the key."""


class NotYours(Refused):
    """A commit on main that didn't come from a pull request that you merged."""


@dataclass(frozen=True)
class Run:
    """The tests of one commit on main, passed. The run's number is the version."""
    repo: str
    version: int
    commit: str


class _KeyStaysHome(urllib.request.HTTPRedirectHandler):
    """Downloads move to another server. The key is an unredirected header, so it doesn't go along."""

    def redirect_request(self, request, file, code, message, headers, url):
        if urlsplit(url).scheme != "https" and urlsplit(request.full_url).scheme == "https":
            raise Refused("GitHub's answer points to an address without https")
        return super().redirect_request(request, file, code, message, headers, url)


class GitHub:
    def __init__(self, key: str, api: str = API):
        self._key, self._api = key, api
        self._opener = urllib.request.build_opener(_KeyStaysHome)

    def _open(self, path: str, accept: str):
        request = urllib.request.Request(self._api + path, headers={
            "Accept": accept, "User-Agent": "assistant-updater", "X-GitHub-Api-Version": "2022-11-28"})
        request.add_unredirected_header("Authorization", f"Bearer {self._key}")
        try:
            return self._opener.open(request, timeout=60)
        except urllib.error.HTTPError as e:
            busy = e.code == 429 or e.code >= 500 or (e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0")
            raise (Unreachable if busy else Refused)(f"GitHub answered {e.code} for {path.partition('?')[0]}") from None
        except BROKEN as e:
            raise Unreachable(f"GitHub can't be reached ({type(e).__name__})") from None

    def get(self, path: str, **query):
        try:
            with self._open(path + (f"?{urlencode(query)}" if query else ""), JSON) as r:
                return json.loads(r.read(LARGEST_ANSWER))
        except (*BROKEN, ValueError) as e:
            raise Unreachable(f"GitHub's answer didn't arrive whole ({type(e).__name__})") from None

    def download(self, path: str, file: Path, most: int, accept: str = "application/octet-stream") -> str:
        """Save it and return its SHA-256."""
        found, size = hashlib.sha256(), 0
        try:
            with self._open(path, accept) as r, file.open("wb") as f:
                while piece := r.read(1024 * 1024):
                    size += len(piece)
                    if size > most:
                        raise Refused(f"{path} is far too big")
                    found.update(piece)
                    f.write(piece)
                if size != int(r.headers.get("Content-Length") or size):
                    raise Unreachable("a download didn't arrive whole")
        except BROKEN as e:
            raise Unreachable(f"a download broke off ({type(e).__name__})") from None
        return found.hexdigest()

    # ---------- which commits ----------

    def head(self, repo: str) -> str:
        return self.get(f"/repos/{OWNER}/{repo}/commits/{MAIN}")["sha"]

    def passed(self, repo: str, workflow: str, above: int) -> Iterator[Run]:
        """The runs on main that passed, newest first."""
        path = f".github/workflows/{workflow}"
        found = self.get(f"/repos/{OWNER}/{repo}/actions/workflows/{workflow}/runs", branch="main", status="success",
                         per_page=20)["workflow_runs"]
        for run in sorted(found, key=lambda run: run["run_number"], reverse=True):
            if (run["run_number"] > above and run["head_branch"] == "main" and run["event"] in ("push", "workflow_dispatch")
                    and run["conclusion"] == "success" and run["path"] == path
                    and run["head_repository"]["full_name"] == f"{OWNER}/{repo}"):
                yield Run(repo, run["run_number"], run["head_sha"])

    def is_newer(self, repo: str, commit: str, than: str) -> bool:
        return self.get(f"/repos/{OWNER}/{repo}/compare/{than}...{commit}")["status"] == "ahead"

    def check_yours(self, repo: str, commit: str, trusted: str) -> None:
        """Raises NotYours unless you merged everything on main from `trusted` up to this commit."""
        since = self.get(f"/repos/{OWNER}/{repo}/compare/{trusted}...{commit}")["status"]
        if since in ("identical", "behind"):
            return
        if since != "ahead" or self.get(f"/repos/{OWNER}/{repo}/compare/{commit}...{MAIN}")["status"] not in ("identical", "ahead"):
            raise NotYours(f"{commit[:8]} isn't on main any more")
        at = commit
        for _ in range(LONGEST_LINE):
            if at == trusted:
                return
            if not self._you_merged(repo, at):
                raise NotYours(f"{at[:8]} didn't come from a pull request that you merged")
            # The first parent is what main was before. The others are the pull request's own commits.
            at = self.get(f"/repos/{OWNER}/{repo}/commits/{at}")["parents"][0]["sha"]
        raise NotYours(f"too much was merged since {trusted[:8]}")

    def _you_merged(self, repo: str, commit: str) -> bool:
        for found in self.get(f"/repos/{OWNER}/{repo}/commits/{commit}/pulls"):
            if found["merged_at"] and found["base"]["ref"] == "main" and found["base"]["repo"]["full_name"] == f"{OWNER}/{repo}":
                pull = self.get(f"/repos/{OWNER}/{repo}/pulls/{int(found['number'])}")
                if pull["merged"] and pull["merged_by"]["login"] == OWNER:
                    return True
        return False
