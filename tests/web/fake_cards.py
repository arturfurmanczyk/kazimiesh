"""An in-memory CardStore with invented cards, for the tests and the local demo panel."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta

from kazimiesh.core.contracts import CardRecord, PastFix
from kazimiesh.core.types import (
    Card,
    CardDraft,
    CardKind,
    CardStatus,
    CauseRating,
    Confidence,
    Decision,
    Problem,
    ProblemKey,
    ProblemKind,
    ProblemState,
    Promise,
    RejectReason,
    Risk,
    move,
    owner_note,
)

START = datetime.fromisoformat("2026-03-01T08:00:00Z")


class FakeCards:
    """Implements `CardStore`."""

    def __init__(self) -> None:
        self.cards: dict[int, Card] = {}
        self.decisions: list[tuple[int, Decision, RejectReason | None]] = []
        self.ratings: list[tuple[int, CauseRating]] = []
        self.notes: list[str] = []
        self.said: dict[tuple[str, int], str | None] = {}
        self.releases: list[tuple[int, str | None, date | None]] = []
        self.past: dict[int, list[PastFix]] = {}
        self.records: dict[int, CardRecord] = {}

    def open_count(self) -> int:
        return len(self.list(CardStatus.OPEN))

    def places_left(self, app_id: str) -> int:
        return 5 - self.open_count()

    def create(self, app_id: str, draft: CardDraft, now: datetime) -> Card:
        card = Card(len(self.cards) + 1, app_id, draft, CardStatus.OPEN, now, None, None, None)
        self.cards[card.id] = card
        return card

    def get(self, card_id: int) -> Card | None:
        return self.cards.get(card_id)

    def list(self, status: CardStatus | None = None):
        return [c for c in self.cards.values() if status is None or c.status == status]

    def decide(self, card_id, decision, now, reason=None, note=None) -> Card:
        if owner_note(note):
            self.notes.append(owner_note(note))
            self.said["reject", card_id] = owner_note(note)
        if (reason is not None) != (decision == Decision.NO):
            raise ValueError("a reason belongs to no, and only to no")
        card = self.cards[card_id]
        target = {
            Decision.YES: CardStatus.IN_REPAIR,
            Decision.NO: CardStatus.REJECTED,
            Decision.LATER: CardStatus.LATER,
        }[decision]
        hidden = now.date() + timedelta(days=30) if decision == Decision.LATER else None
        card = replace(card, status=move(card.status, target), hidden_until=hidden)
        self.cards[card_id] = card
        self.decisions.append((card_id, decision, reason))
        return card

    def rate_cause(self, card_id, rating, now, note=None) -> None:
        if owner_note(note):
            self.notes.append(owner_note(note))
        self.said["cause", card_id] = owner_note(note)
        self.ratings.append((card_id, rating))

    def set_release(self, card_id, *, version=None, day=None) -> Card:
        if (version is None) == (day is None):
            raise ValueError("give a version or a day")
        card = self.cards[card_id]
        if card.status != CardStatus.IN_REPAIR:
            raise ValueError("the card is not in repair")
        card = replace(card, release_version=version, release_day=day)
        self.cards[card_id] = card
        self.releases.append((card_id, version, day))
        return card

    def work_order(self, card_id: int) -> str:
        return f"# Work order for card {card_id}\n\n> {self.cards[card_id].draft.fix}\n"

    def record(self, card_id: int) -> CardRecord:
        if card_id in self.records:
            return self.records[card_id]
        rating = next((r for c, r in reversed(self.ratings) if c == card_id), None)
        reason = next((r for c, _, r in reversed(self.decisions) if c == card_id and r), None)
        return CardRecord(rating, reason, None, None, self.said.get(("cause", card_id)),
                          self.said.get(("reject", card_id)))

    def history(self, problem_id: int, *, before_card: int | None = None):
        return self.past.get(problem_id, [])

    def set_status(self, card_id: int, status: CardStatus) -> None:
        self.cards[card_id] = replace(self.cards[card_id], status=status)


def fix_draft(problem_id: int = 1, **changes) -> CardDraft:
    values = dict(
        problem_id=problem_id,
        kind=CardKind.FIX,
        evidence="18 of 240 search calls failed in 14 days (7.5%), and the share is rising.",
        cause="An empty query is not handled before the search index is asked.",
        cause_location="shop/search.py:12",
        confidence=Confidence.MEDIUM,
        fix="Answer an empty query with an empty list instead of failing, and add a test.",
        risk=Risk.LOW,
        promise=Promise(target=0.01, days=14),
    )
    values.update(changes)
    return CardDraft(**values)


def needs_data_draft(problem_id: int = 2) -> CardDraft:
    return CardDraft(
        problem_id=problem_id,
        kind=CardKind.NEEDS_DATA,
        evidence="Thumbnails are made 9 times for the same picture, on 3 days in a row.",
        cause=None,
        cause_location=None,
        confidence=None,
        fix="Record why a thumbnail is made again. Record no personal data.",
        risk=Risk.LOW,
        promise=None,
    )


PROBLEMS = {
    1: Problem(1, "demo-shop", ProblemKey(ProblemKind.ERROR_RATE, "search.query", "KeyError"),
               ProblemState.HAS_CARD, 1),
    2: Problem(2, "demo-shop", ProblemKey(ProblemKind.REPEATED_WORK, "thumbnail.make"),
               ProblemState.HAS_CARD, 0),
    3: Problem(3, "demo-shop",
               ProblemKey(ProblemKind.ERROR_VOLUME, error_type="ValueError", module="shop.cart"),
               ProblemState.HAS_CARD, 0),
}


def sample_cards() -> FakeCards:
    cards = FakeCards()
    cards.create("demo-shop", fix_draft(), START)
    cards.create("demo-shop", needs_data_draft(), START + timedelta(minutes=1))
    cart = fix_draft(
        3,
        evidence="The shopping cart failed 42 times in 14 days, 3 times a day.",
        cause="A removed product is still looked up when the cart is shown.",
        cause_location="shop/cart.py:8",
        fix="Skip removed products and tell the customer, and add a test.",
        risk=Risk.HIGH,
        promise=Promise(target=1, days=14),
    )
    cards.create("demo-shop", cart, START + timedelta(minutes=2))
    cards.decide(3, Decision.YES, START + timedelta(days=1))
    cards.past[1] = [
        PastFix("Retry the search once.", "The index is slow.", Decision.YES, None, None),
    ]
    return cards
