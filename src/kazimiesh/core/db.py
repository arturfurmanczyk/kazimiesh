"""The SQLite database: one schema version, opened safely.

A database of an older version that can be brought here is converted when it is opened, after a copy of it was made.
"""

import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

SCHEMA_VERSION = 7
CONVERTIBLE = (3, 4, 5, 6)  # older versions that can be brought to this one


class DatabaseError(RuntimeError):
    """The file is not a database this version can use."""


def connect(path: str | Path) -> sqlite3.Connection:
    """Open the database, creating the schema in an empty file."""
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        # Off while a conversion builds tables anew; it cannot be switched inside the transaction.
        conn.execute("PRAGMA foreign_keys = OFF")
        # Without this, INSERT OR REPLACE deletes a history row without firing its trigger.
        conn.execute("PRAGMA recursive_triggers = ON")
        # Checked before the journal mode is set, so that a refused file is not changed.
        _version(conn)
        _use_wal(conn)
        with transaction(conn):
            # Asked again under the write lock: another process may have just created it.
            found = _version(conn)
            if found is None:
                _create_schema(conn)
            elif found != SCHEMA_VERSION:
                _convert(conn, Path(path), found)
        conn.execute("PRAGMA foreign_keys = ON")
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


def _version(conn: sqlite3.Connection) -> int | None:
    """None for a database still to be created; refuses one that cannot be used."""
    # One statement, so that both numbers come from the same snapshot.
    version, tables = conn.execute(
        "SELECT user_version,"
        " (SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%')"
        " FROM pragma_user_version"
    ).fetchone()
    if version == 0 and tables == 0:
        return None
    if version != SCHEMA_VERSION and version not in CONVERTIBLE:
        raise DatabaseError(
            f"unsupported database: schema version {version}, expected {SCHEMA_VERSION}; there is no"
            " conversion, so give this version a new database file"
        )
    return version


def _convert(conn: sqlite3.Connection, path: Path, found: int) -> None:
    """Change the schema version by version, inside the open transaction. The copy comes first."""
    try:
        _copy_before(path)
    except (OSError, sqlite3.Error):
        raise DatabaseError(
            "the database has to be converted, and a copy of it cannot be made beside it first"
        ) from None
    for version in range(found, SCHEMA_VERSION):
        _run_script(conn, _read_sql(f"migrate_{version}_{version + 1}.sql"))
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise DatabaseError("the database cannot be converted: a link between its rows is broken")
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _copy_before(path: Path) -> None:
    """Copy the database as it is, with SQLite's own backup; an older copy stays."""
    name = f"{path.name}.before-v{SCHEMA_VERSION}"
    kept, number = path.with_name(name), 1
    while kept.exists():
        number += 1
        kept = path.with_name(f"{name}-{number}")
    partial_copy = kept.with_name(kept.name + ".part")
    partial_copy.unlink(missing_ok=True)
    os.close(os.open(partial_copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    # A second connection reads what is committed; the lock of the first keeps others from writing.
    source, copy = sqlite3.connect(path), sqlite3.connect(partial_copy)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    os.replace(partial_copy, kept)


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


def _read_sql(name: str) -> str:
    return resources.files(__package__).joinpath(name).read_text(encoding="utf-8")


def _read_schema() -> str:
    return _read_sql("schema.sql")


def _run_script(conn: sqlite3.Connection, script: str) -> None:
    # Not executescript: it commits the open transaction first.
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        conn.execute(statement)


def _create_schema(conn: sqlite3.Connection) -> None:
    _run_script(conn, _read_schema())
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
