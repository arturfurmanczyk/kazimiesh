"""Verdicts: every limit is tested on both sides."""

from dataclasses import replace
from datetime import date, timedelta

import pytest

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.types import ProblemKind, Promise, Verdict
from kazimiesh.outcomes.measure import judge

RATE = ProblemKind.ERROR_RATE
VOLUME = ProblemKind.ERROR_VOLUME
WORK = ProblemKind.REPEATED_WORK
RELEASE = date(2026, 3, 5)


def spread(total, days):
    """Split a total evenly over days, so that both weeks before a release get their share."""
    return [total * (i + 1) // days - total * i // days for i in range(days)]


def rate_days(calls, errors, days=14):
    pairs = zip(spread(calls, days), spread(errors, days))
    return [DayTotal(RELEASE, c, e, None) for c, e in pairs]


def volume(*errors):
    return [DayTotal(RELEASE, None, e, None) for e in errors]


def work(*pairs):
    return [DayTotal(RELEASE, c, 0, d) for c, d in pairs]


def judged(kind, before, after, target, last_chance=False):
    """Judge with `before` ending the day before the release and `after` starting after it."""
    before = [replace(d, day=RELEASE - timedelta(len(before) - i)) for i, d in enumerate(before)]
    after = [replace(d, day=RELEASE + timedelta(i + 1)) for i, d in enumerate(after)]
    return judge(kind, before, after, Promise(target), release_day=RELEASE,
                 last_chance=last_chance)


def verdict(kind, before, after, target, last_chance=False):
    result = judged(kind, before, after, target, last_chance)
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


def test_a_promise_already_met_before_the_fix_shows_nothing():
    before = rate_days(1000, 60)
    assert verdict(RATE, before, rate_days(1000, 0), 0.10) is None
    assert verdict(RATE, before, rate_days(1000, 0), 0.10, last_chance=True) == (
        Verdict.NOT_ENOUGH_DATA)
    assert verdict(RATE, before, rate_days(1000, 90), 0.10) == Verdict.WORSE


def test_a_promise_above_the_old_rate_cannot_turn_worse_into_helped():
    assert verdict(RATE, rate_days(100, 10), rate_days(100, 20), 0.5) == Verdict.WORSE


def test_days_with_unknown_calls_are_left_out_of_both_periods():
    unknown = [DayTotal(RELEASE, None, 8, None)] * 14
    unchanged = rate_days(240 * 14, 8 * 14)
    # Success counts unknown before the release, nothing fixed: not 100% errors before.
    assert verdict(RATE, unknown, unchanged, 0.05, last_chance=True) == Verdict.NOT_ENOUGH_DATA
    assert verdict(RATE, unknown + unchanged, unchanged, 0.02) == Verdict.NO_CHANGE
    after = rate_days(1000, 0, days=7) + [DayTotal(RELEASE, None, 0, None)] * 7
    assert judged(RATE, unchanged, after, 0.02).after_calls == 1000


def test_errors_with_unknown_calls_after_the_release_rule_out_helped():
    # Perhaps every call failed on that day.
    after = rate_days(1000, 0) + [DayTotal(RELEASE, None, 50, None)]
    assert verdict(RATE, rate_days(1000, 100), after, 0.01) is None
    assert verdict(RATE, rate_days(1000, 100), after, 0.01, last_chance=True) == (
        Verdict.NOT_ENOUGH_DATA)


def test_no_days_after_is_not_helped():
    assert verdict(RATE, rate_days(1000, 100), [], 0.01) is None
    assert verdict(VOLUME, volume(*[3] * 28), [], 1) is None
    assert verdict(WORK, work(*[(50, 5)] * 5), [], 2) is None


def test_the_judgement_carries_values_and_calls():
    result = judged(RATE, rate_days(240, 18), rate_days(100, 0), 0.01)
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
    before = volume(*spread(4, 28))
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


def test_a_median_of_zero_after_does_not_hide_a_mean_above_the_promise():
    after = volume(*[16, 0, 16, 0, 16, 0, 0] * 2)
    assert verdict(VOLUME, volume(*[10] * 28), after, 1) == Verdict.NO_CHANGE


@pytest.mark.parametrize("days, expected", [(27, None), (28, Verdict.HELPED)])
def test_rare_errors_need_a_period_in_which_5_error_days_were_due(days, expected):
    before = volume(*spread(5, 28))
    assert verdict(VOLUME, before, volume(*[0] * days), 0.05) == expected


def test_one_burst_and_then_silence_is_never_helped():
    before = volume(*[0] * 27 + [500])
    after = volume(*[0] * 56)
    assert verdict(VOLUME, before, after, 0.5, last_chance=True) == Verdict.NOT_ENOUGH_DATA


def test_rare_errors_compare_equally_long_periods():
    before = volume(*spread(10, 28))
    assert verdict(VOLUME, before, volume(*spread(5, 28)), 0.2) == Verdict.HELPED
    assert verdict(VOLUME, before, volume(*spread(10, 28)), 0.2) == Verdict.NO_CHANGE
    assert verdict(VOLUME, before, volume(*spread(15, 28)), 0.2) == Verdict.WORSE


# repeated_work


@pytest.mark.parametrize("days, expected", [(2, None), (3, Verdict.HELPED)])
def test_work_needs_3_days_with_items_before(days, expected):
    # Days 0, 13 and 7 have a count of items, so both weeks have one.
    counted = (0, 13, 7)[:days]
    before = work(*[(50, 5 if i in counted else None) for i in range(14)])
    assert verdict(WORK, before, work(*[(5, 5)] * 7), 2) == expected


def test_work_days_without_items_do_not_count():
    after = work(*[(5, 5)] * 6 + [(5, None)] * 4)
    assert verdict(WORK, work(*[(50, 5)] * 14), after, 2) is None


@pytest.mark.parametrize(
    "calls, expected",
    [(20, Verdict.HELPED), (21, Verdict.NO_CHANGE), (149, Verdict.NO_CHANGE), (150, Verdict.WORSE)],
)
def test_work_limits(calls, expected):
    assert verdict(WORK, work(*[(100, 10)] * 14), work(*[(calls, 10)] * 7), 2) == expected


# every kind


@pytest.mark.parametrize("days, expected", [(6, None), (7, Verdict.HELPED)])
def test_7_covered_days_after_before_any_verdict(days, expected):
    assert verdict(RATE, rate_days(3360, 266), rate_days(1440, 0, days=days), 0.01) == expected
    assert verdict(WORK, work(*[(50, 5)] * 14), work(*[(5, 5)] * days), 2) == expected
    worse = rate_days(1440, 400, days=days)
    assert verdict(RATE, rate_days(3360, 266), worse, 0.01) == (expected and Verdict.WORSE)


@pytest.mark.parametrize("week", [1, 2])
def test_a_week_without_covered_days_before_the_release_rules_out_helped(week):
    before = [DayTotal(RELEASE - timedelta(i), None, 9, None) for i in range(28, 0, -1)
              if not 7 * (week - 1) < i <= 7 * week]
    after = [DayTotal(RELEASE + timedelta(i), None, 0, None) for i in range(1, 15)]
    result = judge(VOLUME, before, after, Promise(1), release_day=RELEASE, last_chance=True)
    assert result.verdict == Verdict.NOT_ENOUGH_DATA


def first_verdict(kind, before_day, after_day, target):
    """Judge every day from the 14th to the 56th, as the runs do."""
    before = [DayTotal(RELEASE, *before_day(i)) for i in range(28)]
    for days in range(14, 57):
        after = [DayTotal(RELEASE, *after_day(i)) for i in range(days)]
        result = verdict(kind, before, after, target, last_chance=days == 56)
        if result:
            return result


@pytest.mark.parametrize(
    "kind, before_day, after_day, target",
    [
        (RATE, lambda i: (240, 19, None), lambda i: (240, 0, None), 0.01),
        (VOLUME, lambda i: (None, 6000 + 1000 * (i % 7), None), lambda i: (None, 3, None), 10),
        (VOLUME, lambda i: (None, 200 if i % 7 == 0 else 0, None), lambda i: (None, 0, None), 0),
        (WORK, lambda i: (320, 0, 10), lambda i: (10, 0, 10), 2),
        (RATE, lambda i: (5, 1, None), lambda i: (5, 0, None), 0.05),
    ],
    ids=["rate", "large volume", "weekly errors", "repeated work", "small rate"],
)
def test_an_honest_fix_is_helped(kind, before_day, after_day, target):
    assert first_verdict(kind, before_day, after_day, target) == Verdict.HELPED


@pytest.mark.parametrize("last, expected", [(22, Verdict.NOT_ENOUGH_DATA), (23, Verdict.HELPED)])
def test_the_days_above_the_promise_must_span_5_days(last, expected):
    # Day 19 is in the first week before the release, days 22 and 23 are in the second.
    above = (19, last)
    cases = [
        (RATE, lambda i: (100, 100 if i in above else 1, None), lambda i: (100, 1, None), 0.02),
        (WORK, lambda i: (320 if i in above else 20, 0, 10), lambda i: (20, 0, 10), 3),
        (VOLUME, lambda i: (None, 500 if i in above else int(i % 3 == 0), None),
         lambda i: (None, int(i % 3 == 0), None), 1),
    ]
    for kind, before_day, after_day, target in cases:
        assert first_verdict(kind, before_day, after_day, target) == expected, kind


@pytest.mark.parametrize("length", [2, 3, 4])
@pytest.mark.parametrize("start", [3, 10, 15, 18, 19, 20, 22, 24])
def test_an_incident_that_ended_by_itself_is_never_helped(start, length):
    incident = range(start, start + length)
    cases = [
        (RATE, lambda i: (100, 100 if i in incident else 1, None), lambda i: (100, 1, None), 0.02),
        (WORK, lambda i: (320 if i in incident else 20, 0, 10), lambda i: (20, 0, 10), 3),
        (VOLUME, lambda i: (None, 500 if i in incident else int(i % 3 == 0), None),
         lambda i: (None, int(i % 3 == 0), None), 1),
    ]
    for kind, before_day, after_day, target in cases:
        assert first_verdict(kind, before_day, after_day, target) != Verdict.HELPED, kind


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
    result = judged(VOLUME, before, after, 0.1, last_chance=True)
    assert (result.before_value, result.after_value) == values


def test_volume_keeps_the_median_before_when_nothing_was_exported_after():
    result = judged(VOLUME, volume(*[3] * 27 + [1000]), [], 1, last_chance=True)
    assert (result.verdict, result.before_value, result.after_value) == (
        Verdict.NOT_ENOUGH_DATA, 3.0, None)
