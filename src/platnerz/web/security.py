"""Sessions, CSRF tokens and the limit on wrong passwords. All of it lives in memory."""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qs

from starlette.requests import Request

SESSION_LIFE = timedelta(hours=12)
WRONG_ATTEMPTS = 5
ATTEMPT_WINDOW = timedelta(minutes=15)
MAX_FORM_BYTES = 16_384

_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_-]{20,100}")
# The only places a redirect may lead to. Anything else becomes "/".
_LOCAL_PATH = re.compile(r"/|/cards/[0-9]{1,18}")


class Refused(Exception):
    """A request that changes nothing. `key` names the text that explains it."""

    def __init__(self, status: int, key: str) -> None:
        super().__init__(key)
        self.status = status
        self.key = key


@dataclass
class Session:
    csrf: str
    expires: datetime
    notice: tuple[str, dict[str, str]] | None = None  # shown once, on the next page


class Sessions:
    """Signed-in sessions by the random value in the cookie.

    A visitor who has not signed in gets a random cookie of another name, and nothing is
    stored: the CSRF token is derived from that cookie with a key only this process knows.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._key = secrets.token_bytes(32)

    def start(self, now: datetime) -> str:
        """Start a signed-in session and return its cookie value."""
        for value, session in list(self._sessions.items()):
            if now >= session.expires:
                del self._sessions[value]
        value = new_cookie_value()
        self._sessions[value] = Session(secrets.token_urlsafe(32), now + SESSION_LIFE)
        return value

    def get(self, value: str | None, now: datetime) -> Session | None:
        session = self._sessions.get(value or "")
        if session is None or now >= session.expires:
            return None
        return session

    def end(self, value: str | None) -> None:
        self._sessions.pop(value or "", None)

    def anonymous_csrf(self, value: str) -> str:
        return hmac.new(self._key, value.encode(), hashlib.sha256).hexdigest()


class Attempts:
    """At most 5 wrong passwords in 15 minutes, counted for everybody: there is one owner."""

    def __init__(self) -> None:
        self._times: list[datetime] = []
        self._lock = threading.Lock()

    def reserve(self, now: datetime) -> int:
        """Count an attempt before the password is checked.

        Return 0 when it may be checked, otherwise the minutes to wait. Counting first
        means that attempts made at the same time cannot all pass.
        """
        with self._lock:
            self._times = [t for t in self._times if now - t < ATTEMPT_WINDOW]
            if len(self._times) >= WRONG_ATTEMPTS:
                wait = self._times[0] + ATTEMPT_WINDOW - now
                return math.ceil(wait.total_seconds() / 60)
            self._times.append(now)
            return 0

    def forgive(self, moment: datetime) -> None:
        """Take back the attempt made at `moment`: the password was right."""
        with self._lock:
            if moment in self._times:
                self._times.remove(moment)


def new_cookie_value() -> str:
    return secrets.token_urlsafe(32)


def is_cookie_value(value: str | None) -> bool:
    return bool(value) and _COOKIE_VALUE.fullmatch(value) is not None


def local_path(path: str | None) -> str:
    return path if path and _LOCAL_PATH.fullmatch(path) else "/"


async def checked_form(request: Request, *tokens: str | None) -> dict[str, str]:
    """Read a form of limited size and refuse it unless it carries one of the CSRF `tokens`."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_FORM_BYTES:
            raise Refused(413, "error.too_large")
    try:
        fields = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=20)
    except ValueError:
        raise Refused(400, "error.bad_form") from None
    form = {name: values[0] for name, values in fields.items()}
    sent = form.get("csrf", "").encode()
    if not any(token and hmac.compare_digest(sent, token.encode()) for token in tokens):
        raise Refused(403, "error.csrf")
    return form
