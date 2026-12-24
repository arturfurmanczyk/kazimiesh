"""Measuring released cards: the periods, the waiting and what happens to the problem."""

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "cards"))

from card_helpers import NOW, FakeQueue, add_problem, draft, settings  # noqa: E402

from platnerz.cards.store import SqliteCards  # noqa: E402
from platnerz.core.contracts import DayTotal  # noqa: E402
from platnerz.core.db import connect  # noqa: E402
from platnerz.core.types import (  # noqa: E402
    CardKind,
    CardStatus,
    Decision,
    ProblemState,
    Promise,
    RejectReason,
    Verdict,
)
from platnerz.outcomes.run import Measured, measure_releases  # noqa: E402

RELEASE = date(2026, 3, 5)
DUE = RELEASE + timedelta(days=15)  # 14 full days after the release
LAST = RELEASE + timedelta(days=57)  # 56 full days after it


class FakeSignals:
    def __init__(self):
        self.days = {}
        self.versions = {}

    def add(self, first, count, calls, errors):
        for index in range(count):
            day = first + timedelta(days=index)
            self.days[day] = DayTotal(day, calls, errors, None)

    def save(self, app_id, export, fetched_at):
        raise AssertionError("not used")

    def totals(self, problem, first, last):
        return [total for day, total in sorted(self.days.items()) if first <= day <= last]

    def version_first_seen(self, app_id, version):
        return self.versions.get((app_id, version))


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "platnerz.db")
    add_problem(connection, 1)
    add_problem(connection, 2, "error_volume")
    yield connection
    connection.close()


@pytest.fixture
def queue():
    return FakeQueue()


@pytest.fixture
def cards(conn, queue):
    return SqliteCards(conn, queue, settings())


@pytest.fixture
def signals():
    return FakeSignals()


@pytest.fixture
def run(conn, cards, signals, queue):
    return lambda today: measure_releases(conn, cards, signals, queue, today)


def released(cards, problem_id=1, day=RELEASE, **changes):
    card = cards.create("demo-shop", draft(problem_id, **changes), NOW)
    cards.decide(card.id, Decision.YES, NOW)
    if day is not None:
        cards.set_release(card.id, day=day)
    return card.id


def rate_signals(signals, errors_after, days_after=56):
    signals.add(RELEASE - timedelta(days=28), 28, 100, 10)
    signals.add(RELEASE + timedelta(days=1), days_after, 100, errors_after)


def verdicts(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM verdicts ORDER BY id")]


def test_helped_solves_the_problem(conn, cards, signals, queue, run):
    rate_signals(signals, 0)
    card_id = released(cards)
    assert run(DUE) == [Measured(card_id, 1, Verdict.HELPED)]
    assert cards.get(card_id).status == CardStatus.CLOSED
    assert queue.calls == [(1, ProblemState.SOLVED, False)]
    [row] = verdicts(conn)
    assert (row["verdict"], row["final"]) == ("helped", 1)
    assert (row["before_value"], row["after_value"]) == (0.1, 0.0)
    assert (row["before_calls"], row["after_calls"]) == (2800, 1400)
    assert (row["first_day"], row["last_day"]) == ("2026-03-06", "2026-03-19")


def test_not_judged_before_14_full_days(conn, cards, signals, queue, run):
    rate_signals(signals, 0)
    card_id = released(cards)
    assert run(DUE - timedelta(days=1)) == []
    assert cards.get(card_id).status == CardStatus.MEASURING
    assert verdicts(conn) == [] and queue.calls == []


def test_a_longer_promise_is_judged_later(cards, signals, run):
    rate_signals(signals, 0)
    released(cards, promise=Promise(0.01, days=21))
    assert run(RELEASE + timedelta(days=21)) == []
    assert len(run(RELEASE + timedelta(days=22))) == 1


def test_the_release_day_and_older_days_count_in_neither_period(conn, cards, signals, run):
    rate_signals(signals, 0)
    signals.add(RELEASE, 1, 9999, 9999)
    signals.add(RELEASE - timedelta(days=29), 1, 9999, 9999)
    released(cards)
    run(DUE)
    [row] = verdicts(conn)
    assert (row["before_calls"], row["after_calls"]) == (2800, 1400)


@pytest.mark.parametrize("errors, verdict", [(10, Verdict.NO_CHANGE), (20, Verdict.WORSE)])
def test_a_failed_fix_goes_back_to_the_queue(cards, signals, queue, run, errors, verdict):
    rate_signals(signals, errors)
    card_id = released(cards)
    assert run(DUE) == [Measured(card_id, 1, verdict)]
    assert cards.get(card_id).status == CardStatus.CLOSED
    assert queue.calls == [(1, ProblemState.QUEUED, True)]


def test_not_enough_data_is_final_only_after_56_days(conn, cards, signals, queue, run):
    signals.add(RELEASE - timedelta(days=28), 28, 100, 10)
    signals.add(RELEASE + timedelta(days=1), 56, 0, 0)
    card_id = released(cards)
    assert run(LAST - timedelta(days=1)) == []
    assert run(LAST) == [Measured(card_id, 1, Verdict.NOT_ENOUGH_DATA)]
    assert queue.calls == [(1, ProblemState.QUEUED, False)]
    assert verdicts(conn)[0]["last_day"] == (RELEASE + timedelta(days=56)).isoformat()


def test_days_after_the_56th_do_not_count(cards, signals, run):
    signals.add(RELEASE - timedelta(days=28), 28, 100, 10)
    signals.add(RELEASE + timedelta(days=57), 30, 1000, 0)
    released(cards)
    assert run(RELEASE + timedelta(days=90))[0].verdict == Verdict.NOT_ENOUGH_DATA


def test_missing_days_are_not_days_without_errors(cards, signals, queue, run):
    signals.add(RELEASE - timedelta(days=28), 28, None, 3)
    signals.add(RELEASE + timedelta(days=1), 10, None, 0)  # nothing was exported after these
    released(cards, 2, promise=Promise(1.0))
    assert run(DUE) == []
    assert run(LAST)[0].verdict == Verdict.NOT_ENOUGH_DATA
    assert queue.calls == [(2, ProblemState.QUEUED, False)]


def test_a_second_run_on_the_same_day_changes_nothing(conn, cards, signals, queue, run):
    rate_signals(signals, 0)
    released(cards)
    released(cards, 2, promise=Promise(1.0))
    run(DUE)
    before = (verdicts(conn), list(cards.list()), list(queue.calls))
    assert run(DUE) == []
    assert (verdicts(conn), list(cards.list()), list(queue.calls)) == before


def test_the_release_day_is_the_first_day_the_version_was_seen(cards, signals, run):
    rate_signals(signals, 0)
    card_id = released(cards, day=None)
    assert run(DUE) == []  # no release recorded
    cards.set_release(card_id, version="1.5.0")
    assert run(DUE) == []  # recorded, not seen
    assert cards.get(card_id).status == CardStatus.IN_REPAIR
    signals.versions[("demo-shop", "1.5.0")] = RELEASE
    assert run(DUE)[0].verdict == Verdict.HELPED
    card = cards.get(card_id)
    assert (card.release_version, card.release_day) == ("1.5.0", RELEASE)


def test_a_day_in_the_future_keeps_the_card_in_repair(cards, signals, run):
    card_id = released(cards, day=RELEASE)
    assert run(RELEASE - timedelta(days=1)) == []
    assert cards.get(card_id).status == CardStatus.IN_REPAIR


@pytest.mark.parametrize("by_version", [False, True])
def test_a_release_older_than_the_card_is_measured_from_history(cards, signals, run, by_version):
    # A card may describe a fix that was released before this service existed.
    early = NOW.date() - timedelta(days=100)
    signals.add(early - timedelta(days=28), 28, 100, 10)
    signals.add(early + timedelta(days=1), 56, 100, 0)
    card_id = released(cards, day=None if by_version else early)
    if by_version:
        signals.versions[("demo-shop", "1.3.0")] = early
        cards.set_release(card_id, version="1.3.0")
    assert run(NOW.date()) == [Measured(card_id, 1, Verdict.HELPED)]
    assert cards.get(card_id).release_day == early


def test_an_old_release_without_history_before_it_is_not_enough_data(cards, signals, run):
    early = NOW.date() - timedelta(days=100)
    signals.add(early + timedelta(days=1), 56, 100, 0)
    card_id = released(cards, day=early)
    assert run(NOW.date()) == [Measured(card_id, 1, Verdict.NOT_ENOUGH_DATA)]


def test_needs_data_is_closed_and_not_measured(conn, cards, queue, run):
    card_id = released(cards, kind=CardKind.NEEDS_DATA, cause=None, cause_location=None,
                       confidence=None, promise=None)
    assert run(RELEASE - timedelta(days=1)) == []
    assert run(RELEASE) == [Measured(card_id, 1, None)]
    assert cards.get(card_id).status == CardStatus.CLOSED
    assert verdicts(conn) == []
    assert queue.calls == [(1, ProblemState.QUEUED, False)]
    assert run(RELEASE) == []


@pytest.mark.parametrize("after_days, last_after_release", [(20, 20), (56, 56), (90, 56)])
def test_the_verdict_days_are_the_judged_period_after_the_release(
    conn, cards, signals, run, after_days, last_after_release
):
    # The queue lets a solved problem return only because of days later than last_day.
    rate_signals(signals, 0, days_after=after_days)
    released(cards)
    run(RELEASE + timedelta(days=after_days + 1))
    [row] = verdicts(conn)
    assert row["first_day"] == (RELEASE + timedelta(days=1)).isoformat()
    assert row["last_day"] == (RELEASE + timedelta(days=last_after_release)).isoformat()


@pytest.mark.parametrize("kind", [CardKind.FIX, CardKind.NEEDS_DATA])
@pytest.mark.parametrize("correction", [{"day": RELEASE + timedelta(days=10)}, {"version": "2.0"}])
def test_a_release_corrected_during_a_run_is_kept(cards, signals, queue, run, kind, correction):
    changes = {}
    if kind == CardKind.NEEDS_DATA:
        changes = dict(kind=kind, cause=None, cause_location=None, confidence=None, promise=None)
    card_id = released(cards, day=None, **changes)
    cards.set_release(card_id, version="1.5.0")

    def seen(app_id, version):
        cards.set_release(card_id, **correction)  # the owner, while the run is working
        return RELEASE

    signals.version_first_seen = seen
    assert run(DUE) == []
    card = cards.get(card_id)
    assert card.status == CardStatus.IN_REPAIR
    assert (card.release_version, card.release_day) == (
        correction.get("version"), correction.get("day"))
    assert queue.calls == []


class BrokenQueue(FakeQueue):
    def set_state(self, problem_id, state, *, failed_fix=False):
        raise RuntimeError("queue_broken")


def test_the_card_stays_when_the_queue_cannot_be_changed(conn, signals):
    cards = SqliteCards(conn, BrokenQueue(), settings())
    rate_signals(signals, 0)
    card_id = released(cards)
    with pytest.raises(RuntimeError):
        measure_releases(conn, cards, signals, BrokenQueue(), DUE)
    assert cards.get(card_id).status == CardStatus.MEASURING
    assert verdicts(conn) == []
    other = cards.create("demo-shop", draft(2), NOW)
    with pytest.raises(RuntimeError):
        cards.decide(other.id, Decision.NO, NOW, RejectReason.NOT_WORTH_IT)
    assert cards.get(other.id).status == CardStatus.OPEN
    assert conn.execute("SELECT count(*) FROM decisions WHERE card_id = ?",
                        (other.id,)).fetchone()[0] == 0
