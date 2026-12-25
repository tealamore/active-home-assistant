"""Waking the phone, through Firebase Cloud Messaging.

A push says only that there's something to see: {"type": "question", "id": "..."}. The app then
asks the assistant for the rest, so Google never sees a task or a question.

`Pusher.run` runs with the 30-second loop and right after a nudge. It announces the current
question unless the app has it already, from an answer's reply or by asking. A push that didn't get
through is tried again as long as its question stands. If Google refuses them, which only you can
fix, everything goes to Telegram and it tries once an hour.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import datetime, timedelta

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .chore import NUDGES

log = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
REFUSED_FOR = timedelta(hours=1)
LASTS = 3600   # seconds Google keeps a push for a phone that's off. After that it's old news.


class PushError(Exception):
    """Not delivered. `gone`: the phone's address no longer works. `transient`: worth trying again.
    Never contains the address or Google's reply."""

    def __init__(self, message: str, transient: bool = False, gone: bool = False):
        super().__init__(message)
        self.transient, self.gone = transient, gone


def load_key(pem: str) -> rsa.RSAPrivateKey:
    """The service account's key, as in Firebase's JSON file. Raises ValueError without quoting it."""
    try:
        key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), password=None)
    except Exception:
        key = None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("not a private key")
    return key


def _part(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Firebase:
    def __init__(self, project: str, email: str, key: str, transport: httpx.AsyncBaseTransport | None = None,
                 clock=time.time):
        self._email, self._key, self._clock = email, load_key(key), clock
        self._url = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
        self._http = httpx.AsyncClient(timeout=10, transport=transport, follow_redirects=False)
        self._access: tuple[str, float] | None = None   # Google's access token, and when it runs out

    async def aclose(self) -> None:
        await self._http.aclose()

    async def send(self, phone: str, data: dict[str, str], urgent: bool) -> None:
        """`urgent` wakes a sleeping phone at once. Google slows down an app that uses it for things
        that show nothing, so it's only for what you should see."""
        message = {"token": phone, "data": data,
                   "android": {"priority": "HIGH" if urgent else "NORMAL", "ttl": f"{LASTS}s"}}
        for _ in range(2):
            r = await self._post(self._url, json={"message": message},
                                 headers={"Authorization": f"Bearer {await self._access_token()}"})
            if r.status_code != 401:
                break
            self._access = None   # taken back early: sign in again
        if r.status_code != 200:
            # Our message never changes shape, so a 400 is about the address too.
            raise PushError(f"Google answered {r.status_code}", transient=r.status_code == 429 or r.status_code >= 500,
                            gone=r.status_code in (400, 404))

    async def _access_token(self) -> str:
        now = self._clock()
        if self._access is None or self._access[1] <= now:
            claims = {"iss": self._email, "scope": SCOPE, "aud": TOKEN_URL, "iat": int(now), "exp": int(now) + 3600}
            unsigned = ".".join(_part(json.dumps(p).encode()) for p in ({"alg": "RS256", "typ": "JWT"}, claims))
            signature = _part(self._key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256()))
            r = await self._post(TOKEN_URL, data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                                  "assertion": f"{unsigned}.{signature}"})
            if r.status_code != 200:
                raise PushError(f"Google's sign-in answered {r.status_code}",
                                transient=r.status_code == 429 or r.status_code >= 500)
            try:
                reply = r.json()
                # A minute early, so that it can't run out on the way.
                self._access = (str(reply["access_token"]), now + float(reply["expires_in"]) - 60)
            except (ValueError, KeyError, TypeError):
                raise PushError("Google's sign-in made no sense", transient=True) from None
        return self._access[0]

    async def _post(self, url: str, **kw) -> httpx.Response:
        try:
            return await self._http.post(url, **kw)
        except httpx.HTTPError as e:
            raise PushError(type(e).__name__, transient=True) from None


# What an app shows that doesn't say which kinds it can.
FIRST_KINDS = ("how_long", "pick_chore", "time_up", "nudge", "blocked_by", "after_blocker", "tiny_task", "in_progress",
               "morning")


async def connect(conn, push_token: str, app_version: str | None, now: datetime,
                  kinds: tuple[str, ...] = FIRST_KINDS) -> None:
    await conn.execute(
        "INSERT INTO phone (push_token, app_version, seen_at) VALUES (%s, %s, %s) ON CONFLICT (only_one)"
        " DO UPDATE SET push_token = EXCLUDED.push_token, app_version = EXCLUDED.app_version, seen_at = EXCLUDED.seen_at",
        (push_token, app_version, now))
    await conn.execute("DELETE FROM phone_kinds")
    await conn.execute("INSERT INTO phone_kinds SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING", (list(kinds),))


class Phone:
    """Your phone, as far as it can be woken. `firebase` is None when it isn't set up: the app then
    only sees a question when you open it."""

    def __init__(self, firebase: Firebase | None):
        self.firebase = firebase
        self.refused: datetime | None = None   # when Google last did

    async def shows(self, conn, kind: str) -> bool:
        """Whether this kind of question can reach the phone, and its app can show it."""
        if self.firebase is None or self.refused is not None:
            return False
        cur = await conn.execute("SELECT 1 FROM phone, phone_kinds WHERE kind = %s", (kind,))
        return await cur.fetchone() is not None


class Pusher:
    """Decides what to push."""

    def __init__(self, phone: Phone, pool, questions, notifier):
        self.phone, self.pool, self.questions, self.notifier = phone, pool, questions, notifier
        self._one_at_a_time = asyncio.Lock()
        self._said = False   # whether you know that Google refuses

    async def _push_token(self, conn) -> str | None:
        cur = await conn.execute("SELECT push_token FROM phone")
        row = await cur.fetchone()
        return row and row["push_token"]

    async def run(self, now: datetime) -> None:
        """Push everything the app doesn't know about yet."""
        if self.phone.firebase is None:
            return
        async with self._one_at_a_time:
            if self.phone.refused is not None:
                if now - self.phone.refused < REFUSED_FOR:
                    return
                self.phone.refused = None
            await self._push_session()
            for _ in range(20):   # more can wait half a minute
                if not await self._push_one(now):
                    return

    async def _push_session(self) -> None:
        """Tell the phone to set its alarm again, or that the game closed."""
        async with self.pool.connection() as conn:
            s = await self.questions.sessions.untold(conn)
            push_token = await self._push_token(conn) if s is not None else None
        if push_token is None:
            return
        closed = s["closed"] and s["ended_at"] is None
        try:
            await self.phone.firebase.send(
                push_token, {"type": "session_closed" if closed else "session", "id": str(s["id"])}, urgent=True)
        except PushError as e:
            log.warning("push not sent: %s", e)
            return   # tried again in half a minute. A question's push reports what's wrong.
        async with self.pool.connection() as conn:
            await self.questions.sessions.told(conn, s)

    async def _push_one(self, now: datetime) -> bool:
        """True if one was sent and there may be more."""
        async with self.pool.connection() as conn:
            q = await self.questions.untold(conn, now)
            push_token = await self._push_token(conn) if q is not None else None
        if push_token is None:
            return False
        failed = None
        try:   # with no connection held, since Google can take a while
            await self.phone.firebase.send(push_token, {"type": "question", "id": str(q["id"])}, urgent=q["alert"] != "silent")
        except PushError as e:
            failed = e
        if failed is not None and failed.transient:
            log.warning("push not sent, trying again soon: %s", failed)
            return False
        if failed is not None and failed.gone:
            await self._gone(push_token, now)
            return False
        if failed is not None:
            log.warning("push refused, using Telegram: %s", failed)
            await self._use_telegram(now)
            return False
        self._said = False
        async with self.pool.connection() as conn:
            await self.questions.told(conn, q["id"], now)
        return True

    async def _gone(self, push_token: str, now: datetime) -> None:
        """The app was removed, say. Reminders it hasn't seen go to Telegram, so that none is lost."""
        async with self.pool.connection() as conn:
            # Unless the app has given a new address meanwhile.
            cur = await conn.execute("DELETE FROM phone WHERE push_token = %s RETURNING 1", (push_token,))
            if await cur.fetchone() is None:
                return
            waiting = await self._waiting(conn, now)
        await self.notifier.send("\n".join(["I can't reach the app on your phone any more. Open it once to connect it again.",
                                            *(q["text"] for q in waiting)]))

    async def _use_telegram(self, now: datetime) -> None:
        """Google refuses the pushes, so the Firebase settings are wrong. Until that's fixed, `shows`
        sends reminders to Telegram, and those that wait go there now."""
        self.phone.refused = now
        async with self.pool.connection() as conn:
            waiting = await self._waiting(conn, now)
        lines = [q["text"] for q in waiting] if self._said else [
            "Google refuses to wake your phone, so reminders come here until that's fixed. Check the three Firebase"
            " settings in .env, then restart the assistant.", *(q["text"] for q in waiting)]
        try:
            if lines:
                await self.notifier.send("\n".join(lines))
        except Exception:
            self.phone.refused = None   # nothing arrived, so try all of it again
            raise
        self._said = True
        async with self.pool.connection() as conn:
            for q in waiting:
                await self.questions.told(conn, q["id"], now)

    async def _waiting(self, conn, now: datetime) -> list[dict]:
        """Reminders that the phone doesn't know about."""
        cur = await conn.execute("SELECT id, text FROM questions WHERE status = 'open' AND told_at IS NULL"
                                 " AND session_id IS NULL AND kind <> ALL(%s) AND show_at <= %s ORDER BY show_at", (NUDGES, now))
        return await cur.fetchall()
