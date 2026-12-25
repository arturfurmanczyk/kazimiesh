from datetime import date, timedelta

import pytest

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.types import ProblemKind
from kazimiesh.diagnosis.measure import describe, measure

FIRST = date(2026, 1, 1)


def days(*rows):
    return [DayTotal(FIRST + timedelta(days=i), *row) for i, row in enumerate(rows)]


@pytest.mark.parametrize("kind,totals,value", [
    (ProblemKind.ERROR_RATE, days((100, 10, None), (100, 0, None)), 0.05),
    (ProblemKind.ERROR_RATE, days((None, 4, None)), None),
    (ProblemKind.ERROR_VOLUME, days((None, 1, None), (None, 3, None), (None, 90, None)), 3),
    (ProblemKind.ERROR_VOLUME, days((None, 0, None), (None, 0, None), (None, 6, None)), 2),
    (ProblemKind.REPEATED_WORK, days((360, 0, 12), (240, 0, 8), (999, 0, None)), 30),
    (ProblemKind.REPEATED_WORK, days((360, 0, 0)), None),
    (ProblemKind.ERROR_RATE, [], None),
    (ProblemKind.ERROR_VOLUME, [], None),
])
def test_measure(kind, totals, value):
    assert measure(kind, totals) == value


@pytest.mark.parametrize("kind,row,words", [
    (ProblemKind.ERROR_VOLUME, (None, 12345, None), "12345 errors, usually 12345 a day."),
    (ProblemKind.REPEATED_WORK, (12345, 0, 10), "1234 calls for each."),
    (ProblemKind.ERROR_RATE, (100_000, 99_960, None), "calls, over 99.9%."),
    (ProblemKind.ERROR_RATE, (100, 100, None), "calls, 100%."),
    (ProblemKind.ERROR_RATE, (10_000_000, 5, None), "calls, 0.00005%."),
    (ProblemKind.ERROR_RATE, (3000, 100, None), "calls, 3.33%."),
])
def test_numbers_are_written_plainly(kind, row, words):
    assert describe(kind, days(row)).endswith(words)


def test_describe_names_the_period_and_the_numbers():
    text = describe(ProblemKind.ERROR_RATE, days((100, 10, None), (100, 0, None)))
    assert text == "Measured from 2026-01-01 to 2026-01-02 (2 days with data): 10 errors in 200 calls, 5%."
