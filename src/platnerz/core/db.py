"""The SQLite database: one schema version, opened safely."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 2


class DatabaseError(RuntimeError):
    """The file is not a database this version can use."""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database, creating the schema in an empty file."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        # Without this, INSERT OR REPLACE deletes a history row without firing its trigger.
        conn.execute("PRAGMA recursive_triggers = ON")
        # Checked before the journal mode is set, so that a refused file is not changed.
        _is_empty(conn)
        _use_wal(conn)
        with transaction(conn):
            # Asked again under the write lock: another process may have just created it.
            if _is_empty(conn):
                _create_schema(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def utc_text(moment: datetime) -> str:
    """Write a time the way the time columns require it. All parts of the engine use this."""
    if moment.tzinfo is None:
        raise ValueError("a time needs its time zone")
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_utc(text: str) -> datetime:
    """Read a time written by utc_text."""
    return datetime.fromisoformat(text)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Hold the write lock; commit at the end, roll back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _is_empty(conn: sqlite3.Connection) -> bool:
    """True for a database still to be created; refuses any other unknown one."""
    # One statement, so that both numbers come from the same snapshot.
    version, tables = conn.execute(
        "SELECT user_version,"
        " (SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%')"
        " FROM pragma_user_version"
    ).fetchone()
    if version == 0 and tables == 0:
        return True
    if version != SCHEMA_VERSION:
        raise DatabaseError(
            f"unsupported database: schema version {version}, expected {SCHEMA_VERSION}; there is no"
            " conversion, so give this version a new database file"
        )
    return False


def _use_wal(conn: sqlite3.Connection) -> None:
    # Changing the journal mode can report "locked" at once, without waiting for busy_timeout.
    for attempt in range(100):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_BUSY or attempt == 99:
                raise
            time.sleep(0.05)


def _read_schema() -> str:
    return resources.files(__package__).joinpath("schema.sql").read_text(encoding="utf-8")


def _create_schema(conn: sqlite3.Connection) -> None:
    # Not executescript: it commits the open transaction first.
    statement = ""
    for line in _read_schema().splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        conn.execute(statement)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
