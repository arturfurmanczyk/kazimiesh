"""The value of the measure of an idea, and whether the change helped. No model has a say here."""

import sqlite3
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from statistics import median
from typing import Literal

from kazimiesh.core.observations import ObservationKind
from kazimiesh.core.types import Verdict
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.growth.types import Expected, Judged, Measure, MeasureKind
from kazimiesh.signals.store import load_window

MIN_WHOLE = 100  # entries into the first step, in each of the two periods
MIN_DAYS = 7  # days with data before the change, and as many after it
LAST_DAYS = 60  # after so long there is a verdict, whatever there is to go on
BEFORE_DAYS = 28  # as for the fix of a card
_WORSE = Fraction(3, 2)
_USES = (MeasureKind.ACTION_USE, MeasureKind.OPERATION_USE)


@dataclass(frozen=True)
class DayValue:
    day: date
    part: float
    whole: int | None  # only for a share of a path: entries into its first step


def days_of(conn: sqlite3.Connection, app_id: str, measure: Measure, first: date, last: date) -> list[DayValue]:
    """The measure day by day, for the days that were heard of only: missing data is not zero use."""
    observations = SqliteObservations(conn)
    if measure.kind == MeasureKind.METRIC:
        values: defaultdict[date, list[Fraction]] = defaultdict(list)
        for row in observations.rows(app_id, ObservationKind.METRIC, measure.name, first, last):
            values[row.day].append(Fraction(str(row.value)))
        # Without counts the splits of a day cannot be weighed, so the middle one stands for it.
        # As fractions, because the middle of two very large floats is infinite.
        return [DayValue(day, float(median(found)), None) for day, found in sorted(values.items())]
    if measure.kind == MeasureKind.OPERATION_USE:
        return _operation(conn, app_id, measure.name, first, last)
    # Steps and buttons are counted by the application itself. A day that only a robot or an outside
    # service spoke of would read as one without any use.
    days = observations.covered(app_id, first, last, source="app")
    share = measure.kind == MeasureKind.STEP_SHARE
    kind = ObservationKind.STEP_COUNT if share else ObservationKind.ACTION_COUNT
    parts: defaultdict[date, int] = defaultdict(int)
    wholes: defaultdict[date, int] = defaultdict(int)
    for row in observations.rows(app_id, kind, measure.name, first, last, source="app"):
        if not share:
            parts[row.day] += row.succeeded
            continue
        if row.step == measure.first:
            wholes[row.day] += row.count
        if row.step == measure.last:
            parts[row.day] += row.count
    return [DayValue(day, parts[day], wholes[day] if share else None) for day in days]


def _operation(conn: sqlite3.Connection, app_id: str, operation: str, first: date, last: date) -> list[DayValue]:
    window = load_window(conn, app_id, first, last)
    counts: defaultdict[str, int] = defaultdict(int)
    # Added up here and not in SQL: a sum of large counts overflows in SQLite.
    for row in conn.execute(
        "SELECT day, count FROM signals WHERE app_id = ? AND kind = 'daily_count' AND operation = ?"
        " AND error_type IS NULL AND day BETWEEN ? AND ?",
        (app_id, operation, first.isoformat(), last.isoformat()),
    ):
        counts[row["day"]] += row["count"]
    # Only days whose export reports successful calls at all.
    return [DayValue(day, counts[day.isoformat()], None) for day in window.days if day in window.known]


def too_few_entries(conn: sqlite3.Connection, app_id: str, measure: Measure, today: date) -> int | None:
    """The entries of a share of a path before a release of today, when they are too few to judge by."""
    if measure.kind != MeasureKind.STEP_SHARE:
        return None
    whole = _whole(days_of(conn, app_id, measure, today - timedelta(days=BEFORE_DAYS), today - timedelta(days=1)))
    return None if whole >= MIN_WHOLE else whole


def value_of(kind: MeasureKind, days: Sequence[DayValue]) -> float | None:
    return _float(_exact(kind, days))


def _exact(kind: MeasureKind, days: Sequence[DayValue]) -> Fraction | None:
    if not days:
        return None
    # Through text, so that 0.1 of an export and 0.1 of a target are the same number.
    parts = [Fraction(str(day.part)) for day in days]
    if kind == MeasureKind.METRIC:
        return median(parts)
    whole = _whole(days) if kind == MeasureKind.STEP_SHARE else len(days)
    return sum(parts) / whole if whole else None


def _whole(days: Sequence[DayValue]) -> int:
    return sum(day.whole or 0 for day in days)


def _float(value: Fraction | None) -> float | None:
    return None if value is None else float(value)


def judge_idea(expected: Expected, better: Literal["lower", "higher"], before: Sequence[DayValue],
               after: Sequence[DayValue], *, elapsed: int) -> Judged | None:
    """The verdict `elapsed` days after the release, or None while it is too early to give one."""
    if elapsed < expected.days:
        return None
    kind = expected.measure.kind
    was, now = _exact(kind, before), _exact(kind, after)

    def judged(verdict: Verdict) -> Judged:
        return Judged(verdict, _float(was), _float(now))

    # A new function of an application that was observed has its days before, with zeros.
    too_little = (
        min(len(before), len(after)) < MIN_DAYS or now is None
        or (kind == MeasureKind.STEP_SHARE and min(_whole(before), _whole(after)) < MIN_WHOLE)
        or (kind == MeasureKind.METRIC and was is None)
    )
    if too_little:
        return judged(Verdict.NOT_ENOUGH_DATA) if elapsed >= LAST_DAYS else None
    # Turned so that more is always better.
    sign = 1 if better == "higher" else -1
    reached = sign * (now - Fraction(str(expected.target))) >= 0
    if reached and (was is None or sign * (now - was) > 0):
        return judged(Verdict.HELPED)
    if was is not None and sign * (now - was) < 0 and max(was, now) >= _WORSE * min(was, now):
        return judged(Verdict.WORSE)
    if kind in _USES and elapsed < LAST_DAYS:
        return None  # people may still find it
    return judged(Verdict.NO_CHANGE)
