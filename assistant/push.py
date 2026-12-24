"""Waking the phone, through Firebase Cloud Messaging.

A push says only that there's something to see: {"type": "question", "id": "..."}. The app then
asks the assistant for the rest, so Google never sees a task or a question.

`Pusher.run` runs with the 30-second loop and right after a nudge. It announces the current
question unless the app has it already, from an answer's reply or by asking. A push that didn't get
through is tried again as long as its question stands.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from datetime import datetime

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

log = logging.getLogger(__name__)

TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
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


async def connect(conn, push_token: str, app_version: str | None, now: datetime) -> None:
    await conn.execute(
        "INSERT INTO phone (push_token, app_version, seen_at) VALUES (%s, %s, %s) ON CONFLICT (only_one)"
        " DO UPDATE SET push_token = EXCLUDED.push_token, app_version = EXCLUDED.app_version, seen_at = EXCLUDED.seen_at",
        (push_token, app_version, now))


class Pusher:
    """Decides what to push. `firebase` is None when it isn't set up: the app then only sees a
    question when you open it."""

    def __init__(self, firebase: Firebase | None, pool, questions, notifier):
        self.firebase, self.pool, self.questions, self.notifier = firebase, pool, questions, notifier
        self._one_at_a_time = asyncio.Lock()

    async def connected(self, conn) -> bool:
        """Whether a nudge can reach the phone."""
        return self.firebase is not None and await self._phone(conn) is not None

    async def _phone(self, conn) -> str | None:
        cur = await conn.execute("SELECT push_token FROM phone")
        row = await cur.fetchone()
        return row and row["push_token"]

    async def run(self, now: datetime) -> None:
        if self.firebase is None:
            return
        async with self._one_at_a_time:
            async with self.pool.connection() as conn:
                q = await self.questions.untold(conn, now)
                phone = await self._phone(conn) if q is not None else None
            if phone is None:
                return
            failed = None
            try:   # with no connection held, since Google can take a while
                await self.firebase.send(phone, {"type": "question", "id": str(q["id"])}, urgent=q["alert"] != "silent")
            except PushError as e:
                failed = e
            if failed is not None and failed.transient:
                log.warning("push not sent, trying again soon: %s", failed)
                return
            async with self.pool.connection() as conn:
                if failed is not None and failed.gone:
                    # Unless the app has given a new address meanwhile.
                    await conn.execute("DELETE FROM phone WHERE push_token = %s", (phone,))
                else:
                    await self.questions.told(conn, q["id"], now)
        if failed is not None and failed.gone:
            await self.notifier.send("I can't reach the app on your phone any more. Open it once to connect it again.")
        elif failed is not None:
            raise failed   # the Firebase settings are wrong, which only you can fix. Reported once a question.
