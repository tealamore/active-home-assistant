"""HTTP-level stand-ins for Asana and Google, for the integration tests.

They sit behind the real clients, so everything above the HTTP layer runs for
real: the scheduler, rules, sync and Postgres.
"""
from __future__ import annotations

import asyncio
import base64
import json
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

class StubAsana:
    """A tiny Asana: tasks in a dict, the endpoints the app uses, and switchable outages."""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.completed: list[str] = []
        self.writes: list[tuple[str, dict]] = []   # every PUT and POST, in order
        self.workspaces = [{"gid": "1", "name": "Home"}]
        self.delay = 0.0         # seconds before each answer
        self.status = 200        # set to 503 or 429 to simulate an outage
        self.lost_answers: set[int] = set()   # which writes (0 for the first) are saved without us hearing so
        self.requests: list[httpx.Request] = []
        self.tz = ZoneInfo("America/Chicago")      # Asana works out a date in your account's time zone
        self.now = lambda: datetime.now(timezone.utc)
        self.refuses: dict[str, int] = {}          # a status for each name of a new task that it won't have
        self.not_listed_yet: set[str] = set()      # tasks it has, but whose list doesn't show them yet

    def add(self, gid: str, name: str, notes: str = "", **fields) -> None:
        self.tasks[gid] = {"gid": gid, "name": name, "notes": notes, "completed": False, "completed_at": None, "modified_at": None,
                           "due_on": None, "due_at": None, "memberships": [], "created_at": "2026-01-01T00:00:00.000Z",
                           "permalink_url": f"https://app.asana.com/0/0/{gid}", **fields}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _page(self, params) -> dict:
        """completed_since=now leaves completed tasks out, as Asana does. Offsets are positions here."""
        found = [t for t in self.tasks.values() if (params.get("completed_since") != "now" or not t["completed"])
                 and t["gid"] not in self.not_listed_yet]
        start, limit = int(params.get("offset", 0)), int(params.get("limit", 100))
        after = {"offset": str(start + limit)} if start + limit < len(found) else None
        return {"data": found[start:start + limit], "next_page": after}

    def _create(self, asked: dict) -> httpx.Response:
        """As Asana does: it needs a place for the task, and makes another one each time."""
        if asked["name"] in self.refuses or not (asked.get("workspace") or asked.get("projects")):
            return httpx.Response(self.refuses.get(asked["name"], 400), json={"errors": [{"message": "stub refusal"}]})
        gid = str(9000 + len(self.tasks))
        self.add(gid, asked["name"], due_on=asked.get("due_on"), created_at=self.now().isoformat(timespec="milliseconds"),
                 memberships=[{"project": {"gid": p, "name": f"Project {p}"}} for p in asked.get("projects", [])])
        self.writes.append((gid, asked))
        if len(self.writes) - 1 in self.lost_answers:
            raise httpx.ReadTimeout("stub: the answer got lost")
        return httpx.Response(201, json={"data": self.tasks[gid]})

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status != 200:
            return httpx.Response(self.status, json={"errors": [{"message": "stub outage"}]})
        path = request.url.path
        if request.method == "GET" and path.endswith("/users/me"):
            return httpx.Response(200, json={"data": {"gid": "7", "workspaces": self.workspaces}})
        if request.method == "GET" and path.endswith("/tasks"):
            return httpx.Response(200, json=self._page(request.url.params))
        if request.method == "POST" and path.endswith("/tasks"):
            return self._create(json.loads(request.content)["data"])
        if "/tasks/" in path and path.rsplit("/", 1)[-1] not in self.tasks:
            return httpx.Response(404, json={"errors": [{"message": "Not Found"}]})
        if request.method == "GET" and "/tasks/" in path:
            return httpx.Response(200, json={"data": self.tasks[path.rsplit("/", 1)[-1]]})
        if request.method == "PUT" and "/tasks/" in path:
            gid = path.rsplit("/", 1)[-1]
            change = json.loads(request.content)["data"]
            was = dict(self.tasks[gid])
            self.tasks[gid].update(change)
            self.writes.append((gid, change))
            if "due_on" in change:
                self.tasks[gid]["due_at"] = None   # a date alone drops the time
            if "due_at" in change:
                local = datetime.fromisoformat(change["due_at"]).astimezone(self.tz)
                self.tasks[gid]["due_on"] = local.date().isoformat()
            if change.get("completed") and not was["completed"] and was.get("repeats_daily"):
                # The next copy of a repeating task has everything the last one had, ticks included.
                next_day = date.fromisoformat(was["due_on"]) + timedelta(days=1)
                self.add(f"{gid}0", **{k: v for k, v in was.items() if k != "gid"} | {"due_on": next_day.isoformat()})
            if change.get("completed"):
                self.completed.append(gid)
            if len(self.writes) - 1 in self.lost_answers:
                raise httpx.ReadTimeout("stub: the answer got lost")
            return httpx.Response(200, json={"data": self.tasks[gid]})
        return httpx.Response(400, json={"errors": [{"message": f"stub: {request.method} {path}"}]})


class StubFirebase:
    """Google's sign-in and Firebase's send call. Checks what Google would: the signed request
    against the service account's public key, and the access token on each push."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=1024)   # quicker than a real one's 2048
        self.pushes: list[dict] = []      # the messages that were accepted
        self.status = 200                 # what the send call answers
        self.sign_in_status = 200
        self.sign_ins = 0
        self.good = ""                    # the access token that works now

    @property
    def env(self) -> dict[str, str]:
        pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()).decode()
        return {"FIREBASE_PROJECT_ID": "fake-project", "FIREBASE_CLIENT_EMAIL": "bot@fake-project.example",
                "FIREBASE_PRIVATE_KEY": pem.replace("\n", "\\n")}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return self._sign_in(parse_qs(request.content.decode()))
        assert str(request.url) == "https://fcm.googleapis.com/v1/projects/fake-project/messages:send"
        if request.headers["authorization"] != f"Bearer {self.good}":
            return httpx.Response(401, json={"error": {"code": 401, "status": "UNAUTHENTICATED"}})
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": self.status, "message": "secret detail"}})
        self.pushes.append(json.loads(request.content)["message"])
        return httpx.Response(200, json={"name": "projects/fake-project/messages/1"})

    def _sign_in(self, form: dict) -> httpx.Response:
        (assertion,) = form["assertion"]
        unsigned, _, signature = assertion.rpartition(".")
        self.key.public_key().verify(self._decode(signature), unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())
        header, claims = (json.loads(self._decode(part)) for part in unsigned.split("."))
        assert header == {"alg": "RS256", "typ": "JWT"} and claims["exp"] - claims["iat"] == 3600
        assert claims["iss"] == "bot@fake-project.example" and claims["aud"] == "https://oauth2.googleapis.com/token"
        assert claims["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
        if self.sign_in_status != 200:
            return httpx.Response(self.sign_in_status, json={"error": "invalid_grant"})
        self.sign_ins += 1
        self.good = f"access-{self.sign_ins}"
        return httpx.Response(200, json={"access_token": self.good, "expires_in": 3599, "token_type": "Bearer"})

    @staticmethod
    def _decode(part: str) -> bytes:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
