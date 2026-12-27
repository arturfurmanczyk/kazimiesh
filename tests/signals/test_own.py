"""The export of Kazimiesh about itself."""

import json
import logging
import sqlite3
import time
from datetime import UTC, date, datetime, timedelta

import pytest

from kazimiesh.core.db import connect, utc_text
from kazimiesh.core.export import parse_export
from kazimiesh.core.settings import AppSettings
from kazimiesh.signals.collect import collect
from kazimiesh.signals.own import CountErrors, OwnErrors, export, path_of
from kazimiesh.signals.store import SqliteSignals

NOW = datetime(2026, 6, 10, 2, 30, tzinfo=UTC)
SECRET = "secret-shop"


class Place:
    def __init__(self, tmp_path):
        self.now = NOW - timedelta(days=60)
        self.database = tmp_path / "kazimiesh.db"
        self.conn = connect(self.database)
        self.errors = OwnErrors(self.database, lambda: self.now)
        self.errors.stopped("nothing")  # counting begins
        self.now = NOW

    def add(self, table, **values):
        self.conn.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                          tuple(values.values()))

    def fetch(self, days, error=None):
        self.add("fetches", app_id=SECRET, fetched_at=utc_text(NOW - timedelta(days=days)), row_count=0, rejected="[]", error=error)

    def export(self):
        return parse_export(export(self.conn, self.errors, "kazimiesh", self.now))

    def rows(self):
        return {(row.operation, row.error_type): row.count for row in self.export().rows if hasattr(row, "operation")}

    def errors_of(self):
        self.now += timedelta(days=1)
        return [row for row in self.export().rows if not hasattr(row, "operation")]


@pytest.fixture
def place(tmp_path):
    found = Place(tmp_path)
    yield found
    found.conn.close()


@pytest.fixture
def log(place):
    logger, handler = logging.getLogger("kazimiesh.test_own"), CountErrors(place.errors)
    logger.addHandler(handler)
    yield logger
    logger.removeHandler(handler)


def test_the_work_of_the_service_is_counted_without_a_name(place):
    for days, error in ((1, None), (1, None), (1, "exit_255"), (2, "timeout"), (2, "No such code: " + SECRET)):
        place.fetch(days, error)
    at = utc_text(NOW - timedelta(days=1))
    for job, finished, failure in (("night", at, None), ("night", None, None), ("week", at, "model_unavailable"),
                                   ("week", at, "budget_reached")):
        place.add("runs", job=job, started_at=at, finished_at=finished, failure=failure)
    for reason, ended in (("card_fix", at), ("too_small", at), ("model_overloaded", at), ("own_budget_reached", None), (None, None)):
        place.add("diagnoses", app_id=SECRET, problem_id=1, slot=at, started_at=at, ended_at=ended, reason=reason)
    assert place.rows() == {
        ("signals.fetch", None): 2, ("signals.fetch", "exit_255"): 1, ("signals.fetch", "timeout"): 1, ("signals.fetch", "other"): 1,
        ("job.night", None): 1, ("job.night", "cut_off"): 1, ("job.week", "model_unavailable"): 1, ("job.week", None): 1,
        ("diagnosis.run", None): 3, ("diagnosis.run", "model_overloaded"): 1, ("diagnosis.run", "cut_off"): 1}
    assert place.export().rejected == () and SECRET not in export(place.conn, place.errors, "kazimiesh", NOW)


def test_a_bad_fix_is_no_failure_of_the_service(place):
    place.conn.execute("PRAGMA foreign_keys = OFF")
    at = utc_text(NOW - timedelta(days=1))
    for reason, finished in (("ready", at), ("tests_fail", at), ("review_rejected", at), ("tester_failed", at), ("bad_request", at),
                             ("interrupted", None), (None, None)):
        place.add("repairs", card_id=1, order_id=0, started_at=at, finished_at=finished, reason=reason)
    for step in ("merging", "merged", "deployed", "healthy", "rolled_back", "failed"):
        place.add("release_steps", change_id=1, step=step, recorded_at=at)
    assert place.rows() == {("workshop.repair", None): 3, ("workshop.repair", "tester_failed"): 1, ("workshop.repair", "bad_request"): 1, ("workshop.repair", "cut_off"): 1,
                            ("release.run", None): 2, ("release.run", "release_failed"): 1}


def test_an_exception_is_counted_with_its_place_in_our_code_and_no_message(place, log):
    for _ in range(2):
        try:
            parse_export(SECRET)
        except ValueError as error:
            log.error("failed: %s", type(error).__name__)
    (row,) = place.errors_of()
    assert (row.error_type, row.module, row.level, row.count) == ("ExportError", "kazimiesh.core.export", "error", 2)
    assert row.code_location.startswith("kazimiesh/core/export.py:")
    assert SECRET not in str(sqlite3.connect(path_of(place.database)).execute("SELECT * FROM errors").fetchall())


def test_an_exception_given_to_the_log_counts_too(place, log):
    try:
        json.loads("{")
    except ValueError as error:
        kept = error
    log.error("failed", exc_info=kept)
    (row,) = place.errors_of()
    assert (row.error_type, row.module, row.code_location) == ("JSONDecodeError", "outside", None)


def test_only_errors_are_counted_and_a_code_of_the_caller_is_kept(place, log):
    log.warning("not counted")
    log.error("one", extra={"error_code": "git_failed"})
    log.error("two", extra={"error_code": "Not a code " + SECRET})
    assert {row.error_type for row in place.errors_of()} == {"git_failed", "logged_error"}


def test_a_strange_name_of_an_exception_is_not_passed_on(place, log):
    try:
        raise type("Shop 12345678", (Exception,), {})
    except Exception:
        log.error("x")
    assert [row.error_type for row in place.errors_of()] == ["other"]


def test_a_start_after_an_end_that_nobody_ordered(place):
    place.errors.started("service")
    place.errors.stopped("service")
    place.errors.started("service")
    assert place.errors_of() == []
    place.now = NOW
    place.errors.started("service")
    (row,) = place.errors_of()
    assert (row.error_type, row.module) == ("ended_without_a_stop", "kazimiesh.service")


def test_counting_never_stops_the_work(tmp_path, caplog):
    lost = OwnErrors(tmp_path / "nowhere" / "kazimiesh.db", lambda: NOW)
    lost.count("x", "y")
    lost.started("service")
    lost.stopped("service")
    assert lost.since() == NOW.date()
    path_of(tmp_path / "bad.db").write_text("this is no database, whatever its name says" * 50)
    OwnErrors(tmp_path / "bad.db", lambda: NOW).count("x", "y")


def test_many_kinds_of_errors_stay_few_rows(place):
    for number in range(520):
        place.errors.count("ValueError", "kazimiesh.x", f"kazimiesh/x.py:{number}")
    rows = place.errors_of()
    assert len(rows) == 501 and sum(row.count for row in rows) == 520


def test_only_days_that_were_counted_are_given(tmp_path):
    conn = connect(tmp_path / "k.db")
    time = [NOW]
    errors = OwnErrors(tmp_path / "k.db", lambda: time[0])
    errors.started("service")
    assert parse_export(export(conn, errors, "kazimiesh", NOW)).header.first_day == date(2026, 6, 9)
    time[0] = NOW + timedelta(days=5)
    header = parse_export(export(conn, errors, "kazimiesh", time[0])).header
    assert (header.first_day, header.last_day) == (date(2026, 6, 10), date(2026, 6, 14))
    time[0] = NOW + timedelta(days=80)
    header = parse_export(export(conn, errors, "kazimiesh", time[0])).header
    assert (header.last_day - header.first_day).days == 34
    conn.close()


def test_it_is_collected_like_any_other(place):
    place.fetch(1, "timeout")
    app = AppSettings("kazimiesh", "Kazimiesh", None, "x", own=True)
    result = collect(place.conn, app, SqliteSignals(place.conn), lambda: export(place.conn, place.errors, app.id, NOW), NOW)
    assert (result.error, result.row_count, result.rejected) == (None, 1, 0)


def test_a_diagnosis_that_was_told_to_stop_is_no_failure(place):
    at = utc_text(NOW - timedelta(days=1))
    place.add("diagnoses", app_id=SECRET, problem_id=1, slot=at, started_at=at, reason="interrupted")
    assert place.rows() == {}


def test_what_is_counted_elsewhere_is_not_counted_twice(place, log):
    log.error("week stopped by the budget", extra={"counted": False})
    assert place.errors_of() == []


def test_a_damaged_file_is_put_aside_and_counting_goes_on(place):
    path_of(place.database).write_text("this is no database, whatever its name says" * 50)
    place.errors.count("x", "y")
    place.errors.count("ValueError", "kazimiesh.x")
    assert [row.error_type for row in place.errors_of()][-1] == "ValueError"


def test_a_locked_file_does_not_hold_up_the_work(place):
    lock = sqlite3.connect(path_of(place.database), isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    began = time.monotonic()
    for _ in range(20):
        place.errors.count("x", "y")
    assert time.monotonic() - began < 1
    lock.execute("ROLLBACK")
    lock.close()
    place.now += timedelta(minutes=2)
    place.errors.count("x", "y")
    assert len(place.errors_of()) == 1
