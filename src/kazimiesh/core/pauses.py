"""An application that the owner has paused: no diagnosis, no new fix and no release starts for it, and
no rule decides alone. A diagnosis or fix
that is under way ends; a release stops unless its deploy has begun, and then the owner is told.

A check, a rollback and the collecting of numbers go on. Every change of the state is kept.
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from kazimiesh.core.db import read_utc, transaction, utc_text


@dataclass(frozen=True)
class Pause:
    """The last change of the state: who made it, and when."""

    paused: bool
    changed_by: str
    changed_at: datetime


def read_pause(conn: sqlite3.Connection, app_id: str) -> Pause | None:
    """None: this application was never paused."""
    row = conn.execute(
        "SELECT paused, changed_by, changed_at FROM app_pauses WHERE app_id = ? ORDER BY id DESC LIMIT 1", (app_id,)
    ).fetchone()
    return None if row is None else Pause(bool(row["paused"]), row["changed_by"], read_utc(row["changed_at"]))


def is_paused(conn: sqlite3.Connection, app_id: str) -> bool:
    pause = read_pause(conn, app_id)
    return pause is not None and pause.paused


def set_pause(conn: sqlite3.Connection, app_id: str, paused: bool, by: str, now: datetime) -> Pause:
    """Pause the application or let it go on. Saying the same again changes nothing."""
    by = by.strip()
    if not 1 <= len(by) <= 100:
        raise ValueError("a pause needs the name of who sets it")
    with transaction(conn):
        if is_paused(conn, app_id) != paused:
            conn.execute("INSERT INTO app_pauses (app_id, paused, changed_by, changed_at) VALUES (?, ?, ?, ?)",
                         (app_id, int(paused), by, utc_text(now)))
    return read_pause(conn, app_id) or Pause(False, by, now)
