"""The present size of a problem, in the same units as a promise."""

from collections.abc import Sequence
from decimal import Decimal
from statistics import median

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.types import ProblemKind
from kazimiesh.core.words import day, number, say

UNITS = {
    ProblemKind.ERROR_RATE: "errors divided by all calls, from 0 to 1",
    ProblemKind.ERROR_VOLUME: "errors per day",
    ProblemKind.REPEATED_WORK: "calls per distinct item",
}


def least_possible(kind: ProblemKind) -> int:
    """Return the best value there can be: every item needs at least one call."""
    return 1 if kind == ProblemKind.REPEATED_WORK else 0


def highest_promise(value: float) -> float:
    """A fix must promise to halve the problem; less could be reached by chance."""
    return value / 2


def measure(kind: ProblemKind, totals: Sequence[DayTotal]) -> float | None:
    """Return the present value, or None when the days cannot give one."""
    if not totals:
        return None
    if kind == ProblemKind.ERROR_VOLUME:
        # The same rule as in the queue and in the verdict: the median of the covered days, or
        # their mean when the median is 0.
        errors = [day.errors for day in totals]
        return median(errors) or sum(errors) / len(errors)
    above, below = _sums(kind, totals)
    return above / below if below else None


def describe(kind: ProblemKind, totals: Sequence[DayTotal], language: str = "en") -> str:
    """Say in one sentence what was measured. The numbers on a card come from here."""
    value = measure(kind, totals)
    if value is None:
        raise ValueError("nothing was measured")
    period = say(language, "measure.period", first=day(language, totals[0].day),
                 last=day(language, totals[-1].day), days=len(totals))
    if kind == ProblemKind.ERROR_VOLUME:
        return period + say(language, "measure.error_volume", errors=sum(d.errors for d in totals),
                            value=number(language, _plain(value)))
    above, below = _sums(kind, totals)
    if kind == ProblemKind.ERROR_RATE:
        return period + say(language, "measure.error_rate", errors=above, calls=below,
                            percent=_percent(language, above, below))
    return period + say(language, "measure.repeated_work", calls=above, items=below,
                        value=number(language, _plain(value)))


def _plain(value: float) -> str:
    """Write three digits that matter, never as 1.23e+04."""
    return f"{value:.0f}" if value >= 100 else f"{Decimal(f'{value:.3g}'):f}"


def _percent(language: str, part: int, whole: int) -> str:
    text = _plain(part / whole * 100)
    if text == "100" and part < whole:
        return say(language, "measure.over", value=number(language, "99.9%"))
    return number(language, f"{text}%")


def _sums(kind: ProblemKind, totals: Sequence[DayTotal]) -> tuple[int, int]:
    if kind == ProblemKind.ERROR_RATE:
        pairs = [(day.errors, day.calls) for day in totals if day.calls is not None]
    else:
        pairs = [(day.calls, day.distinct_items) for day in totals
                 if day.calls is not None and day.distinct_items]
    return sum(pair[0] for pair in pairs), sum(pair[1] for pair in pairs)
