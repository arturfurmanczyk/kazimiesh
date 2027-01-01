"""Keeping observations: only names that the profile knows, and each source apart."""

import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import astuple
from datetime import date, timedelta

from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.core.profiles import Profile
from kazimiesh.signals.store import writing

MAX_OBSERVATIONS = 5_000  # of one export; more are refused as a whole


def accept(app_id: str, profile: Profile | None, rows: Sequence[Observation]) -> tuple[list[Observation], Counter[str]]:
    """The rows whose names the profile holds for this application, and why the others were not kept."""
    refused: Counter[str] = Counter()
    if profile is None:
        if rows:
            refused["no_profile"] = len(rows)
        return [], refused
    paths = {path.id: path.steps for path in profile.paths if path.app_id == app_id}
    actions = {action for part, action in profile.actions if part == app_id}
    areas = {metric.id: metric.areas for metric in profile.metrics if metric.app_id == app_id}

    def known(row: Observation) -> bool:
        if row.kind == ObservationKind.STEP_COUNT:
            return row.step in paths.get(row.name, ())
        if row.kind == ObservationKind.ACTION_COUNT:
            return row.name in actions
        if row.kind == ObservationKind.METRIC:
            return row.name in areas and (row.area is None or row.area in areas[row.name])
        if row.kind == ObservationKind.FEEDBACK_COUNT:
            return row.name in profile.feedback
        return False  # the checks of a robot, which no profile names yet

    kept = [row for row in rows if known(row)]
    # Under a reason of their own: an unknown name means a renamed button or step, and a check does not.
    checks = sum(row.kind == ObservationKind.CHECK_RESULT for row in rows)
    if checks:
        refused["not_kept_yet"] = checks
    if len(rows) - len(kept) > checks:
        refused["unknown_name"] = len(rows) - len(kept) - checks
    return kept, refused


class SqliteObservations:
    """The observations in the database, with the days that were heard of."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, app_id: str, source: str, first: date, last: date, rows: Sequence[Observation]) -> None:
        """Put these rows in place of what this source said of these days."""
        with writing(self._conn):
            # The rows of these days go with them.
            self._conn.execute(
                "DELETE FROM observed_days WHERE app_id = ? AND source = ? AND day BETWEEN ? AND ?",
                (app_id, source, first.isoformat(), last.isoformat()),
            )
            self._conn.executemany(
                "INSERT INTO observed_days (app_id, source, day) VALUES (?, ?, ?)",
                [(app_id, source, (first + timedelta(days=n)).isoformat()) for n in range((last - first).days + 1)],
            )
            self._conn.executemany(
                "INSERT INTO observations (app_id, source, kind, day, name, hour, step, area, device, outcome,"
                " count, succeeded, value, duration_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(app_id, source, row.kind, row.day.isoformat(), *astuple(row)[2:]) for row in rows],
            )

    def covered(self, app_id: str, first: date, last: date, *, source: str | None = None) -> list[date]:
        """The days that a source, or any, has said something about."""
        found = self._conn.execute(
            "SELECT DISTINCT day FROM observed_days WHERE app_id = ? AND day BETWEEN ? AND ?"
            " AND source = coalesce(?, source) ORDER BY day",
            (app_id, first.isoformat(), last.isoformat(), source),
        )
        return [date.fromisoformat(row[0]) for row in found]

    def counted_paths(self, app_id: str, first: date, last: date) -> bool:
        """Whether the application counted a step or a button; metrics alone show no paths."""
        return self._conn.execute(
            "SELECT 1 FROM observations WHERE app_id = ? AND source = 'app' AND day BETWEEN ? AND ?"
            " AND kind IN (?, ?) LIMIT 1",
            (app_id, first.isoformat(), last.isoformat(), ObservationKind.STEP_COUNT, ObservationKind.ACTION_COUNT),
        ).fetchone() is not None

    def rows(self, app_id: str, kind: ObservationKind, name: str, first: date, last: date,
             *, source: str | None = None) -> list[Observation]:
        found = self._conn.execute(
            "SELECT * FROM observations WHERE app_id = ? AND day BETWEEN ? AND ? AND source = coalesce(?, source)"
            " AND kind = ? AND name = ? ORDER BY day, id",
            (app_id, first.isoformat(), last.isoformat(), source, kind, name),
        )
        return [
            Observation(ObservationKind(row["kind"]), date.fromisoformat(row["day"]), row["name"], row["hour"],
                        row["step"], row["area"], row["device"], row["outcome"], row["count"], row["succeeded"],
                        row["value"], row["duration_ms"])
            for row in found
        ]
