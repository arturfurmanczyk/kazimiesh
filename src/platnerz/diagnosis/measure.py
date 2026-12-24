"""The present size of a problem, in the same units as a promise."""

from collections.abc import Sequence
from statistics import median

from platnerz.core.contracts import DayTotal
from platnerz.core.types import ProblemKind

UNITS = {
    ProblemKind.ERROR_RATE: "errors divided by all calls, from 0 to 1",
    ProblemKind.ERROR_VOLUME: "errors per day",
    ProblemKind.REPEATED_WORK: "calls per distinct item",
}


def measure(kind: ProblemKind, totals: Sequence[DayTotal]) -> float | None:
    """Return the present value, or None when the days cannot give one."""
    if not totals:
        return None
    if kind == ProblemKind.ERROR_VOLUME:
        errors = [day.errors for day in totals]
        return median(errors) or sum(errors) / len(errors)
    above, below = _sums(kind, totals)
    return above / below if below else None


def describe(kind: ProblemKind, totals: Sequence[DayTotal]) -> str:
    """Say in one sentence what was measured. The numbers on a card come from here."""
    value = measure(kind, totals)
    if value is None:
        raise ValueError("nothing was measured")
    period = f"Measured from {totals[0].day} to {totals[-1].day} ({len(totals)} days with data): "
    if kind == ProblemKind.ERROR_VOLUME:
        return f"{period}{sum(day.errors for day in totals)} errors, usually {value:.3g} a day."
    above, below = _sums(kind, totals)
    if kind == ProblemKind.ERROR_RATE:
        return f"{period}{above} errors in {below} calls, {value * 100:.3g}%."
    return f"{period}{above} calls for {below} distinct items, {value:.3g} calls for each."


def _sums(kind: ProblemKind, totals: Sequence[DayTotal]) -> tuple[int, int]:
    if kind == ProblemKind.ERROR_RATE:
        pairs = [(day.errors, day.calls) for day in totals if day.calls is not None]
    else:
        pairs = [(day.calls, day.distinct_items) for day in totals
                 if day.calls is not None and day.distinct_items]
    return sum(pair[0] for pair in pairs), sum(pair[1] for pair in pairs)
