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
from ipaddress import IPv6Address, ip_address, ip_network
from urllib.parse import parse_qs

from starlette.requests import Request

SESSION_LIFE = timedelta(hours=12)
WRONG_ATTEMPTS = 5  # from one address
WRONG_ATTEMPTS_IN_TOTAL = 100
_OUT_OF_ORDER = timedelta(minutes=1)  # between attempts made at the same time
ATTEMPT_WINDOW = timedelta(minutes=15)
MAX_FORM_BYTES = 16_384

_COOKIE_VALUE = re.compile(r"[A-Za-z0-9_-]{20,100}")
# The only places a redirect may lead to. Anything else becomes "/".
_APP = r"[a-z][a-z0-9-]{0,39}"
# A place in the history, as the links of the panel write it. Nothing else of a query is ever sent back.
_BEFORE = r"before=[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}%3A[0-9]{2}%3A[0-9]{2}Z~[0-9]{2}~[0-9]{1,18}"
_LOCAL_PATH = re.compile(
    rf"/|/analytics|/history(\?(app={_APP}(&{_BEFORE})?|{_BEFORE}))?|/cards/[0-9]{{1,18}}(/changes/[0-9a-f]{{40}})?"
    rf"|/projects/{_APP}(/(ideas|problems|costs|settings|history(\?{_BEFORE})?))?"
    r"|/ideas/[0-9]{1,18}"
)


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
    """Wrong passwords in 15 minutes: 5 from one address and 100 from all of them.

    The limit of one address keeps a stranger from locking the owner out; the limit of all
    keeps many addresses from guessing.
    """

    def __init__(self) -> None:
        self._times: list[tuple[datetime, str]] = []
        self._lock = threading.Lock()

    def reserve(self, now: datetime, address: str) -> int:
        """Count an attempt before the password is checked.

        Return 0 when it may be checked, otherwise the minutes to wait. Counting first
        means that attempts made at the same time cannot all pass.
        """
        address = _visitor(address)
        with self._lock:
            # A time later than now was stored under a wrong clock and would lock out for good.
            self._times = [(t, a) for t, a in self._times if -_OUT_OF_ORDER <= now - t < ATTEMPT_WINDOW]
            own = [t for t, a in self._times if a == address]
            if len(own) >= WRONG_ATTEMPTS:
                oldest = own[0]
            elif len(self._times) >= WRONG_ATTEMPTS_IN_TOTAL:
                oldest = self._times[0][0]
            else:
                self._times.append((now, address))
                return 0
            return math.ceil((oldest + ATTEMPT_WINDOW - now).total_seconds() / 60)

    def forgive(self, moment: datetime, address: str) -> None:
        """Take back the attempt made at `moment`: the password was right."""
        address = _visitor(address)
        with self._lock:
            if (moment, address) in self._times:
                self._times.remove((moment, address))


def _visitor(address: str) -> str:
    """Count an IPv6 network of /64 as one: its owner has every address in it."""
    try:
        parsed = ip_address(address)
    except ValueError:
        return address
    if not isinstance(parsed, IPv6Address):
        return address
    if parsed.ipv4_mapped:
        return str(parsed.ipv4_mapped)
    return str(ip_network((int(parsed) >> 64 << 64, 64)))


def new_cookie_value() -> str:
    return secrets.token_urlsafe(32)


def is_cookie_value(value: str | None) -> bool:
    return bool(value) and _COOKIE_VALUE.fullmatch(value) is not None


def local_path(path: str | None) -> str:
    return path if path and _LOCAL_PATH.fullmatch(path) else "/"


async def checked_form(request: Request, *tokens: str | None, limit: int = MAX_FORM_BYTES) -> dict[str, str]:
    """Read a form of limited size and refuse it unless it carries one of the CSRF `tokens`."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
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
