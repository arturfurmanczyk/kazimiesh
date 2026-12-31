"""Daily numbers of errors, counted as the diagnosis counts them."""

from datetime import date, timedelta

import pytest
from panel_data_helpers import (APP, OTHER, calls, card, change, cover, database, decision, logged, problem, step)

from kazimiesh.core.types import ProblemKind
from kazimiesh.signals.store import load_window
from kazimiesh.web import series
from kazimiesh.web.series import MarkKind

FIRST = date(2026, 3, 1)
LAST = date(2026, 3, 5)


def d(day):
    return date(2026, 3, day)


@pytest.fixture
def conn(tmp_path):
    conn = database(tmp_path)
    cover(conn, d(1), d(3))  # the 4th and 5th were never downloaded
    yield conn
    conn.close()


def values(found):
    return [point.value for point in found.points]


def test_a_day_without_data_is_not_a_day_without_errors(conn):
    calls(conn, d(1), "search.query", 3, "internal_error")
    found = series.app_series(conn, APP, last=LAST, days=5)
    assert [point.day for point in found.points] == [d(n) for n in range(1, 6)]
    assert values(found) == [3, 0, 0, None, None]


def test_only_errors_count_not_ordinary_calls(conn):
    calls(conn, d(1), "search.query", 500)
    calls(conn, d(1), "search.query", 3, "internal_error")
    logged(conn, d(1), "KeyError", 4)
    calls(conn, d(2), "search.query", 500)
    assert values(series.app_series(conn, APP, last=d(3), days=3)) == [7, 0, 0]


def test_codes_the_application_expects_are_not_errors_of_the_application(conn):
    calls(conn, d(1), "account.open", 10, "forbidden")
    calls(conn, d(1), "account.open", 2, "timeout")
    logged(conn, d(2), "forbidden", 5)
    logged(conn, d(3), None, 6)  # a log line without a code is still an error
    found = series.app_series(conn, APP, last=d(3), days=3, expected=("forbidden",))
    assert values(found) == [2, 0, 6]


def test_another_application_is_left_out(conn):
    cover(conn, d(1), d(3), app=OTHER)
    calls(conn, d(1), "search.query", 9, "internal_error", app=OTHER)
    assert values(series.app_series(conn, APP, last=d(1), days=1)) == [0]


def test_very_large_counts_do_not_fail(conn):
    for code in ("a", "b"):
        calls(conn, d(1), "search.query", 2**62, code)
    assert series.app_series(conn, APP, last=d(1), days=1).points[0].value == 2**63


@pytest.mark.parametrize("kind", [ProblemKind.ERROR_RATE, ProblemKind.ERROR_VOLUME, ProblemKind.REPEATED_WORK])
def test_a_card_is_counted_as_the_diagnosis_counts_its_problem(conn, kind):
    calls(conn, d(1), "search.query", 100)
    calls(conn, d(1), "search.query", 7, "internal_error")
    calls(conn, d(1), "search.query", 5, "timeout")
    logged(conn, d(1), "KeyError", 4)
    logged(conn, d(2), "KeyError", 2, location="shop/cart.py:9")
    calls(conn, d(2), "thumbnail.make", 360, distinct_items=12)
    calls(conn, d(3), "thumbnail.make", 30)  # nothing says how many items these were
    key = {
        ProblemKind.ERROR_RATE: {"operation": "search.query", "error_type": "internal_error"},
        ProblemKind.ERROR_VOLUME: {"operation": None, "error_type": "KeyError", "module": "shop",
                                   "code_location": "shop/cart.py:3", "level": "error"},
        ProblemKind.REPEATED_WORK: {"operation": "thumbnail.make", "error_type": None},
    }[kind]
    card_id = card(conn, problem(conn, kind=kind, **key))

    found = series.problem_series(conn, card_id, last=LAST, days=5)

    expected = {
        ProblemKind.ERROR_RATE: [7, 0, 0, None, None],
        ProblemKind.ERROR_VOLUME: [4, 0, 0, None, None],
        ProblemKind.REPEATED_WORK: [0, 348, None, None, None],
    }[kind]
    assert values(found) == expected and found.kind == kind
    # The numbers are those of the window the queue and the verdict read.
    row = conn.execute("SELECT problem_id FROM cards WHERE id = ?", (card_id,)).fetchone()
    from kazimiesh.cards.store import load_problem

    totals = load_window(conn, APP, d(1), d(3)).totals(load_problem(conn, row[0]).key)
    for total, point in zip(totals, found.points, strict=False):
        if kind != ProblemKind.REPEATED_WORK:
            assert point.value == total.errors
        elif total.distinct_items:
            assert point.value == total.calls - total.distinct_items


def test_a_card_that_does_not_exist_is_refused(conn):
    with pytest.raises(LookupError):
        series.problem_series(conn, 99, last=LAST)


def test_marks_show_cards_decisions_and_releases_inside_the_period(conn):
    card_id = card(conn, status="measuring", at="2026-03-02T06:00:00Z", release_day="2026-03-04")
    decision(conn, card_id, "2026-03-03T09:00:00Z", "yes")
    card(conn, at="2026-02-01T06:00:00Z")
    found = series.app_series(conn, APP, last=LAST, days=5)
    assert [(mark.day, mark.kind, mark.card_id, mark.decision) for mark in found.marks] == [
        (d(2), MarkKind.CARD, card_id, None),
        (d(3), MarkKind.DECISION, card_id, "yes"),
        (d(4), MarkKind.RELEASE, card_id, None),
    ]


def test_a_release_by_the_service_is_marked_on_the_day_it_became_healthy(conn):
    card_id = card(conn, status="in_repair", at="2026-02-01T06:00:00Z")
    change_id = change(conn, card_id, "2026-03-02T10:00:00Z")
    step(conn, change_id, "merged", "2026-03-02T11:00:00Z")
    step(conn, change_id, "healthy", "2026-03-03T11:00:00Z")
    found = series.problem_series(conn, card_id, last=LAST, days=5)
    assert [(mark.day, mark.kind) for mark in found.marks] == [(d(3), MarkKind.RELEASE)]


def test_a_release_that_was_taken_back_is_marked_with_its_rollback(conn):
    card_id = card(conn, status="in_repair", at="2026-02-01T06:00:00Z")
    change_id = change(conn, card_id, "2026-03-02T10:00:00Z")
    step(conn, change_id, "healthy", "2026-03-03T11:00:00Z")
    step(conn, change_id, "rolled_back", "2026-03-04T11:00:00Z")
    found = series.problem_series(conn, card_id, last=LAST, days=5)
    assert [(mark.day, mark.kind) for mark in found.marks] == [(d(3), MarkKind.RELEASE), (d(4), MarkKind.ROLLBACK)]


def test_the_marks_of_a_card_are_only_its_own(conn):
    mine = card(conn, at="2026-03-02T06:00:00Z")
    card(conn, at="2026-03-02T07:00:00Z")
    assert {m.card_id for m in series.problem_series(conn, mine, last=LAST, days=5).marks} == {mine}


def test_at_least_one_day_is_asked_for(conn):
    with pytest.raises(ValueError):
        series.app_series(conn, APP, last=LAST, days=0)


def test_the_period_is_as_long_as_asked(conn):
    found = series.app_series(conn, APP, last=FIRST + timedelta(days=100), days=365)
    assert len(found.points) == 365 and found.points[-1].day == FIRST + timedelta(days=100)
