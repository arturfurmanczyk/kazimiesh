"""Compare the days before and after a release. Pure functions, exact arithmetic.

"Helped" is the one verdict that must never be wrong in the hopeful direction, so it has
limits of its own on top of the promise.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from math import ceil
from statistics import median

from platnerz.core.contracts import DayTotal
from platnerz.core.types import ProblemKind, Promise, Verdict

MIN_CALLS = 30
MIN_ERRORS = 5
MIN_VOLUME_DAYS = 14  # covered days in each period of an error_volume comparison
MIN_EXPECTED_ERROR_DAYS = 5  # for errors that come on less than every other day
MIN_WORK_DAYS = 3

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
    baseline: Fraction | None  # the value before without its worst day
    totals_agree: bool = True  # only a median can hide what the totals show
    before_calls: int | None = None
    after_calls: int | None = None


def judge(
    kind: ProblemKind,
    before: Sequence[DayTotal],
    after: Sequence[DayTotal],
    promise: Promise,
    *,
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

    if found.enough:
        verdict = _verdict(found, target)
    elif last_chance:
        verdict = Verdict.NOT_ENOUGH_DATA
    else:
        return None
    return Judgement(
        verdict,
        None if found.before is None else float(found.before),
        None if found.after is None else float(found.after),
        found.before_calls,
        found.after_calls,
    )


def _verdict(found: _Comparison, target: Fraction) -> Verdict:
    before, after, baseline = found.before, found.after, found.baseline
    helped = (
        baseline is not None
        and found.totals_agree
        and after <= target
        and after < before
        and after < baseline
        # A promise that already held before the fix shows nothing: ask for a real fall.
        and (target < baseline or after * _WORSE <= baseline)
    )
    if helped:
        return Verdict.HELPED
    return Verdict.WORSE if after >= before * _WORSE else Verdict.NO_CHANGE


def _ratio(part: int, whole: int) -> Fraction | None:
    return Fraction(part, whole) if whole else None


def _rate(before: Sequence[DayTotal], after: Sequence[DayTotal]) -> _Comparison:
    # (calls, errors). A day with errors has at least that many calls.
    old = [(max(day.calls or 0, day.errors), day.errors) for day in before]
    new = [(max(day.calls or 0, day.errors), day.errors) for day in after]
    old_calls, old_errors = sum(c for c, _ in old), sum(e for _, e in old)
    new_calls, new_errors = sum(c for c, _ in new), sum(e for _, e in new)

    enough = (
        old_calls >= MIN_CALLS
        and old_errors >= MIN_ERRORS
        # So many calls that the old rate would have brought at least 5 errors.
        and new_calls >= max(MIN_CALLS, ceil(Fraction(MIN_ERRORS * old_calls, old_errors)))
    )
    baseline = None
    if old:
        calls, errors = max(old, key=lambda day: (day[1], -day[0]))
        baseline = _ratio(old_errors - errors, old_calls - calls)
    return _Comparison(
        enough,
        _ratio(old_errors, old_calls),
        _ratio(new_errors, new_calls),
        baseline,
        before_calls=old_calls,
        after_calls=new_calls,
    )


def _mean_without_worst(errors: list[int]) -> Fraction | None:
    return _ratio(sum(errors) - max(errors, default=0), max(len(errors) - 1, 0))


def _volume(before: Sequence[DayTotal], after: Sequence[DayTotal], target: Fraction) -> _Comparison:
    old = [day.errors for day in before]
    new = [day.errors for day in after]
    enough = sum(old) >= MIN_ERRORS and len(old) >= MIN_VOLUME_DAYS and len(new) >= MIN_VOLUME_DAYS
    old_median = Fraction(median(old)) if old else Fraction(0)
    if not old or not new:
        before_value = old_median or _ratio(sum(old), len(old))
        return _Comparison(False, before_value, _ratio(sum(new), len(new)), None)

    if old_median == 0:
        # Rare errors: totals over equally long periods, written per day. The period after
        # must be long enough that silence by chance is unlikely.
        error_days = sum(1 for errors in old if errors)
        enough = enough and Fraction(error_days * len(new), len(old)) >= MIN_EXPECTED_ERROR_DAYS
        return _Comparison(
            enough,
            Fraction(sum(old), len(old)),
            Fraction(sum(new), len(new)),
            _mean_without_worst(old),
        )

    new_median = Fraction(median(new))
    old_mean, new_mean = _mean_without_worst(old), _mean_without_worst(new)
    # The totals must show the fall too. A median that dropped to 0 says nothing about how
    # many errors are left, so then only a fall by a third counts.
    limit = old_mean / _WORSE
    if new_median:
        limit = max(limit, target)
    return _Comparison(
        enough, old_median, new_median, old_median, totals_agree=enough and new_mean <= limit
    )


def _work(before: Sequence[DayTotal], after: Sequence[DayTotal]) -> _Comparison:
    old = [(d.calls, d.distinct_items) for d in before if d.calls is not None and d.distinct_items]
    new = [(d.calls, d.distinct_items) for d in after if d.calls is not None and d.distinct_items]
    old_calls, old_items = sum(c for c, _ in old), sum(i for _, i in old)
    new_calls, new_items = sum(c for c, _ in new), sum(i for _, i in new)

    baseline = None
    if old:
        calls, items = max(old, key=lambda day: day[0] - day[1])
        baseline = _ratio(old_calls - calls, old_items - items)
    return _Comparison(
        len(old) >= MIN_WORK_DAYS and len(new) >= MIN_WORK_DAYS,
        _ratio(old_calls, old_items),
        _ratio(new_calls, new_items),
        baseline,
        before_calls=old_calls,
        after_calls=new_calls,
    )
