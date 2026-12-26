"""Messages to the owner. Each is written down first and then sent until it arrives."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Protocol

from kazimiesh.core.db import transaction, utc_text

READY = "change_ready"
NOT_REPAIRED = "not_repaired"
ROLLBACK_PROPOSED = "rollback_proposed"
CARD_PASSED = "card_passed"  # by the fixed rules, without the owner
AUTOMATION_OFF = "automation_off"


class Messenger(Protocol):
    def event(self, event: str, card_url: str) -> bool:
        """Send one message and say whether it was taken."""
        ...


class Messages:
    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        self._conn = conn
        self._clock = clock

    def write(self, topic: str, card_id: int, event: str, code: str | None = None) -> None:
        """Store a message. The same topic, event and code come only once, however often written."""
        with transaction(self._conn):
            self.add(topic, card_id, event, code)

    def add(self, topic: str, card_id: int, event: str, code: str | None = None) -> None:
        """The same within a transaction of the caller, so that the message comes with what it tells."""
        self._conn.execute(
            "INSERT INTO messages (topic, card_id, event, code, written_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT (topic) DO NOTHING",
            (f"{topic} {event} {code or ''}", card_id, event, code, utc_text(self._clock())))

    def send(self, messenger: Messenger | None, panel_url: str) -> bool:
        """Send what waits, the oldest first; False when something could not be sent.

        Without a messenger the panel is the only place to look, and nothing is kept for later."""
        waiting = self._conn.execute(
            "SELECT id, card_id, event FROM messages WHERE sent_at IS NULL ORDER BY id").fetchall()
        for row in waiting:
            if messenger is not None and not messenger.event(
                    row["event"], f"{panel_url.rstrip('/')}/cards/{row['card_id']}"):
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

    def tell(self, app_id: str, card_id: int, event: str, code: str | None) -> bool:
        self._messages.write(f"change {self._change_id}", card_id, str(event), None if code is None else str(code))
        return True
