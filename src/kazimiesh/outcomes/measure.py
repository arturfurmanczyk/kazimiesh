"""Compare the days before and after a release. Pure functions, exact arithmetic.

The value of a period:
- error_rate: errors / calls, over the days whose calls are known;
- repeated_work: calls / distinct items, over the days that count items;
- error_volume: the median of errors per day, or the mean per day when the median before is 0.

Enough data, without which there is no verdict:
- every kind: 7 covered days after;
- error_rate: 30 calls and 5 errors before; after, 30 calls and so many that the old rate
  would have brought 5 errors;
- error_volume: 5 errors and 14 days before, 14 days after; with a median of 0 before, so many
  days after that at the old share of days with errors 5 of them were due;
- repeated_work: 3 days before.

Helped: the value after is within the promise and below the value before, and
- the problem was alive right before the release: in each of the last two weeks before it the
  value was above the promise (for error_volume the mean per day), and the days above it in
  those two weeks span at least 5 days, from the first to the last;
- error_rate: no day after has errors with unknown calls;
- error_volume with a median: the mean per day after, without its worst day, is within the
  promise too.
Worse: the value after is 1.5 times the value before or more.
Otherwise no change. But when the problem was not alive, or errors after have unknown calls,
the result is not enough data: the fix cannot be blamed.

The numbers cannot tell a fix from an application that is switched off or unused.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from fractions import Fraction
from math import ceil
from statistics import median

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.types import ProblemKind, Promise, Verdict

MIN_AFTER_DAYS = 7
MIN_CALLS = 30
MIN_ERRORS = 5
MIN_VOLUME_DAYS = 14  # in each period
MIN_EXPECTED_ERROR_DAYS = 5  # for errors that come on less than every other day
MIN_WORK_DAYS = 3
MIN_ALIVE_SPAN = 5  # days; a short incident is not a lasting problem

_WORSE = Fraction(3, 2)


@dataclass(frozen=True)
class Judgement:
    verdict: Verdict
    before_value: float | None
    after_value: float | None
    before_calls: int | None
    after_calls: int | None


@dataclass(frozen=True)
class _Comparison:
    enough: bool
    before: Fraction | None
    after: Fraction | None
    value: Callable[[Sequence[DayTotal]], Fraction | None]  # of one week before the release
    before_calls: int | None = None
    after_calls: int | None = None
    hidden_errors: bool = False  # errors after that the value does not include
    spikes_fit: bool = True  # what a median leaves out is within the promise too


def judge(
    kind: ProblemKind,
    before: Sequence[DayTotal],
    after: Sequence[DayTotal],
    promise: Promise,
    *,
    release_day: date,
    last_chance: bool,
) -> Judgement | None:
    """Give the verdict, or None to wait longer.

    `before` and `after` hold covered days only: a day that was not exported is absent.
    """
    target = Fraction(str(promise.target))
    if kind == ProblemKind.ERROR_RATE:
        found = _rate(before, after)
    elif kind == ProblemKind.ERROR_VOLUME:
        found = _volume(before, after, target)
    else:
        found = _work(before, after)

    verdict = None
    if found.enough:
        can_show = not found.hidden_errors and _alive(before, release_day, found.value, target)
        if can_show and found.spikes_fit and found.after <= target and found.after < found.before:
            verdict = Verdict.HELPED
        elif found.after >= found.before * _WORSE:
            verdict = Verdict.WORSE
        elif can_show:
            verdict = Verdict.NO_CHANGE
    if verdict is None:
        if not last_chance:
            return None
        verdict = Verdict.NOT_ENOUGH_DATA
    return Judgement(
        verdict,
        None if found.before is None else float(found.before),
        None if found.after is None else float(found.after),
        found.before_calls,
        found.after_calls,
    )


def _alive(
    before: Sequence[DayTotal],
    release_day: date,
    value: Callable[[Sequence[DayTotal]], Fraction | None],
    target: Fraction,
) -> bool:
    for week in (2, 1):
        first = release_day - timedelta(days=7 * week)
        found = value([d for d in before if first <= d.day < first + timedelta(days=7)])
        if found is None or found <= target:
            return False
    # Each day alone, so that an incident across the border of the two weeks does not count twice.
    above = [
        d.day
        for d in before
        if d.day >= release_day - timedelta(days=14) and (value([d]) or 0) > target
    ]
    return (max(above) - min(above)).days + 1 >= MIN_ALIVE_SPAN


def _ratio(part: int, whole: int) -> Fraction | None:
    return Fraction(part, whole) if whole else None


def _calls_and_errors(days: Sequence[DayTotal]) -> tuple[int, int, int]:
    """Days, calls and errors of the days whose calls are known."""
    known = [d for d in days if d.calls is not None]
    # A day with errors has at least that many calls.
    return len(known), sum(max(d.calls, d.errors) for d in known), sum(d.errors for d in known)


def _error_rate(days: Sequence[DayTotal]) -> Fraction | None:
    _, calls, errors = _calls_and_errors(days)
    return _ratio(errors, calls)


def _rate(before: Sequence[DayTotal], after: Sequence[DayTotal]) -> _Comparison:
    _, old_calls, old_errors = _calls_and_errors(before)
    new_days, new_calls, new_errors = _calls_and_errors(after)
    enough = (
        new_days >= MIN_AFTER_DAYS
        and old_calls >= MIN_CALLS
        and old_errors >= MIN_ERRORS
        and new_calls >= max(MIN_CALLS, ceil(Fraction(MIN_ERRORS * old_calls, old_errors)))
    )
    return _Comparison(
        enough,
        _ratio(old_errors, old_calls),
        _ratio(new_errors, new_calls),
        _error_rate,
        before_calls=old_calls,
        after_calls=new_calls,
        hidden_errors=any(d.calls is None and d.errors for d in after),
    )


def _errors_per_day(days: Sequence[DayTotal]) -> Fraction | None:
    return _ratio(sum(d.errors for d in days), len(days))


def _volume(before: Sequence[DayTotal], after: Sequence[DayTotal], target: Fraction) -> _Comparison:
    old = [d.errors for d in before]
    new = [d.errors for d in after]
    old_median = Fraction(median(old)) if old else Fraction(0)
    enough = (
        sum(old) >= MIN_ERRORS
        and len(old) >= MIN_VOLUME_DAYS
        and len(new) >= max(MIN_AFTER_DAYS, MIN_VOLUME_DAYS)
    )
    if old_median and new:
        # One flood day may stand out; errors on further days must fit the promise.
        rest = _ratio(sum(new) - max(new), len(new) - 1)
        spikes_fit = rest is not None and rest <= target
        return _Comparison(
            enough, old_median, Fraction(median(new)), _errors_per_day, spikes_fit=spikes_fit
        )
    if enough and not old_median:
        # Rare errors: the period after must be long enough that silence by chance is unlikely.
        error_days = sum(1 for errors in old if errors)
        enough = Fraction(error_days * len(new), len(old)) >= MIN_EXPECTED_ERROR_DAYS
    return _Comparison(
        enough and bool(new),
        old_median or _errors_per_day(before),
        _errors_per_day(after),
        _errors_per_day,
    )


def _counted(days: Sequence[DayTotal]) -> tuple[int, int, int]:
    """Days, calls and items of the days that count items."""
    counted = [d for d in days if d.calls is not None and d.distinct_items]
    return len(counted), sum(d.calls for d in counted), sum(d.distinct_items for d in counted)


def _calls_per_item(days: Sequence[DayTotal]) -> Fraction | None:
    _, calls, items = _counted(days)
    return _ratio(calls, items)


def _work(before: Sequence[DayTotal], after: Sequence[DayTotal]) -> _Comparison:
    old_days, old_calls, old_items = _counted(before)
    new_days, new_calls, new_items = _counted(after)
    return _Comparison(
        old_days >= MIN_WORK_DAYS and new_days >= MIN_AFTER_DAYS,
        _ratio(old_calls, old_items),
        _ratio(new_calls, new_items),
        _calls_per_item,
        before_calls=old_calls,
        after_calls=new_calls,
    )
