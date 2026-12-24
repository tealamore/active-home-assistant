"""Stands in for GitHub: repositories with a main branch, merged pull requests, test runs and builds."""
from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "github_pat_" + "a" * 30


def zipped(files: dict[str, bytes | str], top: str = "") -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        for name, content in files.items():
            z.writestr(top + name, content)
    return data.getvalue()


def sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Repo:
    def __init__(self):
        self.main: list[str] = []            # oldest first
        self.pulls: dict[str, dict] = {}     # by the commit it became
        self.code: dict[str, dict] = {}
        self.runs: list[dict] = []
        self.releases: dict[str, dict] = {}   # by tag

    def commit(self, by: str | None = "tealamore", base: str = "main", **code) -> str:
        """A commit on main, through a pull request that `by` merged. None is one pushed straight to it."""
        sha = hashlib.sha1(f"{id(self)}{len(self.main)}".encode()).hexdigest()
        self.main.append(sha)
        self.code[sha] = dict(code.get("code", {}))
        if by is not None:
            self.pulls[sha] = {"number": len(self.main), "by": by, "base": base}
        return sha


class FakeGitHub:
    def __init__(self):
        self.repos = {name: Repo() for name in ("active-home-assistant", "pc-watcher", "nudge-android")}
        self.asked: list[tuple[str, str | None]] = []   # path and Authorization
        self.status, self.short = 200, False
        world = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                world.asked.append((self.path, self.headers.get("Authorization")))
                status, body, more = world.answer(self.path, self.headers, self.server is world.files)
                self.send_response(status)
                for name, value in more.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body) + (5 if world.short and self.server is world.files else 0)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        # Downloads come from another server, as at GitHub.
        self.api, self.files = (ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2))
        for server in (self.api, self.files):
            threading.Thread(target=server.serve_forever, args=[0.05], daemon=True).start()
        self.url = f"http://127.0.0.1:{self.api.server_port}"

    def close(self):
        for server in (self.api, self.files):
            server.shutdown()
            server.server_close()

    def run(self, repo: str, workflow: str, number: int, commit: str, **more) -> None:
        self.repos[repo].runs.append({
            "id": number * 1000 + len(self.repos[repo].runs), "run_number": number, "head_sha": commit, "head_branch": "main",
            "event": "push", "conclusion": "success", "path": f".github/workflows/{workflow}",
            "head_repository": {"full_name": f"tealamore/{repo}"}, **more})

    def release(self, repo: str, tag: str, by: str, prerelease: bool, **files: bytes) -> None:
        self.repos[repo].releases[tag] = {"prerelease": prerelease, "by": by, "files": files}

    def build_app(self, number: int, sha: str, by="github-actions[bot]", prerelease=False, **about) -> None:
        self.run("nudge-android", "android.yml", number, sha)
        about = {"version": number, "commit": sha, "needs_contract": 1, **about}
        self.release("nudge-android", f"build-{number}", by, prerelease,
                     **{"nudge.apk": b"signed app", "build.json": json.dumps(about).encode()})

    def build_addon(self, number: int, commit: str, signed=True, by="github-actions[bot]", files={}, **manifest) -> None:
        """`files` and `manifest` are what its release has different from the merged code."""
        self.run("pc-watcher", "addon.yml", number, commit)
        merged = {"version": "1.0.0", "browser_specific_settings": {"gecko": {"id": "pc-watcher-tabs@tealamore"}}}
        code = {"manifest.json": json.dumps(merged), "background.js": "watch()", "options.html": "<p>"}
        self.repos["pc-watcher"].code[commit].update({
            **{f"addon/{name}": data for name, data in code.items()}, "addon/README.md": "no", "addon/.gitignore": "no",
            "addon/test/a.test.js": "no"})
        gecko = {"id": "pc-watcher-tabs@tealamore", "update_url": "https://home.example.ts.net:8443/updates/addon.json"}
        manifest = {"version": f"1.0.{number}", "browser_specific_settings": {"gecko": gecko}, **manifest}
        self.release("pc-watcher", f"addon-{number}", by, False, **{"pc-watcher-tabs.xpi": zipped(
            {**code, "manifest.json": json.dumps(manifest), **files, **({"META-INF/mozilla.rsa": b"x"} if signed else {})})})

    def answer(self, path: str, headers, files: bool) -> tuple[int, bytes, dict]:
        if files:
            repo, kind, name = path.strip("/").split("/")
            r = self.repos[repo]
            data = {"code": lambda: zipped(r.code[name], f"tealamore-{repo}-{name[:7]}/"),
                    "asset": lambda: self._assets(r)[int(name)][2]}[kind]()
            return 200, data, {}
        if headers.get("Authorization") != f"Bearer {KEY}":
            return 401, b"{}", {}
        if self.status != 200:
            return self.status, b"secret detail", {}
        m = re.match(r"/repos/tealamore/([\w-]+)(/[^?]*)", path)
        repo, rest = m[1], m[2]
        r = self.repos[repo]
        elsewhere = lambda kind, name: (302, b"", {"Location": f"http://127.0.0.1:{self.files.server_port}/{repo}/{kind}/{name}"})
        if m := re.fullmatch(r"/zipball/(\w+)", rest):
            if headers.get("Accept") != "application/vnd.github+json":
                return 415, b"{}", {}   # as GitHub does
            return elsewhere("code", m[1])
        if m := re.fullmatch(r"/releases/assets/(\d+)", rest):
            return elsewhere("asset", m[1])
        found = self._json(repo, r, rest)
        return (404, b"{}", {}) if found is None else (200, json.dumps(found).encode(), {})

    def _json(self, repo: str, r: Repo, rest: str):
        if m := re.fullmatch(r"/commits/(heads/main|\w+)", rest):
            sha = r.main[-1] if m[1] == "heads/main" else m[1]
            at = r.main.index(sha)
            return {"sha": sha, "parents": [{"sha": s} for s in (r.main[at - 1:at] if at else [])] + [{"sha": "f" * 40}]}
        if m := re.fullmatch(r"/commits/(\w+)/pulls", rest):
            p = r.pulls.get(m[1])
            return [{"number": p["number"], "merged_at": "2026-12-24T06:00:00Z",
                     "base": {"ref": p["base"], "repo": {"full_name": f"tealamore/{repo}"}}}] if p else []
        if m := re.fullmatch(r"/pulls/(\d+)", rest):
            p = next(p for p in r.pulls.values() if p["number"] == int(m[1]))
            return {"merged": True, "merged_by": {"login": p["by"]}}
        if m := re.fullmatch(r"/compare/(\w+)\.\.\.(heads/main|\w+)", rest):
            a, b = m[1], r.main[-1] if m[2] == "heads/main" else m[2]
            if a not in r.main or b not in r.main:
                return {"status": "diverged"}
            a, b = r.main.index(a), r.main.index(b)
            return {"status": "identical" if a == b else "ahead" if b > a else "behind"}
        if m := re.fullmatch(r"/actions/workflows/([\w.]+)/runs", rest):
            return {"workflow_runs": [run for run in r.runs if run["path"].endswith("/" + m[1])]}
        if rest == "/releases":
            return [{"tag_name": tag, "prerelease": release["prerelease"], "assets": [
                {"name": name, "id": i, "digest": sha256(data), "uploader": {"login": release["by"]}}
                for i, (of, name, data) in enumerate(self._assets(r)) if of == tag]} for tag, release in r.releases.items()]
        return None

    @staticmethod
    def _assets(r: Repo) -> list[tuple[str, str, bytes]]:
        return [(tag, name, data) for tag, release in r.releases.items() for name, data in release["files"].items()]
