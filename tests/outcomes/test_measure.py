"""Verdicts: every limit is tested on both sides."""

from datetime import date, timedelta

import pytest

from platnerz.core.contracts import DayTotal
from platnerz.core.types import ProblemKind, Promise, Verdict
from platnerz.outcomes.measure import judge

RATE = ProblemKind.ERROR_RATE
VOLUME = ProblemKind.ERROR_VOLUME
WORK = ProblemKind.REPEATED_WORK


def spread(total, days):
    """Split a total over days as evenly as whole numbers allow."""
    return [total // days + (1 if i < total % days else 0) for i in range(days)]


def rate_days(calls, errors, days=10):
    pairs = zip(spread(calls, days), spread(errors, days))
    return [DayTotal(date(2026, 1, 1) + timedelta(i), c, e, None) for i, (c, e) in enumerate(pairs)]


def volume(*errors):
    return [DayTotal(date(2026, 1, 1) + timedelta(i), None, e, None) for i, e in enumerate(errors)]


def work(*pairs):
    return [DayTotal(date(2026, 1, 1) + timedelta(i), c, 0, d) for i, (c, d) in enumerate(pairs)]


def verdict(kind, before, after, target, last_chance=False):
    result = judge(kind, before, after, Promise(target), last_chance=last_chance)
    return None if result is None else result.verdict


# error_rate


def test_one_percent_and_100_calls_after_is_not_helped():
    before = rate_days(1000, 10)
    after = rate_days(100, 0)
    assert verdict(RATE, before, after, 0.005) is None
    assert verdict(RATE, before, after, 0.005, last_chance=True) == Verdict.NOT_ENOUGH_DATA


@pytest.mark.parametrize("calls, expected", [(499, None), (500, Verdict.HELPED)])
def test_calls_needed_after_follow_the_old_rate(calls, expected):
    assert verdict(RATE, rate_days(1000, 10), rate_days(calls, 0), 0.005) == expected


@pytest.mark.parametrize("calls, expected", [(66, None), (67, Verdict.HELPED)])
def test_calls_needed_after_are_rounded_up(calls, expected):
    assert verdict(RATE, rate_days(240, 18), rate_days(calls, 0), 0.01) == expected


@pytest.mark.parametrize("calls, expected", [(29, None), (30, Verdict.HELPED)])
def test_at_least_30_calls_after(calls, expected):
    assert verdict(RATE, rate_days(40, 20), rate_days(calls, 0), 0.01) == expected


@pytest.mark.parametrize(
    "calls, errors, expected",
    [(29, 10, None), (30, 10, Verdict.HELPED), (100, 4, None), (100, 5, Verdict.HELPED)],
)
def test_before_needs_30_calls_and_5_errors(calls, errors, expected):
    assert verdict(RATE, rate_days(calls, errors), rate_days(1000, 0), 0.001) == expected


@pytest.mark.parametrize("errors, expected", [(10, Verdict.HELPED), (11, Verdict.NO_CHANGE)])
def test_promise_is_met_exactly_or_not(errors, expected):
    assert verdict(RATE, rate_days(1000, 100), rate_days(1000, errors), 0.01) == expected


@pytest.mark.parametrize("errors, expected", [(149, Verdict.NO_CHANGE), (150, Verdict.WORSE)])
def test_worse_at_one_and_a_half_times_without_float_error(errors, expected):
    # 0.1 * 1.5 is 0.15000000000000002 in floats.
    assert verdict(RATE, rate_days(1000, 100), rate_days(1000, errors), 0.01) == expected


def test_a_promise_already_met_before_the_fix_needs_a_real_fall():
    before = rate_days(1000, 60)
    assert verdict(RATE, before, rate_days(1000, 60), 0.10) == Verdict.NO_CHANGE
    assert verdict(RATE, before, rate_days(1000, 41), 0.10) == Verdict.NO_CHANGE
    assert verdict(RATE, before, rate_days(1000, 40), 0.10) == Verdict.HELPED


def test_a_promise_above_the_old_rate_cannot_turn_worse_into_helped():
    assert verdict(RATE, rate_days(100, 10), rate_days(100, 20), 0.5) == Verdict.WORSE


def test_one_outage_day_before_does_not_make_an_unchanged_rate_helped():
    before = rate_days(2800, 28, days=28) + [DayTotal(date(2026, 2, 1), 100, 100, None)]
    after = rate_days(1400, 14, days=14)
    assert verdict(RATE, before, after, 0.02) == Verdict.NO_CHANGE


def test_a_day_with_errors_but_no_call_count_still_counts_its_errors():
    after = rate_days(100, 0) + [DayTotal(date(2026, 3, 1), None, 50, None)]
    assert verdict(RATE, rate_days(1000, 100), after, 0.01) == Verdict.WORSE


def test_no_days_after_is_not_helped():
    assert verdict(RATE, rate_days(1000, 100), [], 0.01) is None
    assert verdict(VOLUME, volume(*[3] * 28), [], 1) is None
    assert verdict(WORK, work(*[(50, 5)] * 5), [], 2) is None


def test_the_judgement_carries_values_and_calls():
    result = judge(RATE, rate_days(240, 18), rate_days(100, 0), Promise(0.01), last_chance=False)
    assert (result.before_value, result.after_value) == (0.075, 0.0)
    assert (result.before_calls, result.after_calls) == (240, 100)


# error_volume


@pytest.mark.parametrize("days, expected", [(13, None), (14, Verdict.HELPED)])
def test_volume_needs_14_covered_days_after(days, expected):
    # Days that were not exported are not in the list, so they are not days without errors.
    assert verdict(VOLUME, volume(*[3] * 28), volume(*[0] * days), 1) == expected


@pytest.mark.parametrize("days, expected", [(13, None), (14, Verdict.HELPED)])
def test_volume_needs_14_covered_days_before(days, expected):
    assert verdict(VOLUME, volume(*[3] * days), volume(*[0] * 14), 1) == expected


def test_volume_needs_5_errors_before():
    before = volume(*[1] * 4 + [0] * 24)
    assert verdict(VOLUME, before, volume(*[0] * 56), 0.1, last_chance=True) == Verdict.NOT_ENOUGH_DATA


@pytest.mark.parametrize(
    "per_day, expected",
    [(5, Verdict.HELPED), (6, Verdict.NO_CHANGE), (14, Verdict.NO_CHANGE), (15, Verdict.WORSE)],
)
def test_volume_median_limits(per_day, expected):
    assert verdict(VOLUME, volume(*[10] * 28), volume(*[per_day] * 14), 5) == expected


def test_one_flood_day_does_not_change_a_median_verdict():
    before = volume(*[3] * 28)
    assert verdict(VOLUME, before, volume(*[0] * 13 + [1000]), 1) == Verdict.HELPED
    assert verdict(VOLUME, before, volume(*[3] * 13 + [1000]), 1) == Verdict.NO_CHANGE
    assert verdict(VOLUME, volume(*[3] * 27 + [1000]), volume(*[3] * 14), 1) == Verdict.NO_CHANGE


def test_repeated_flood_days_stop_a_median_helped():
    after = volume(*[0] * 8 + [100] * 6)
    assert verdict(VOLUME, volume(*[3] * 28), after, 1) == Verdict.NO_CHANGE


def test_a_median_that_flips_by_chance_is_not_helped():
    before = volume(*[1] * 15 + [0] * 13)
    after = volume(*[1] * 6 + [0] * 8)
    assert verdict(VOLUME, before, after, 0.5) == Verdict.NO_CHANGE


@pytest.mark.parametrize("days, expected", [(27, None), (28, Verdict.HELPED)])
def test_rare_errors_need_a_period_in_which_5_error_days_were_due(days, expected):
    before = volume(*[1] * 5 + [0] * 23)
    assert verdict(VOLUME, before, volume(*[0] * days), 0.05) == expected


def test_one_burst_and_then_silence_is_never_helped():
    before = volume(*[0] * 27 + [500])
    after = volume(*[0] * 56)
    assert verdict(VOLUME, before, after, 0.5, last_chance=True) == Verdict.NOT_ENOUGH_DATA


def test_a_burst_among_rare_errors_does_not_make_the_same_pace_helped():
    before = volume(*[1] * 10 + [0] * 17 + [500])
    after = volume(*[1] * 10 + [0] * 18)
    assert verdict(VOLUME, before, after, 1) == Verdict.NO_CHANGE


def test_rare_errors_compare_equally_long_periods():
    before = volume(*[1] * 10 + [0] * 18)  # 10 errors in 28 days
    assert verdict(VOLUME, before, volume(*[1] * 5 + [0] * 23), 0.2) == Verdict.HELPED
    assert verdict(VOLUME, before, volume(*[1] * 10 + [0] * 18), 0.2) == Verdict.NO_CHANGE
    assert verdict(VOLUME, before, volume(*[1] * 15 + [0] * 13), 0.2) == Verdict.WORSE


# repeated_work


@pytest.mark.parametrize("days, expected", [(2, None), (3, Verdict.HELPED)])
def test_work_needs_3_days_with_items_in_both_periods(days, expected):
    good = work(*[(50, 5)] * 3)
    assert verdict(WORK, good, work(*[(5, 5)] * days), 2) == expected
    assert verdict(WORK, work(*[(50, 5)] * days), work(*[(5, 5)] * 3), 2) == expected


def test_work_days_without_items_do_not_count():
    after = work((5, 5), (5, 5), (5, None), (5, None))
    assert verdict(WORK, work(*[(50, 5)] * 3), after, 2) is None


@pytest.mark.parametrize(
    "calls, expected",
    [(20, Verdict.HELPED), (21, Verdict.NO_CHANGE), (149, Verdict.NO_CHANGE), (150, Verdict.WORSE)],
)
def test_work_limits(calls, expected):
    assert verdict(WORK, work(*[(100, 10)] * 3), work(*[(calls, 10)] * 3), 2) == expected


def test_one_runaway_day_before_does_not_make_the_same_work_helped():
    before = work((10, 10), (10, 10), (10, 10), (10000, 1))
    assert verdict(WORK, before, work(*[(10, 10)] * 3), 2) == Verdict.NO_CHANGE


@pytest.mark.parametrize(
    "before, after, values",
    [
        # Median per covered day.
        (volume(*[3] * 27 + [1000]), volume(*[1] * 14), (3.0, 1.0)),
        # Median 0 before: mean per covered day, whatever the lengths of the periods.
        (volume(*[1] * 7 + [0] * 21), volume(*[1] * 14 + [0] * 26), (0.25, 0.35)),
    ],
)
def test_volume_values_are_always_per_day(before, after, values):
    result = judge(VOLUME, before, after, Promise(0.1), last_chance=True)
    assert (result.before_value, result.after_value) == values


def test_volume_keeps_the_median_before_when_nothing_was_exported_after():
    result = judge(VOLUME, volume(*[3] * 27 + [1000]), [], Promise(1), last_chance=True)
    assert (result.verdict, result.before_value, result.after_value) == (
        Verdict.NOT_ENOUGH_DATA, 3.0, None)
