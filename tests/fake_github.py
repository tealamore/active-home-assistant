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
    with zipfile.ZipFile(data, "w") as z:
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
        self.artifacts: dict[int, bytes] = {}
        self.assets: dict[str, dict] = {}

    def commit(self, by: str | None = "tealamore", base: str = "main", **code) -> str:
        """A commit on main, through a pull request that `by` merged. None is one pushed straight to it."""
        sha = hashlib.sha1(f"{id(self)}{len(self.main)}".encode()).hexdigest()
        self.main.append(sha)
        self.code[sha] = code.get("code", {})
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
                status, body, more = world.answer(self.path, self.headers.get("Authorization"), self.server is world.files)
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

    def build_app(self, number: int, sha: str, **about) -> None:
        self.run("nudge-android", "android.yml", number, sha)
        about = {"version": number, "commit": sha, "needs_contract": 1, **about}
        self.repos["nudge-android"].artifacts[self.repos["nudge-android"].runs[-1]["id"]] = zipped(
            {"nudge.apk": b"signed app", "build.json": json.dumps(about)})

    def build_addon(self, number: int, commit: str, signed=True, version=None, by="github-actions[bot]") -> None:
        self.run("pc-watcher", "addon.yml", number, commit)
        files = {"manifest.json": json.dumps({"version": version or f"1.0.{number}", "browser_specific_settings": {
            "gecko": {"id": "pc-watcher-tabs@tealamore"}}}), **({"META-INF/mozilla.rsa": b"x"} if signed else {})}
        self.repos["pc-watcher"].assets[f"addon-{number}"] = {"id": number, "data": zipped(files), "by": by}

    def answer(self, path: str, key: str | None, files: bool) -> tuple[int, bytes, dict]:
        if files:
            repo, kind, name = path.strip("/").split("/")
            r = self.repos[repo]
            data = {"code": lambda: zipped(r.code[name], f"tealamore-{repo}-{name[:7]}/"),
                    "artifact": lambda: r.artifacts[int(name)],
                    "asset": lambda: next(a["data"] for a in r.assets.values() if a["id"] == int(name))}[kind]()
            return 200, data, {}
        if key != f"Bearer {KEY}":
            return 401, b"{}", {}
        if self.status != 200:
            return self.status, b"secret detail", {}
        m = re.match(r"/repos/tealamore/([\w-]+)(/[^?]*)", path)
        repo, rest = m[1], m[2]
        r = self.repos[repo]
        elsewhere = lambda kind, name: (302, b"", {"Location": f"http://127.0.0.1:{self.files.server_port}/{repo}/{kind}/{name}"})
        if m := re.fullmatch(r"/zipball/(\w+)", rest):
            return elsewhere("code", m[1])
        if m := re.fullmatch(r"/actions/artifacts/(\d+)/zip", rest):
            return elsewhere("artifact", m[1])
        if m := re.fullmatch(r"/releases/assets/(\d+)", rest):
            return elsewhere("asset", m[1])
        found = self._json(repo, r, rest)
        return (404, b"{}", {}) if found is None else (200, json.dumps(found).encode(), {})

    def _json(self, repo: str, r: Repo, rest: str):
        if m := re.fullmatch(r"/commits/(\w+)", rest):
            sha = r.main[-1] if m[1] == "main" else m[1]
            at = r.main.index(sha)
            return {"sha": sha, "parents": [{"sha": s} for s in (r.main[at - 1:at] if at else [])] + [{"sha": "f" * 40}]}
        if m := re.fullmatch(r"/commits/(\w+)/pulls", rest):
            p = r.pulls.get(m[1])
            return [{"number": p["number"], "merged_at": "2026-12-24T06:00:00Z",
                     "base": {"ref": p["base"], "repo": {"full_name": f"tealamore/{repo}"}}}] if p else []
        if m := re.fullmatch(r"/pulls/(\d+)", rest):
            p = next(p for p in r.pulls.values() if p["number"] == int(m[1]))
            return {"merged": True, "merged_by": {"login": p["by"]}}
        if m := re.fullmatch(r"/compare/(\w+)\.\.\.(\w+)", rest):
            a, b = ("main" if s == "main" else s for s in m.groups())
            if a not in r.main or (b != "main" and b not in r.main):
                return {"status": "diverged"}
            a, b = r.main.index(a), len(r.main) - 1 if b == "main" else r.main.index(b)
            return {"status": "identical" if a == b else "ahead" if b > a else "behind"}
        if m := re.fullmatch(r"/actions/workflows/([\w.]+)/runs", rest):
            return {"workflow_runs": [run for run in r.runs if run["path"].endswith("/" + m[1])]}
        if m := re.fullmatch(r"/actions/runs/(\d+)/artifacts", rest):
            data = r.artifacts.get(int(m[1]))
            return {"artifacts": [{"id": int(m[1]), "name": "nudge", "expired": False, "digest": sha256(data)}] if data else []}
        if rest == "/releases":
            return [{"tag_name": tag, "assets": [{"name": "pc-watcher-tabs.xpi", "id": a["id"], "digest": sha256(a["data"]),
                                                  "uploader": {"login": a["by"]}}]} for tag, a in r.assets.items()]
        return None
