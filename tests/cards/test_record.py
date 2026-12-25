from datetime import date, timedelta

from kazimiesh.core.contracts import CardRecord, CardResult
from kazimiesh.core.db import transaction
from kazimiesh.core.types import CauseRating, Decision, RejectReason, Verdict

from card_helpers import NOW, draft


def test_a_new_card_has_an_empty_record(cards):
    card = cards.create("demo-shop", draft(1), NOW)
    assert cards.record(card.id) == CardRecord(None, None, None, None)


def test_the_newest_rating_and_the_reject_reason(cards):
    card = cards.create("demo-shop", draft(1), NOW)
    cards.rate_cause(card.id, CauseRating.YES, NOW + timedelta(days=1))
    cards.rate_cause(card.id, CauseRating.NO, NOW)  # the later entry counts, not the later clock
    cards.decide(card.id, Decision.NO, NOW, RejectReason.NOT_WORTH_IT)
    assert cards.record(card.id) == CardRecord(CauseRating.NO, RejectReason.NOT_WORTH_IT, None, None)


def test_the_day_of_yes_and_the_final_verdict(cards, conn):
    card = cards.create("demo-shop", draft(1), NOW)
    cards.decide(card.id, Decision.YES, NOW)
    with transaction(conn):
        conn.execute(
            "INSERT INTO verdicts (card_id, verdict, before_value, after_value, before_calls,"
            " after_calls, first_day, last_day, final, decided_at) VALUES (?, 'helped', 0.1, 0.0,"
            " 1000, 900, '2026-03-03', '2026-03-16', 1, '2026-03-17T00:00:00Z')",
            (card.id,),
        )
    record = cards.record(card.id)
    assert record.approved_on == NOW.date() and record.reject_reason is None
    assert record.result == CardResult(
        Verdict.HELPED, 0.1, 0.0, 1000, 900, date(2026, 3, 3), date(2026, 3, 16))
