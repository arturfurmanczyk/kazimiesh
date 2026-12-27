"""The card store: the limit, the decisions, the waiting and the history."""

import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from card_helpers import NOW, FakeQueue, draft, settings

from kazimiesh.cards.store import CardNotFound, QueueFull, SqliteCards
from kazimiesh.core.contracts import CardStore, PastFix
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.settings import AppSettings
from kazimiesh.core.types import (
    CardKind,
    CardStatus,
    CauseRating,
    Decision,
    NotAllowed,
    ProblemState,
    Promise,
    RejectReason,
    Verdict,
)

TODAY = NOW.date()


def make(cards, problem_id, now=NOW, **changes):
    return cards.create("demo-shop", draft(problem_id, **changes), now)


def test_is_a_card_store(cards):
    assert isinstance(cards, CardStore)


def test_create_and_read_back(cards):
    card = make(cards, 1)
    assert card.status == CardStatus.OPEN
    assert card.draft == draft(1)
    assert card.created_at == NOW
    assert (card.hidden_until, card.release_version, card.release_day) == (None, None, None)
    assert cards.get(card.id) == card
    assert cards.get(999) is None
    assert cards.list() == [card]
    assert cards.list(CardStatus.LATER) == []
    assert cards.open_count() == 1


def test_needs_data_card_reads_back(cards):
    wanted = draft(1, kind=CardKind.NEEDS_DATA, cause=None, cause_location=None,
                   confidence=None, promise=None)
    assert cards.create("demo-shop", wanted, NOW).draft == wanted


def test_limit_of_open_cards(cards):
    for number in range(1, 6):
        make(cards, number)
    with pytest.raises(QueueFull):
        make(cards, 6)
    assert cards.open_count() == 5


def test_two_at_once_cannot_pass_the_limit(conn, database):
    for attempt in range(1, 5):
        results = []
        barrier = threading.Barrier(2)

        def run(problem_id):
            own = connect(database)
            try:
                barrier.wait()
                SqliteCards(own, FakeQueue(), settings(attempt)).create(
                    "demo-shop", draft(problem_id), NOW)
                results.append("made")
            except QueueFull:
                results.append("full")
            finally:
                own.close()

        # attempt - 1 cards are open already, so one place is free.
        threads = [threading.Thread(target=run, args=(attempt * 2 + i - 1,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sorted(results) == ["full", "made"]


def test_one_active_card_for_a_problem(cards):
    make(cards, 1)
    with pytest.raises(NotAllowed):
        make(cards, 1)


def test_create_refuses_a_problem_of_another_application(cards):
    with pytest.raises(ValueError):
        cards.create("other-app", draft(1), NOW)
    with pytest.raises(ValueError):
        make(cards, 999)


@pytest.mark.parametrize("promise", [Promise(float("nan")), Promise(float("inf")),
                                     Promise(-0.1), Promise(0.1, days=0)])
def test_create_refuses_a_promise_that_cannot_be_measured(cards, promise):
    with pytest.raises(ValueError):
        make(cards, 1, promise=promise)
    assert cards.list() == []


def test_yes(cards, queue):
    card = cards.decide(make(cards, 1).id, Decision.YES, NOW)
    assert card.status == CardStatus.IN_REPAIR
    assert queue.calls == []


def test_no_rejects_the_problem(cards, queue):
    card = cards.decide(make(cards, 1).id, Decision.NO, NOW, RejectReason.NOT_WORTH_IT)
    assert card.status == CardStatus.REJECTED
    assert queue.calls == [(1, ProblemState.REJECTED, False)]


def test_a_reason_belongs_to_no_and_only_to_no(cards, queue):
    card = make(cards, 1)
    with pytest.raises(ValueError):
        cards.decide(card.id, Decision.NO, NOW)
    with pytest.raises(ValueError):
        cards.decide(card.id, Decision.YES, NOW, RejectReason.WRONG_CAUSE)
    assert cards.get(card.id).status == CardStatus.OPEN
    assert queue.calls == []


def test_later_hides_for_30_days(cards):
    card = cards.decide(make(cards, 1).id, Decision.LATER, NOW)
    assert card.status == CardStatus.LATER
    assert card.hidden_until == TODAY + timedelta(days=30)
    assert cards.open_count() == 0


def test_a_decided_card_cannot_be_decided_again(cards, queue, conn):
    card = make(cards, 1)
    cards.decide(card.id, Decision.YES, NOW)
    for decision, reason in ((Decision.YES, None), (Decision.NO, RejectReason.WRONG_CAUSE)):
        with pytest.raises(NotAllowed):
            cards.decide(card.id, decision, NOW, reason)
    assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
    assert queue.calls == []


def test_unknown_card(cards):
    with pytest.raises(CardNotFound):
        cards.decide(7, Decision.YES, NOW)
    with pytest.raises(CardNotFound):
        cards.rate_cause(7, CauseRating.YES, NOW)
    with pytest.raises(CardNotFound):
        cards.set_release(7, day=TODAY)
    with pytest.raises(CardNotFound):
        cards.work_order(7)


def test_rate_cause_keeps_every_rating(cards, conn):
    card = make(cards, 1)
    cards.rate_cause(card.id, CauseRating.YES, NOW)
    cards.rate_cause(card.id, CauseRating.NO, NOW + timedelta(hours=1))
    ratings = [row[0] for row in conn.execute("SELECT rating FROM cause_ratings ORDER BY id")]
    assert ratings == ["yes", "no"]


def in_repair(cards, problem_id=1, now=NOW):
    return cards.decide(make(cards, problem_id, now).id, Decision.YES, now)


def test_set_release_takes_a_version_or_a_day(cards):
    card = in_repair(cards)
    changed = cards.set_release(card.id, version=" 1.5.0 ")
    assert (changed.release_version, changed.release_day) == ("1.5.0", None)
    changed = cards.set_release(card.id, day=TODAY)
    assert (changed.release_version, changed.release_day) == (None, TODAY)
    assert changed.status == CardStatus.IN_REPAIR


@pytest.mark.parametrize("values", [
    {}, {"version": "1.5.0", "day": TODAY}, {"version": ""}, {"version": "a b"},
    {"version": "x" * 65}, {"day": datetime(2026, 3, 1, tzinfo=UTC)},
])
def test_set_release_refuses(cards, values):
    card = in_repair(cards)
    with pytest.raises(ValueError):
        cards.set_release(card.id, **values)
    assert cards.get(card.id) == card


def test_set_release_only_in_repair(cards):
    card = make(cards, 1)
    with pytest.raises(NotAllowed):
        cards.set_release(card.id, day=TODAY)


def test_wake_after_30_days_not_before(cards):
    card = make(cards, 1)
    cards.decide(card.id, Decision.LATER, NOW)
    assert cards.wake(TODAY + timedelta(days=29)) == 0
    assert cards.wake(TODAY + timedelta(days=30)) == 1
    woken = cards.get(card.id)
    assert (woken.status, woken.hidden_until) == (CardStatus.OPEN, None)


def test_wake_takes_the_oldest_and_only_free_places(conn, queue):
    cards = SqliteCards(conn, queue, settings(2))
    ids = []
    for number, hours in ((1, 3), (2, 1), (3, 2)):
        card = make(cards, number, NOW + timedelta(hours=hours))
        cards.decide(card.id, Decision.LATER, NOW)
        ids.append(card.id)
    make(cards, 4)
    assert cards.wake(TODAY + timedelta(days=40)) == 1
    assert [card.id for card in cards.list(CardStatus.OPEN)][0] == ids[1]
    assert cards.wake(TODAY + timedelta(days=40)) == 0


def test_reminds_once_after_60_days_in_repair(cards):
    card = make(cards, 1, NOW - timedelta(days=10))
    cards.decide(card.id, Decision.YES, NOW)
    make(cards, 2, NOW - timedelta(days=100))
    assert cards.reminders(TODAY + timedelta(days=59)) == []
    due = cards.reminders(TODAY + timedelta(days=60))
    assert [c.id for c in due] == [card.id]
    assert cards.reminders(TODAY + timedelta(days=60)) == due  # until it is marked
    cards.mark_reminded(due, TODAY + timedelta(days=60))
    assert cards.reminders(TODAY + timedelta(days=60)) == []
    assert cards.reminders(TODAY + timedelta(days=200)) == []


def test_history_is_newest_last(cards, conn):
    assert cards.history(1) == []
    first = make(cards, 1)
    cards.decide(first.id, Decision.LATER, NOW)
    cards.wake(TODAY + timedelta(days=30))
    cards.decide(first.id, Decision.NO, NOW + timedelta(days=31), RejectReason.WRONG_CAUSE)
    second = make(cards, 1, NOW + timedelta(days=40), fix="second try")
    cards.decide(second.id, Decision.YES, NOW + timedelta(days=40))
    with transaction(conn):
        for verdict in ("no_change", "helped"):
            conn.execute(
                "INSERT INTO verdicts (card_id, verdict, first_day, last_day, final, decided_at)"
                " VALUES (?, ?, '2026-04-01', '2026-04-14', 1, '2026-04-15T00:00:00Z')",
                (second.id, verdict))
    make(cards, 2)
    cause = "an empty answer is not handled"
    assert cards.history(1) == [
        PastFix(first.draft.fix, cause, Decision.NO, RejectReason.WRONG_CAUSE, None),
        PastFix("second try", cause, Decision.YES, None, Verdict.HELPED),
    ]


# --- the owner's note ----------------------------------------------------------------------------


def test_a_note_is_kept_with_a_no_and_with_a_rating(cards):
    card = make(cards, 1)
    cards.rate_cause(card.id, CauseRating.NO, NOW, "  the cache, not the search \r\n really ")
    cards.decide(card.id, Decision.NO, NOW, RejectReason.WRONG_CAUSE, "see the cache")
    record = cards.record(card.id)
    assert record.cause_note == "the cache, not the search \n really"
    assert record.reject_note == "see the cache"


def test_an_empty_note_is_no_note_and_the_newest_rating_counts(cards):
    card = make(cards, 1)
    cards.rate_cause(card.id, CauseRating.NO, NOW, "first")
    cards.rate_cause(card.id, CauseRating.YES, NOW, "   ")
    assert cards.record(card.id).cause_note is None


@pytest.mark.parametrize("length,kept", [(500, True), (501, False)])
def test_a_note_has_a_limit(cards, length, kept):
    card = make(cards, 1)
    if kept:
        cards.rate_cause(card.id, CauseRating.NO, NOW, "x" * length)
    else:
        with pytest.raises(ValueError, match="note"):
            cards.decide(card.id, Decision.NO, NOW, RejectReason.WRONG_CAUSE, "x" * length)
        assert cards.get(card.id).status == CardStatus.OPEN  # nothing was saved


def test_a_note_belongs_to_a_no(cards):
    card = make(cards, 1)
    with pytest.raises(ValueError, match="note"):
        cards.decide(card.id, Decision.YES, NOW, None, "text")


def test_a_note_never_reaches_what_the_model_is_given(cards):
    card = make(cards, 1)
    cards.rate_cause(card.id, CauseRating.NO, NOW, "SECRET-NOTE")
    cards.decide(card.id, Decision.NO, NOW, RejectReason.WRONG_CAUSE, "SECRET-NOTE")
    assert "SECRET-NOTE" not in repr(cards.history(1)) + cards.work_order(card.id)


def with_own(max_open_cards=2):
    known = settings(max_open_cards)
    return replace(known, apps=(*known.apps, AppSettings("kazimiesh", "Kazimiesh", None, "", own=True)))


@pytest.fixture
def both(conn):
    conn.execute("UPDATE problems SET app_id = 'kazimiesh' WHERE id >= 5")
    return SqliteCards(conn, FakeQueue(), with_own())


def test_kazimiesh_has_one_card_about_itself_until_the_verdict(conn, both):
    assert both.places_left("kazimiesh") == 1
    card = both.create("kazimiesh", draft(5), NOW)
    for status in ("open", "later", "in_repair", "measuring"):
        conn.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card.id))
        assert both.places_left("kazimiesh") == 0
        with pytest.raises(QueueFull):
            both.create("kazimiesh", draft(6), NOW)
    for status in ("closed", "rejected"):
        conn.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card.id))
        assert both.places_left("kazimiesh") == 1


def test_its_card_takes_no_place_from_an_application(both):
    both.create("kazimiesh", draft(5), NOW)
    assert both.places_left("demo-shop") == 2
    both.create("demo-shop", draft(1), NOW)
    both.create("demo-shop", draft(2), NOW)
    with pytest.raises(QueueFull):
        both.create("demo-shop", draft(3), NOW)


def test_its_postponed_card_wakes_beside_a_full_list(conn, both):
    own = both.create("kazimiesh", draft(5), NOW)
    both.decide(own.id, Decision.LATER, NOW)
    waiting = both.create("demo-shop", draft(1), NOW)
    both.decide(waiting.id, Decision.LATER, NOW)
    for number in (2, 3):
        both.create("demo-shop", draft(number), NOW)
    assert both.wake(date(2026, 6, 1)) == 1
    assert (both.get(own.id).status, both.get(waiting.id).status) == ("open", "later")
