"""The export of Kazimiesh about itself, in the same format as that of any other application.

It is made in the process that reads it, from the database it already has: no key, no port and no
command on the server. It holds counts, codes, and names and places from its own code, never the id of
an application, a text of a card or the message of an exception.

What the database does not know, the exceptions and the restarts, is counted in a small file beside it.
That file is no part of the database: an older version passes it over, and losing it loses only counts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kazimiesh.core.export import SCHEMA
from kazimiesh.core.version import engine_version

DAYS = 35  # as other applications are asked for
_KEPT_DAYS = 92
_REST = timedelta(minutes=1)  # after a file that did not open
MOST_KINDS = 500  # of errors on one day; more are counted as one
_PACKAGE = Path(__file__).resolve().parents[1]
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}")
_LONG_NUMBER = re.compile(r"[0-9]{7}")

# Right answers and limits, not failures: these runs count as done.
_DONE = ("no_data", "too_small", "budget_reached", "own_budget_reached")
# Of the workshop: only what is its own fault. Whether a fix was any good is no signal of this kind.
_WORKSHOP = ("tester_unavailable", "tester_failed", "workshop_failed", "git_failed", "cost_not_written",
             "copy_unreadable", "copy_exists", "commit_changed", "not_a_full_commit", "link_in_path", "bad_request")

# An end that was ordered, by a new version or by the owner, is no failure.
_NOT_ORDERED = "NOT ({} IS NULL AND reason IS 'interrupted')"

_TABLES = """
CREATE TABLE IF NOT EXISTS errors (
    day TEXT NOT NULL, error_type TEXT NOT NULL, module TEXT NOT NULL, location TEXT NOT NULL,
    count INTEGER NOT NULL, PRIMARY KEY (day, error_type, module, location));
CREATE TABLE IF NOT EXISTS running (name TEXT PRIMARY KEY, since TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS counted (since TEXT NOT NULL);
"""


def path_of(database: Path) -> Path:
    return database.with_name(database.name + ".own")


class OwnErrors:
    """The counts of errors. Every method gives up in silence: counting never stops the work."""

    def __init__(self, database: Path, clock: Callable[[], datetime]) -> None:
        self._path = path_of(database)
        self._clock = clock
        self._failed_at: datetime | None = None

    def count(self, error_type: str, module: str, location: str = "") -> None:
        now = self._clock()
        day = now.astimezone(UTC).date().isoformat()
        if self._failed_at is not None and abs(now - self._failed_at) < _REST:
            return
        try:
            with self._open() as conn:
                known = conn.execute("SELECT 1 FROM errors WHERE (day, error_type, module, location) = (?, ?, ?, ?)",
                                     (day, error_type, module, location)).fetchone()
                if not known and conn.execute(
                        "SELECT count(*) FROM errors WHERE day = ?", (day,)).fetchone()[0] >= MOST_KINDS:
                    error_type, module, location = "too_many_kinds", "kazimiesh", ""
                conn.execute("INSERT INTO errors VALUES (?, ?, ?, ?, 1) ON CONFLICT DO UPDATE SET count = count + 1",
                             (day, error_type, module, location))
            self._failed_at = None
        except (sqlite3.OperationalError, OSError):
            self._failed_at = now  # who logs an error must not wait each time
        except sqlite3.Error:
            pass

    def started(self, name: str) -> None:
        """Note a start. When the one before never ended by itself, that is an error."""
        try:
            with self._open() as conn:
                cut_off = conn.execute("SELECT 1 FROM running WHERE name = ?", (name,)).fetchone()
                conn.execute("INSERT OR REPLACE INTO running VALUES (?, ?)",
                             (name, self._clock().astimezone(UTC).isoformat()))
        except (sqlite3.Error, OSError):
            return
        if cut_off:
            self.count("ended_without_a_stop", f"kazimiesh.{name}")

    def stopped(self, name: str) -> None:
        try:
            with self._open() as conn:
                conn.execute("DELETE FROM running WHERE name = ?", (name,))
        except (sqlite3.Error, OSError):
            pass

    def since(self) -> date:
        """The first day that was counted; today when nothing was."""
        today = self._clock().astimezone(UTC).date()
        try:
            with self._open() as conn:
                return date.fromisoformat(conn.execute("SELECT min(since) FROM counted").fetchone()[0])
        except (sqlite3.Error, OSError, TypeError, ValueError):
            return today

    def between(self, first: date, last: date) -> list[tuple]:
        """Give (day, type, module, location, count). Raises sqlite3.Error or OSError."""
        with self._open() as conn:
            return conn.execute("SELECT day, error_type, module, location, count FROM errors"
                                " WHERE day BETWEEN ? AND ? ORDER BY 1, 2, 3, 4",
                                (first.isoformat(), last.isoformat())).fetchall()

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        if not self._path.exists():
            os.close(os.open(self._path, os.O_WRONLY | os.O_CREAT, 0o600))
        conn = sqlite3.connect(self._path, timeout=0.2, isolation_level=None)
        try:
            conn.execute("BEGIN IMMEDIATE")
            for statement in _TABLES.split(";"):
                conn.execute(statement)
            today = self._clock().astimezone(UTC).date()
            conn.execute("INSERT INTO counted SELECT ? WHERE NOT EXISTS (SELECT 1 FROM counted)", (today.isoformat(),))
            conn.execute("DELETE FROM errors WHERE day < ?", ((today - timedelta(days=_KEPT_DAYS)).isoformat(),))
            yield conn
            conn.execute("COMMIT")
        except sqlite3.DatabaseError as error:
            if error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CORRUPT):
                os.replace(self._path, f"{self._path}.damaged")  # the next count begins a new one
            raise
        finally:
            conn.close()


class CountErrors(logging.Handler):
    """Counts every line that is logged as an error, with the exception that is being handled then."""

    def __init__(self, errors: OwnErrors) -> None:
        super().__init__(logging.ERROR)
        self._errors = errors

    def emit(self, record: logging.LogRecord) -> None:
        if not getattr(record, "counted", True):
            return  # the caller knows that this is no failure, or that it is counted elsewhere
        try:
            error = (record.exc_info or sys.exc_info())[1]
            module, location = _place(error, record)
            self._errors.count(_error_type(error, record), module, location)
        except Exception:  # noqa: BLE001 - logging must not fail because of the count
            pass


def _error_type(error: BaseException | None, record: logging.LogRecord) -> str:
    code = getattr(record, "error_code", None)  # given by the caller, for an error that has codes
    if isinstance(code, str) and _CODE.fullmatch(code):
        name = code
    else:
        name = "logged_error" if error is None else type(error).__name__
    return name if _NAME.fullmatch(name) and not _LONG_NUMBER.search(name) else "other"


def _place(error: BaseException | None, record: logging.LogRecord) -> tuple[str, str]:
    """The last line of our own code that the exception came through, else the line that logged it."""
    places = []
    trace = error.__traceback__ if error is not None else None
    while trace is not None:
        places.append((trace.tb_frame.f_code.co_filename, trace.tb_lineno))
        trace = trace.tb_next
    for file, line in (*reversed(places), (record.pathname, record.lineno)):
        try:
            inside = Path(file).resolve().relative_to(_PACKAGE).with_suffix("")
        except (ValueError, OSError):
            continue
        return f"kazimiesh.{'.'.join(inside.parts)}", f"kazimiesh/{inside.as_posix()}.py:{line}"
    return "outside", ""


def export(conn: sqlite3.Connection, errors: OwnErrors, app_id: str, now: datetime) -> str:
    """Give the counts of the last full days."""
    last = now.astimezone(UTC).date() - timedelta(days=1)
    # Before the counting began, a day without errors would be a guess.
    first = max(min(errors.since(), last), last - timedelta(days=DAYS - 1))
    lines: list[Mapping] = [{
        "schema": SCHEMA, "service.name": app_id, "service.version": engine_version(),
        "deployment.environment.name": "production", "generated_at": f"{now.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        "first_day": first.isoformat(), "last_day": last.isoformat(),
    }]
    runs = Counter((day, operation, code) for day, operation, code in _runs(conn, first, last))
    for (day, operation, code), count in sorted(runs.items(), key=lambda item: tuple(map(str, item[0]))):
        lines.append({"kind": "daily_count", "day": day, "operation": operation, "error.type": code, "count": count})
    for day, error_type, module, location, count in errors.between(first, last):
        row = {"kind": "error_count", "day": day, "level": "error", "error.type": error_type, "module": module,
               "count": count}
        lines.append(row | ({"code.location": location} if location else {}))
    return "".join(json.dumps(line) + "\n" for line in lines)


def _runs(conn: sqlite3.Connection, first: date, last: date) -> Iterator[tuple[str, str, str | None]]:
    """Give (day, operation, code) for all that the service did, without a word about whom it was for."""
    def rows(moment: str, query: str) -> Iterator[sqlite3.Row]:
        return conn.execute(f"SELECT substr({moment}, 1, 10), {query} AND substr({moment}, 1, 10) BETWEEN ? AND ?",
                            (first.isoformat(), last.isoformat()))

    for day, error in rows("fetched_at", "error FROM fetches WHERE 1"):
        yield day, "signals.fetch", _code(error)
    for day, job, ended, failure in rows("started_at", "job, finished_at, failure FROM runs WHERE 1"):
        yield day, f"job.{job}", _code(failure if ended else "cut_off")
    for day, reason, ended in rows("started_at", "reason, ended_at FROM diagnoses"
                                   f" WHERE {_NOT_ORDERED.format('ended_at')}"):
        made = reason is not None and reason.startswith("card_")
        yield day, "diagnosis.run", None if made else _code(reason or (None if ended else "cut_off"))
    for day, reason, ended in rows("started_at", "reason, finished_at FROM repairs"
                                   f" WHERE {_NOT_ORDERED.format('finished_at')}"):
        code = _code(reason) if ended else "cut_off"
        ours = code is not None and (code in ("cut_off", *_WORKSHOP) or code.startswith("model_"))
        yield day, "workshop.repair", code if ours else None
    for day, step in rows("recorded_at", "step FROM release_steps WHERE step IN ('healthy', 'rolled_back', 'failed')"):
        yield day, "release.run", "release_failed" if step == "failed" else None


def _code(given: str | None) -> str | None:
    if given is None or given in _DONE:
        return None
    return given if _CODE.fullmatch(given) and not _LONG_NUMBER.search(given) else "other"
