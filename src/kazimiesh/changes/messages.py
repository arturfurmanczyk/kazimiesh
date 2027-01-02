"""Messages to the owner. Each is written down first and then sent until it arrives."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from kazimiesh.core.changes import Subject
from kazimiesh.core.db import transaction, utc_text

READY = "change_ready"
NOT_REPAIRED = "not_repaired"
ROLLBACK_PROPOSED = "rollback_proposed"
CARD_PASSED = "card_passed"  # by the fixed rules, without the owner
AUTOMATION_OFF = "automation_off"
NOT_BUILT = "not_built"  # an idea
TOO_DEAR = "too_dear"  # an idea that costs more than the limits allow
IDEA_STARTED = "idea_started"  # a small one, by the fixed rules, without the owner
# The application has no usable release keys, and something waits for them.
KEYS_MISSING = "keys_missing"  # a finished change
KEYS_MISSING_ROLLBACK = "keys_missing_rollback"  # the owner's order to take one back
KEYS_MISSING_WORSE = "keys_missing_worse"  # an automatic take-back


class Messenger(Protocol):
    def event(self, event: str, card_url: str) -> bool:
        """Send one message and say whether it was taken."""
        ...


class Messages:
    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self._conn = conn
        self._clock = clock

    def write(self, topic: str, subject: Subject | int, event: str, code: str | None = None) -> None:
        """Store a message. The same topic, event and code come only once, however often written."""
        with transaction(self._conn):
            self.add(topic, subject, event, code)

    def add(self, topic: str, subject: Subject | int, event: str, code: str | None = None) -> None:
        """The same within a transaction of the caller, so that the message comes with what it tells."""
        subject = Subject.of(subject)
        self._conn.execute(
            f"INSERT INTO messages (topic, {subject.kind}_id, event, code, written_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (topic) DO NOTHING",
            (f"{topic} {event} {code or ''}", subject.id, event, code, utc_text(self._clock())))

    def written(self, topic: str, event: str, code: str | None = None) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM messages WHERE topic = ?", (f"{topic} {event} {code or ''}",)).fetchone() is not None

    def send(self, messenger: Messenger | None, panel_url: str) -> bool:
        """Send what waits, the oldest first; False when something could not be sent.

        Without a messenger the panel is the only place to look, and nothing is kept for later."""
        waiting = self._conn.execute(
            "SELECT id, card_id, idea_id, event FROM messages WHERE sent_at IS NULL ORDER BY id").fetchall()
        for row in waiting:
            page = f"cards/{row['card_id']}" if row["idea_id"] is None else f"ideas/{row['idea_id']}"
            if messenger is not None and not messenger.event(row["event"], f"{panel_url.rstrip('/')}/{page}"):
                return False
            with transaction(self._conn):
                self._conn.execute(
                    "UPDATE messages SET sent_at = ? WHERE id = ?", (utc_text(self._clock()), row["id"]))
        return True


class ChangeOwner:
    """Implements `release.flow.Owner` for one change."""

    def __init__(self, messages: Messages, change_id: int) -> None:
        self._messages = messages
        self._change_id = change_id

    def tell(self, app_id: str, subject: Subject | int, event: str, code: str | None) -> bool:
        self._messages.write(f"change {self._change_id}", subject, str(event), None if code is None else str(code))
        return True
