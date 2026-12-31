"""Numbers per day for the charts. Only errors count, the way the diagnosis counts them.

A day that was never downloaded has no value, which is not the same as 0 errors. Days are UTC days,
as the downloads are.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from kazimiesh.core.db import read_utc
from kazimiesh.core.types import ProblemKind


class MarkKind(StrEnum):
    CARD = "card"
    DECISION = "decision"
    RELEASE = "release"
    ROLLBACK = "rollback"


_MARK_ORDER = {kind: number for number, kind in enumerate(MarkKind)}


@dataclass(frozen=True)
class Point:
    day: date
    value: int | None  # None: no data for this day


@dataclass(frozen=True)
class Mark:
    day: date
    kind: MarkKind
    card_id: int
    decision: str | None = None  # yes, no or later, for a decision


@dataclass(frozen=True)
class Series:
    points: tuple[Point, ...]  # one for every day of the period, the oldest first
    marks: tuple[Mark, ...]
    kind: ProblemKind | None = None  # of a card's problem; repeated_work counts repeated calls, not errors


def app_series(
    conn: sqlite3.Connection, app_id: str, *, last: date, days: int = 30, expected: Collection[str] = ()
) -> Series:
    """Errors per day of one application: failed calls and logged errors.

    `expected` are the codes the settings call correct behaviour (`AppSettings.expected_codes`). The
    diagnosis takes them for a problem only when they rise, so they would only hide the real ones here.
    """
    first = _first(last, days)
    skip = ""
    if expected:
        skip = f" AND (error_type IS NULL OR error_type NOT IN ({', '.join('?' * len(expected))}))"
    # total() and not sum(): large counts overflow sum().
    rows = conn.execute(
        "SELECT day, total(count) FROM signals WHERE app_id = ? AND day BETWEEN ? AND ?"
        f" AND (kind = 'error_count' OR error_type IS NOT NULL){skip} GROUP BY day",
        (app_id, first.isoformat(), last.isoformat(), *expected))
    counted = {day: int(value) for day, value in rows}
    return Series(_points(conn, app_id, first, last, counted), _marks(conn, first, last, "c.app_id", app_id))


def problem_series(conn: sqlite3.Connection, card_id: int, *, last: date, days: int = 30) -> Series:
    """The problem of one card, day by day; LookupError when there is no such card."""
    first = _first(last, days)
    problem = conn.execute(
        "SELECT p.app_id, p.kind, p.operation, p.error_type, p.module, p.code_location, p.level"
        " FROM cards c JOIN problems p ON p.id = c.problem_id WHERE c.id = ?", (card_id,)).fetchone()
    if problem is None:
        raise LookupError("card_unknown")
    kind = ProblemKind(problem["kind"])
    period = (problem["app_id"], first.isoformat(), last.isoformat())
    where = "FROM signals WHERE app_id = ? AND day BETWEEN ? AND ?"
    if kind == ProblemKind.ERROR_RATE:
        rows = conn.execute(
            f"SELECT day, total(count) {where} AND kind = 'daily_count' AND operation = ? AND error_type = ?"
            " GROUP BY day", (*period, problem["operation"], problem["error_type"]))
    elif kind == ProblemKind.ERROR_VOLUME:
        rows = conn.execute(
            f"SELECT day, total(count) {where} AND kind = 'error_count' AND error_type IS ? AND module IS ?"
            " AND code_location IS ? AND level IS ? GROUP BY day",
            (*period, problem["error_type"], problem["module"], problem["code_location"], problem["level"]))
    else:
        # As the queue: calls above one per item. NULL when calls came but nothing says for how many items.
        rows = conn.execute(
            "SELECT day, CASE WHEN count(distinct_items) = 0 THEN NULL"
            "  ELSE total(CASE WHEN distinct_items IS NOT NULL THEN count - distinct_items END) END"
            f" {where} AND kind = 'daily_count' AND operation = ? GROUP BY day", (*period, problem["operation"]))
    counted = {day: None if value is None else int(value) for day, value in rows}
    return Series(_points(conn, problem["app_id"], first, last, counted),
                  _marks(conn, first, last, "c.id", card_id), kind)


def _first(last: date, days: int) -> date:
    if days < 1:
        raise ValueError("days_invalid")
    return last - timedelta(days=days - 1)


def _points(conn: sqlite3.Connection, app_id: str, first: date, last: date, counted: dict) -> tuple[Point, ...]:
    covered = {row[0] for row in conn.execute(
        "SELECT day FROM covered_days WHERE app_id = ? AND day BETWEEN ? AND ?",
        (app_id, first.isoformat(), last.isoformat()))}
    every = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return tuple(Point(day, counted.get(day.isoformat(), 0) if day.isoformat() in covered else None)
                 for day in every)


def _marks(conn: sqlite3.Connection, first: date, last: date, column: str, value: object) -> tuple[Mark, ...]:
    """`column` is one of the two names given above, never text from outside."""
    marks = [Mark(read_utc(row["created_at"]).date(), MarkKind.CARD, row["id"]) for row in conn.execute(
        f"SELECT c.id, c.created_at FROM cards c WHERE {column} = ?", (value,))]
    marks += [
        Mark(read_utc(row["decided_at"]).date(), MarkKind.DECISION, row["card_id"], row["decision"])
        for row in conn.execute(
            "SELECT d.card_id, d.decision, d.decided_at FROM decisions d JOIN cards c ON c.id = d.card_id"
            f" WHERE {column} = ?", (value,))
    ]
    marks += _releases(conn, column, value)
    return tuple(sorted((mark for mark in marks if first <= mark.day <= last),
                        key=lambda mark: (mark.day, _MARK_ORDER[mark.kind], mark.card_id)))


def _releases(conn: sqlite3.Connection, column: str, value: object) -> set[Mark]:
    """Every day a fix went out and every day one was taken back: both explain what the numbers did."""
    kinds = {"healthy": MarkKind.RELEASE, "rolled_back": MarkKind.ROLLBACK}
    marks = {Mark(read_utc(row["recorded_at"]).date(), kinds[row["step"]], row["card_id"]) for row in conn.execute(
        "SELECT c.id AS card_id, s.step, s.recorded_at FROM release_steps s"
        " JOIN changes ch ON ch.id = s.change_id JOIN cards c ON c.id = ch.card_id"
        f" WHERE {column} = ? AND s.step IN ('healthy', 'rolled_back')", (value,))}
    # A release the owner recorded or that was recognised has no step.
    rows = conn.execute(
        "SELECT c.id, c.release_day, (SELECT min(fetched_at) FROM fetches f WHERE f.app_id = c.app_id"
        " AND f.service_version = c.release_version AND f.error IS NULL) AS first_seen"
        f" FROM cards c WHERE {column} = ? AND (c.release_day IS NOT NULL OR c.release_version IS NOT NULL)", (value,))
    for row in rows:
        if row["release_day"] is not None:
            marks.add(Mark(date.fromisoformat(row["release_day"]), MarkKind.RELEASE, row["id"]))
        elif row["first_seen"] is not None:
            marks.add(Mark(read_utc(row["first_seen"]).date(), MarkKind.RELEASE, row["id"]))
    return marks
