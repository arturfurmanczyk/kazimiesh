import json
from datetime import UTC, date, datetime, timedelta

import pytest

from kazimiesh.core.contracts import DayTotal, SignalStore
from kazimiesh.core.db import connect
from kazimiesh.core.export import SCHEMA, parse_export
from kazimiesh.core.types import Problem, ProblemKey, ProblemKind, ProblemState
from kazimiesh.signals.store import SqliteSignals

FIRST = date(2026, 1, 1)
NOW = datetime(2026, 1, 10, 3, tzinfo=UTC)


def day(n):
    return FIRST + timedelta(days=n)


def export(rows, *, first=0, last=4, version="1.0.0"):
    header = {
        "schema": SCHEMA,
        "service.name": "demo-shop",
        "deployment.environment.name": "production",
        "generated_at": f"{day(last + 1)}T02:00:00Z",
        "first_day": str(day(first)),
        "last_day": str(day(last)),
    }
    if version is not None:
        header["service.version"] = version
    lines = [header, *rows]
    return parse_export("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines))


def calls(n, count, operation="search.query", error=None, distinct=None, channel="web"):
    row = {"kind": "daily_count", "day": str(day(n)), "operation": operation, "channel": channel,
           "error.type": error, "count": count}
    if distinct is not None:
        row["distinct_items"] = distinct
    return row


def logged(n, count, error="KeyError", channel=None):
    row = {"kind": "error_count", "day": str(day(n)), "level": "error", "error.type": error,
           "module": "shop", "count": count}
    if channel:
        row["channel"] = channel
    return row


def problem(kind, **fields):
    return Problem(1, "demo-shop", ProblemKey(kind, **fields), ProblemState.QUEUED, 0)


RATE = problem(ProblemKind.ERROR_RATE, operation="search.query", error_type="internal_error")
VOLUME = problem(ProblemKind.ERROR_VOLUME, error_type="KeyError", module="shop", level="error")
WORK = problem(ProblemKind.REPEATED_WORK, operation="thumbnail.make")


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db")
    yield connection
    connection.close()


@pytest.fixture
def store(conn):
    return SqliteSignals(conn)


def dump(conn):
    return (
        [tuple(r) for r in conn.execute("SELECT app_id, day FROM covered_days ORDER BY 1, 2")],
        [tuple(r)[1:] for r in conn.execute(
            "SELECT * FROM signals ORDER BY app_id, day, kind, operation, channel, error_type")],
    )


def test_is_a_signal_store(store):
    assert isinstance(store, SignalStore)


def test_every_day_of_the_period_is_covered(store):
    store.save("demo-shop", export([calls(1, 10), calls(1, 2, error="internal_error")]), NOW)
    totals = store.totals(RATE, day(0), day(9))
    assert totals == [
        DayTotal(day(0), 0, 0, None),
        DayTotal(day(1), 12, 2, None),
        DayTotal(day(2), 0, 0, None),
        DayTotal(day(3), 0, 0, None),
        DayTotal(day(4), 0, 0, None),
    ]


def test_channels_and_other_codes_are_summed(store):
    store.save("demo-shop", export([
        calls(0, 10), calls(0, 5, channel="job"), calls(0, 2, error="internal_error"),
        calls(0, 3, error="internal_error", channel="job"), calls(0, 4, error="forbidden"),
        calls(0, 99, operation="cart.add"),
    ]), NOW)
    assert store.totals(RATE, day(0), day(0)) == [DayTotal(day(0), 24, 5, None)]


def test_without_successful_calls_the_calls_are_unknown(store):
    store.save("demo-shop", export([calls(1, 2, error="internal_error")]), NOW)
    totals = store.totals(RATE, day(0), day(1))
    assert totals == [DayTotal(day(0), None, 0, None), DayTotal(day(1), None, 2, None)]


def test_logged_errors(store):
    store.save("demo-shop", export([logged(0, 3), logged(0, 2, channel="job"), logged(1, 7, error="TypeError")]), NOW)
    assert store.totals(VOLUME, day(0), day(1)) == [
        DayTotal(day(0), None, 5, None), DayTotal(day(1), None, 0, None)]


def test_repeated_work_uses_only_rows_with_distinct_items(store):
    op = "thumbnail.make"
    store.save("demo-shop", export([
        calls(0, 60, op, distinct=6), calls(0, 10, op, error="boom", distinct=2), calls(0, 500, op, channel="job"),
    ]), NOW)
    assert store.totals(WORK, day(0), day(1)) == [
        DayTotal(day(0), 70, 10, 8), DayTotal(day(1), 0, 0, None)]


def test_two_downloads_of_the_same_period_change_nothing(conn, store):
    data = export([calls(1, 10), logged(2, 3)])
    store.save("demo-shop", data, NOW)
    before = dump(conn)
    store.save("demo-shop", data, NOW + timedelta(hours=1))
    assert dump(conn) == before
    assert conn.execute("SELECT count(*) FROM fetches").fetchone()[0] == 2


def test_days_outside_the_period_stay_and_days_inside_are_replaced(store):
    store.save("demo-shop", export([calls(0, 1), calls(2, 1), calls(4, 1)]), NOW)
    store.save("demo-shop", export([calls(3, 8)], first=2, last=5), NOW)
    totals = store.totals(RATE, day(0), day(9))
    assert [(t.day, t.calls) for t in totals] == [
        (day(0), 1), (day(1), 0), (day(2), 0), (day(3), 8), (day(4), 0), (day(5), 0)]


def test_other_applications_stay(store):
    store.save("demo-shop", export([calls(0, 5)]), NOW)
    store.save("other-app", export([calls(0, 9)]), NOW)
    assert store.totals(RATE, day(0), day(0))[0].calls == 5


def test_a_failed_save_keeps_the_old_days(conn, store):
    store.save("demo-shop", export([calls(1, 10)]), NOW)
    before = dump(conn)
    conn.execute("CREATE TRIGGER boom BEFORE INSERT ON signals WHEN NEW.count = 13"
                 " BEGIN SELECT RAISE (ABORT, 'boom'); END")
    with pytest.raises(Exception):
        store.save("demo-shop", export([calls(1, 1), calls(2, 13)]), NOW)
    assert dump(conn) == before
    assert conn.execute("SELECT count(*) FROM fetches").fetchone()[0] == 1
    assert not conn.in_transaction


def test_the_fetch_row(conn, store):
    data = export([calls(1, 10), "not json", calls(9, 1)])
    store.save("demo-shop", data, NOW)
    row = dict(conn.execute("SELECT * FROM fetches").fetchone())
    del row["id"]
    assert row == {
        "app_id": "demo-shop", "fetched_at": "2026-01-10T03:00:00Z", "service_version": "1.0.0",
        "first_day": "2026-01-01", "last_day": "2026-01-05", "row_count": 1,
        "rejected": "[3, 4]", "error": None, "observations_refused": None,
    }
    assert len(store.totals(RATE, day(0), day(4))) == 5


def test_version_first_seen(store):
    store.save("demo-shop", export([], version="1.0.0"), NOW)
    store.save("demo-shop", export([], version="1.1.0"), NOW + timedelta(days=3))
    store.save("demo-shop", export([], version="1.1.0"), NOW + timedelta(days=4))
    store.save("demo-shop", export([], version=None), NOW)
    assert store.version_first_seen("demo-shop", "1.1.0") == date(2026, 1, 13)
    assert store.version_first_seen("demo-shop", "9.9") is None
    assert store.version_first_seen("other-app", "1.0.0") is None
