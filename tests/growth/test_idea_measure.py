from datetime import UTC, date, datetime, timedelta

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.export import DailyCount, Export, ExportHeader
from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.core.types import Verdict
from kazimiesh.growth.measure import (
    LAST_DAYS,
    MIN_DAYS,
    MIN_WHOLE,
    DayValue,
    days_of,
    judge_idea,
    value_of,
)
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.growth.types import Expected, Judged, Measure, MeasureKind
from kazimiesh.signals.store import SqliteSignals

D1 = date(2026, 1, 1)
D28 = D1 + timedelta(days=27)
ADD_TO_CART = Measure(MeasureKind.ACTION_USE, "add-to-cart")
BUY = Measure(MeasureKind.STEP_SHARE, "buy", "product", "cart")
LOAD = Measure(MeasureKind.METRIC, "load-time")
SEARCH = Measure(MeasureKind.OPERATION_USE, "search.query")
SHARE_45 = Expected(BUY, 0.45)
USE_3 = Expected(ADD_TO_CART, 3)
LOAD_2S = Expected(LOAD, 2.0)


def day(n):
    return D1 + timedelta(days=n)


def share(first, last, days=28):
    return [DayValue(day(0), last, first), *(DayValue(day(n), 0, 0) for n in range(1, days))]


def uses(per_day, days):
    return [DayValue(day(n), per_day, None) for n in range(days)]


def metric(value, days=28):
    return uses(value, days)


def test_the_limits():
    assert (MIN_WHOLE, MIN_DAYS, LAST_DAYS) == (100, 7, 60)


def test_a_step_share_that_reached_its_target_helped():
    judged = judge_idea(SHARE_45, "higher", share(240, 90), share(260, 120), elapsed=28)
    assert judged.verdict == Verdict.HELPED and judged.before == 0.375 and judged.after == 120 / 260


def test_nothing_is_judged_before_its_days_are_over():
    assert judge_idea(SHARE_45, "higher", share(240, 90), share(260, 200), elapsed=27) is None


@pytest.mark.parametrize("before, after", [((99, 30), (200, 150)), ((200, 30), (99, 90))])
@pytest.mark.parametrize("elapsed, expected", [(28, None), (60, Verdict.NOT_ENOUGH_DATA)])
def test_99_visits_say_nothing(before, after, elapsed, expected):
    judged = judge_idea(SHARE_45, "higher", share(*before), share(*after), elapsed=elapsed)
    assert (None if judged is None else judged.verdict) == expected


def test_100_visits_are_enough():
    assert judge_idea(SHARE_45, "higher", share(100, 30), share(100, 50), elapsed=28).verdict == Verdict.HELPED


@pytest.mark.parametrize("elapsed, expected", [(28, None), (60, Verdict.NOT_ENOUGH_DATA)])
def test_6_days_after_say_nothing(elapsed, expected):
    judged = judge_idea(SHARE_45, "higher", share(240, 90), share(260, 120, days=6), elapsed=elapsed)
    assert (None if judged is None else judged.verdict) == expected


def test_a_metric_without_a_value_from_before_cannot_be_judged():
    assert judge_idea(LOAD_2S, "lower", [], metric(1.0), elapsed=28) is None
    judged = judge_idea(LOAD_2S, "lower", [], metric(1.0), elapsed=60)
    assert judged == Judged(Verdict.NOT_ENOUGH_DATA, None, 1.0)


@pytest.mark.parametrize("after, verdict", [
    (share(300, 134), Verdict.NO_CHANGE),  # better, short of the target
    (share(300, 75), Verdict.WORSE),  # one and a half times: 0.375 to 0.25
    (share(300, 76), Verdict.NO_CHANGE),
])
def test_a_step_share_short_of_its_target(after, verdict):
    assert judge_idea(SHARE_45, "higher", share(240, 90), after, elapsed=28).verdict == verdict


def test_a_target_that_was_reached_without_getting_better_did_not_help():
    judged = judge_idea(SHARE_45, "higher", share(200, 100), share(200, 100), elapsed=28)
    assert judged.verdict == Verdict.NO_CHANGE


def test_a_new_function_of_an_application_that_was_observed_starts_from_zero():
    assert judge_idea(USE_3, "higher", uses(0, days=28), uses(4, days=28), elapsed=28).verdict == Verdict.HELPED


@pytest.mark.parametrize("expected, before, after", [
    (USE_3, uses(0, days=6), uses(4, days=28)),
    (USE_3, [], uses(4, days=28)),
    (LOAD_2S, metric(3.0, days=6), metric(1.0)),
    (SHARE_45, share(240, 90, days=6), share(260, 200)),
])
@pytest.mark.parametrize("elapsed, verdict", [(28, None), (60, Verdict.NOT_ENOUGH_DATA)])
def test_6_days_before_say_nothing(expected, before, after, elapsed, verdict):
    better = "lower" if expected is LOAD_2S else "higher"
    judged = judge_idea(expected, better, before, after, elapsed=elapsed)
    assert (None if judged is None else judged.verdict) == verdict


def test_an_unused_function_is_told_after_60_days():
    assert judge_idea(USE_3, "higher", uses(0, days=28), uses(0, days=28), elapsed=28) is None
    assert judge_idea(USE_3, "higher", uses(0, days=28), uses(0, days=60), elapsed=60).verdict == Verdict.NO_CHANGE


def test_a_use_that_fell_is_worse_at_once():
    assert judge_idea(USE_3, "higher", uses(3, days=28), uses(2, days=28), elapsed=28).verdict == Verdict.WORSE
    assert judge_idea(USE_3, "higher", uses(2, days=28), uses(2.5, days=28), elapsed=28) is None


def test_lower_is_better_for_a_load_time():
    assert judge_idea(LOAD_2S, "lower", metric(3.0), metric(1.9), elapsed=28).verdict == Verdict.HELPED
    assert judge_idea(LOAD_2S, "lower", metric(3.0), metric(4.5), elapsed=28).verdict == Verdict.WORSE
    assert judge_idea(LOAD_2S, "lower", metric(3.0), metric(4.4), elapsed=28).verdict == Verdict.NO_CHANGE


def test_a_target_and_a_value_are_compared_exactly():
    tenth = Expected(LOAD, 0.1)
    assert judge_idea(tenth, "lower", metric(0.3), metric(0.1), elapsed=28).verdict == Verdict.HELPED


def test_the_value_of_each_kind():
    assert value_of(MeasureKind.STEP_SHARE, [DayValue(D1, 1, 4), DayValue(D28, 2, 2)]) == 0.5
    assert value_of(MeasureKind.ACTION_USE, uses(3, days=2) + uses(0, days=1)) == 2.0
    assert value_of(MeasureKind.OPERATION_USE, uses(4, days=2)) == 4.0
    assert value_of(MeasureKind.METRIC, [DayValue(D1, v, None) for v in (9, 1, 2)]) == 2.0
    for kind in MeasureKind:
        assert value_of(kind, []) is None
    assert value_of(MeasureKind.STEP_SHARE, [DayValue(D1, 0, 0)]) is None


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db")
    yield connection
    connection.close()


def observed(conn, source, first, last, *rows):
    SqliteObservations(conn).save("demo-shop", source, first, last, rows)


def step(name, when, count, device="phone"):
    return Observation(ObservationKind.STEP_COUNT, when, "buy", step=name, device=device, count=count)


def pressed(when, succeeded, device="phone"):
    return Observation(ObservationKind.ACTION_COUNT, when, "add-to-cart", device=device, count=9, succeeded=succeeded)


def loaded(when, value, device="phone"):
    return Observation(ObservationKind.METRIC, when, "load-time", device=device, value=value)


def test_days_without_an_export_are_not_days_without_use(conn):
    assert days_of(conn, "demo-shop", ADD_TO_CART, D1, D28) == []


def test_the_steps_of_a_day_are_added_up(conn):
    observed(conn, "app", D1, day(1), step("product", D1, 10), step("product", D1, 5, "computer"),
             step("cart", D1, 3), step("order", D1, 2))
    assert days_of(conn, "demo-shop", BUY, D1, D28) == [DayValue(D1, 3, 15), DayValue(day(1), 0, 0)]


def test_only_the_presses_that_succeeded_are_uses(conn):
    observed(conn, "app", D1, day(1), pressed(D1, 2), pressed(D1, 3, "computer"))
    assert days_of(conn, "demo-shop", ADD_TO_CART, D1, D28) == [DayValue(D1, 5, None), DayValue(day(1), 0, None)]


def test_a_day_that_only_another_source_saw_is_not_a_day_without_use(conn):
    observed(conn, "robot", D1, D28)
    observed(conn, "external", D1, D28, pressed(D1, 7), step("product", D1, 4))
    assert days_of(conn, "demo-shop", ADD_TO_CART, D1, D28) == []
    assert days_of(conn, "demo-shop", BUY, D1, D28) == []


def test_a_metric_has_only_the_days_with_a_value(conn):
    observed(conn, "app", D1, D28, loaded(D1, 1.0), loaded(D1, 2.0, "computer"), loaded(D1, 9.0, "other"))
    observed(conn, "external", day(1), day(1), loaded(day(1), 4.0))
    assert days_of(conn, "demo-shop", LOAD, D1, D28) == [DayValue(D1, 2.0, None), DayValue(day(1), 4.0, None)]


def export(first, last, *rows):
    header = ExportHeader("demo-shop", None, "production", datetime(2026, 3, 1, tzinfo=UTC), first, last)
    return Export(header, rows, ())


def calls(when, count, operation="search.query", error=None, channel=None):
    return DailyCount(when, None, operation, channel, error, count, None, None)


def test_the_use_of_an_operation_is_its_successful_calls_on_the_days_heard_of(conn):
    signals = SqliteSignals(conn)
    signals.save("demo-shop", export(
        D1, day(1), calls(D1, 5), calls(D1, 2, channel="web"), calls(D1, 9, error="timeout"),
        calls(D1, 4, operation="other.call")), datetime(2026, 3, 1, tzinfo=UTC))
    assert days_of(conn, "demo-shop", SEARCH, D1, D28) == [DayValue(D1, 7, None), DayValue(day(1), 0, None)]


def test_an_export_of_errors_alone_says_nothing_of_use(conn):
    SqliteSignals(conn).save("demo-shop", export(D1, D1, calls(D1, 9, error="timeout")),
                             datetime(2026, 3, 1, tzinfo=UTC))
    assert days_of(conn, "demo-shop", SEARCH, D1, D28) == []


def test_the_largest_values_do_not_stop_the_judging(conn):
    observed(conn, "app", D1, D1, loaded(D1, 1e308), loaded(D1, 1e308, "computer"))
    days = days_of(conn, "demo-shop", LOAD, D1, D28)
    assert days == [DayValue(D1, 1e308, None)] and value_of(MeasureKind.METRIC, days) == 1e308
