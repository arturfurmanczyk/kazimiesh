"""The stored signals: saving an export and adding up its days."""

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.export import DailyCount, Export
from kazimiesh.core.types import Problem, ProblemKey, ProblemKind


@contextmanager
def writing(conn: sqlite3.Connection) -> Iterator[None]:
    """Make the changes all or nothing, also when the caller already holds a transaction."""
    if not conn.in_transaction:
        with transaction(conn):
            yield
        return
    conn.execute("SAVEPOINT signals")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO signals")
        conn.execute("RELEASE signals")
        raise
    conn.execute("RELEASE signals")


@dataclass(frozen=True)
class Window:
    """The covered days of one application in a period, added up for every possible problem."""

    days: tuple[date, ...]
    known: frozenset[date]  # days whose export reports successful calls
    _calls: dict  # (operation, day): all calls
    _errors: dict  # (operation, code): {day: errors}
    _logged: dict  # (code, module, location, level): {day: errors}
    _work: dict  # operation: {day: [calls, distinct items, errors]}, rows with distinct_items only

    def keys(self) -> Iterator[ProblemKey]:
        """Every problem the stored rows could be about."""
        for operation, code in self._errors:
            yield ProblemKey(ProblemKind.ERROR_RATE, operation=operation, error_type=code)
        for code, module, location, level in self._logged:
            yield ProblemKey(ProblemKind.ERROR_VOLUME, error_type=code, module=module,
                             code_location=location, level=level)
        for operation in self._work:
            yield ProblemKey(ProblemKind.REPEATED_WORK, operation=operation)

    def totals(self, key: ProblemKey) -> list[DayTotal]:
        if key.kind == ProblemKind.ERROR_RATE:
            errors = self._errors.get((key.operation, key.error_type), {})
            return [
                DayTotal(day, self._calls.get((key.operation, day), 0) if day in self.known else None,
                         errors.get(day, 0), None)
                for day in self.days
            ]
        if key.kind == ProblemKind.ERROR_VOLUME:
            logged = self._logged.get((key.error_type, key.module, key.code_location, key.level), {})
            return [DayTotal(day, None, logged.get(day, 0), None) for day in self.days]
        work = self._work.get(key.operation, {})
        totals = []
        for day in self.days:
            calls, distinct, errors = work.get(day, (0, 0, 0))
            totals.append(DayTotal(day, calls, errors, distinct or None))
        return totals


def load_window(conn: sqlite3.Connection, app_id: str, first: date, last: date) -> Window:
    period = (app_id, first.isoformat(), last.isoformat())
    covered = conn.execute(
        "SELECT day, fetch_id FROM covered_days WHERE app_id = ? AND day BETWEEN ? AND ? ORDER BY day",
        period,
    ).fetchall()
    # An export reports successful calls if any of its days still holds one.
    reporting = {
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT d.fetch_id FROM covered_days d JOIN signals s USING (app_id, day)"
            " WHERE s.kind = 'daily_count' AND s.error_type IS NULL AND d.fetch_id IN"
            " (SELECT fetch_id FROM covered_days WHERE app_id = ? AND day BETWEEN ? AND ?)",
            period,
        )
    }
    calls: dict = defaultdict(int)
    errors: dict = defaultdict(lambda: defaultdict(int))
    logged: dict = defaultdict(lambda: defaultdict(int))
    work: dict = defaultdict(lambda: defaultdict(lambda: [0, 0, 0]))
    # Added up here and not in SQL: a sum of large counts overflows in SQLite.
    for row in conn.execute("SELECT * FROM signals WHERE app_id = ? AND day BETWEEN ? AND ?", period):
        day = date.fromisoformat(row["day"])
        count = row["count"]
        if row["kind"] == "error_count":
            logged[row["error_type"], row["module"], row["code_location"], row["level"]][day] += count
            continue
        calls[row["operation"], day] += count
        if row["error_type"] is not None:
            errors[row["operation"], row["error_type"]][day] += count
        if row["distinct_items"] is not None:
            total = work[row["operation"]][day]
            total[0] += count
            total[1] += row["distinct_items"]
            total[2] += count if row["error_type"] is not None else 0
    return Window(
        days=tuple(date.fromisoformat(row["day"]) for row in covered),
        known=frozenset(date.fromisoformat(row["day"]) for row in covered if row["fetch_id"] in reporting),
        _calls=calls,
        _errors=errors,
        _logged=logged,
        _work=work,
    )


class SqliteSignals:
    """The SignalStore over the database."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, app_id: str, export: Export, fetched_at: datetime) -> None:
        header = export.header
        first, last = header.first_day, header.last_day
        with writing(self._conn):
            fetch_id = self._conn.execute(
                "INSERT INTO fetches (app_id, fetched_at, service_version, first_day, last_day,"
                " row_count, rejected, error) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (app_id, utc_text(fetched_at), header.service_version, first.isoformat(), last.isoformat(),
                 len(export.rows), json.dumps([rejected.line for rejected in export.rejected])),
            ).lastrowid
            # The rows of these days go with them.
            self._conn.execute(
                "DELETE FROM covered_days WHERE app_id = ? AND day BETWEEN ? AND ?",
                (app_id, first.isoformat(), last.isoformat()),
            )
            self._conn.executemany(
                "INSERT INTO covered_days (app_id, day, fetch_id) VALUES (?, ?, ?)",
                [(app_id, (first + timedelta(days=n)).isoformat(), fetch_id)
                 for n in range((last - first).days + 1)],
            )
            self._conn.executemany(
                "INSERT INTO signals (app_id, day, kind, hour, operation, channel, error_type, level,"
                " module, code_location, count, avg_duration_ms, distinct_items)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [_values(app_id, row) for row in export.rows],
            )

    def totals(self, problem: Problem, first: date, last: date) -> list[DayTotal]:
        return load_window(self._conn, problem.app_id, first, last).totals(problem.key)

    def latest_version(self, app_id: str) -> str | None:
        """The version that the last successful download reported."""
        found = self._conn.execute(
            "SELECT service_version FROM fetches WHERE app_id = ? AND error IS NULL ORDER BY id DESC LIMIT 1",
            (app_id,),
        ).fetchone()
        return None if found is None else found[0]

    def version_first_seen(self, app_id: str, version: str) -> date | None:
        """The day of the first download that reported this version."""
        found = self._conn.execute(
            "SELECT min(fetched_at) FROM fetches WHERE app_id = ? AND service_version = ? AND error IS NULL",
            (app_id, version),
        ).fetchone()[0]
        return None if found is None else read_utc(found).date()


def _values(app_id, row) -> tuple:
    day = row.day.isoformat()
    if isinstance(row, DailyCount):
        return (app_id, day, "daily_count", row.hour, row.operation, row.channel, row.error_type, None,
                None, None, row.count, row.avg_duration_ms, row.distinct_items)
    return (app_id, day, "error_count", row.hour, None, row.channel, row.error_type, row.level,
            row.module, row.code_location, row.count, None, None)
