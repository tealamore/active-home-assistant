"""HTTP-level stand-ins for Telegram and Asana, for the integration tests.

They sit behind the real clients (python-telegram-bot and our AsanaClient), so
everything above the HTTP layer runs for real: handlers, routing, the chat
lock, the scheduler, rules, sync and Postgres.
"""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from telegram import Update
from telegram.request import HTTPXRequest

BOT_TOKEN = "123456:integration-test-token"
CHAT_ID = 42
STRANGER_ID = 666


class StubTelegram:
    """Answers the Bot API calls the app makes and records what it sent."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.sent: list[dict] = []        # sendMessage, in order
        self.edits: list[dict] = []       # editMessageText
        self.commands: list[dict] = []    # setMyCommands
        self.fail_sends = 0               # make the next N sendMessage calls fail
        self._ids = itertools.count(1000)
        self._update_ids = itertools.count(1)

    def request(self) -> HTTPXRequest:
        return HTTPXRequest(httpx_kwargs={"transport": httpx.MockTransport(self._handle)})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        fields = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        for key in ("reply_markup", "commands"):
            if key in fields:
                fields[key] = json.loads(fields[key])
        self.calls.append((method, fields))
        if method == "getMe":
            return self._ok({"id": 1, "is_bot": True, "first_name": "Assistant", "username": "assistant_bot"})
        if method == "setMyCommands":
            self.commands = fields["commands"]
            return self._ok(True)
        if method in ("getUpdates", "deleteWebhook"):
            return self._ok([] if method == "getUpdates" else True)
        if method == "answerCallbackQuery":
            return self._ok(True)
        if method == "sendMessage":
            if self.fail_sends:
                self.fail_sends -= 1
                return httpx.Response(502, json={"ok": False, "error_code": 502, "description": "Bad Gateway"})
            self.sent.append(fields)
            return self._ok(self._message(fields))
        if method == "editMessageText":
            self.edits.append(fields)
            return self._ok(self._message(fields))
        return httpx.Response(400, json={"ok": False, "error_code": 400, "description": f"stub: {method}"})

    def _message(self, fields: dict) -> dict:
        return {"message_id": next(self._ids), "date": 0, "text": fields.get("text", ""),
                "chat": {"id": int(fields.get("chat_id", CHAT_ID)), "type": "private"}}

    @staticmethod
    def _ok(result) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": result})

    # What the app sent, in the shapes tests care about.
    def texts(self) -> list[str]:
        return [m["text"] for m in self.sent]

    def last(self) -> dict:
        return self.sent[-1]

    @staticmethod
    def buttons(message: dict) -> dict[str, str]:
        """Inline button label -> callback data (empty for reply keyboards)."""
        rows = (message.get("reply_markup") or {}).get("inline_keyboard", [])
        return {b["text"]: b["callback_data"] for row in rows for b in row if "callback_data" in b}

    # Updates as Telegram would deliver them.
    def text_update(self, bot, text: str, chat_id: int = CHAT_ID) -> Update:
        entities = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}] if text.startswith("/") else []
        return Update.de_json({"update_id": next(self._update_ids), "message": {
            "message_id": next(self._ids), "date": 0, "text": text, "entities": entities,
            "chat": {"id": chat_id, "type": "private"}, "from": {"id": chat_id, "is_bot": False, "first_name": "T"},
        }}, bot)

    def tap_update(self, bot, data: str, chat_id: int = CHAT_ID) -> Update:
        return Update.de_json({"update_id": next(self._update_ids), "callback_query": {
            "id": str(next(self._ids)), "data": data, "chat_instance": "1",
            "from": {"id": chat_id, "is_bot": False, "first_name": "T"},
            "message": {"message_id": next(self._ids), "date": 0, "text": "",
                        "chat": {"id": chat_id, "type": "private"}},
        }}, bot)


class StubAsana:
    """A tiny Asana: tasks in a dict, the endpoints the app uses, and switchable outages."""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.completed: list[str] = []
        self.writes: list[tuple[str, dict]] = []   # every PUT, in order
        self.workspaces = [{"gid": "1", "name": "Home"}]
        self.delay = 0.0         # seconds before each answer
        self.status = 200        # set to 503 or 429 to simulate an outage
        self.lost_answers: set[int] = set()   # which writes (0 for the first) are saved without us hearing so
        self.requests: list[httpx.Request] = []
        self.tz = ZoneInfo("America/Chicago")      # Asana works out a date in your account's time zone

    def add(self, gid: str, name: str, notes: str = "", **fields) -> None:
        self.tasks[gid] = {"gid": gid, "name": name, "notes": notes, "completed": False, "completed_at": None, "modified_at": None,
                           "due_on": None, "due_at": None, "memberships": [],
                           "permalink_url": f"https://app.asana.com/0/0/{gid}", **fields}

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _page(self, params) -> dict:
        """completed_since=now leaves completed tasks out, as Asana does. Offsets are positions here."""
        found = [t for t in self.tasks.values() if params.get("completed_since") != "now" or not t["completed"]]
        start, limit = int(params.get("offset", 0)), int(params.get("limit", 100))
        after = {"offset": str(start + limit)} if start + limit < len(found) else None
        return {"data": found[start:start + limit], "next_page": after}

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
