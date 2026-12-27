"""Functions that the parts of the engine offer each other."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol, runtime_checkable

from kazimiesh.core.export import Export
from kazimiesh.core.types import (
    Card,
    CardDraft,
    CardStatus,
    CauseRating,
    Decision,
    Problem,
    ProblemState,
    RejectReason,
    Verdict,
)


@dataclass(frozen=True)
class DayTotal:
    day: date
    calls: int | None  # None when the export has no successful calls
    errors: int
    distinct_items: int | None


@dataclass(frozen=True)
class PastFix:
    fix: str
    cause: str | None
    decision: Decision | None
    reject_reason: RejectReason | None
    verdict: Verdict | None


@dataclass(frozen=True)
class CardResult:
    """The final verdict of a card with the numbers behind it."""

    verdict: Verdict
    before_value: float | None  # in the unit of the promise
    after_value: float | None
    before_calls: int | None
    after_calls: int | None
    first_day: date  # of the judged period after the release
    last_day: date


@dataclass(frozen=True)
class CardRecord:
    """What happened to a card, beyond its status."""

    cause_rating: CauseRating | None  # the newest
    reject_reason: RejectReason | None
    approved_on: date | None  # the day of the yes
    result: CardResult | None
    cause_note: str | None = None  # the owner's words with the newest rating
    reject_note: str | None = None  # and with the no


@runtime_checkable
class SignalStore(Protocol):
    def save(self, app_id: str, export: Export, fetched_at: datetime) -> None:
        """Written by S1, called by S4: store a downloaded export, replacing the days it covers."""
        ...

    def totals(self, problem: Problem, first: date, last: date) -> list[DayTotal]:
        """Written by S1, called by S4: covered days only, in order, with 0 errors on a quiet day."""
        ...

    def version_first_seen(self, app_id: str, version: str) -> date | None:
        """Written by S1, called by S4: give the day a service version first appeared."""
        ...


@runtime_checkable
class ProblemQueue(Protocol):
    def refresh(self, app_id: str, today: date) -> None:
        """Written by S1, called by S2 and S4: rebuild the queue from the stored signals."""
        ...

    def top(self, app_id: str, limit: int) -> list[Problem]:
        """Written by S1, called by S2 and S4: give the first queued problems."""
        ...

    def prepare_rejection(self, problem_id: int) -> Callable[[], None]:
        """Written by S1, called by S4: compute a rejection and give the step that writes it."""
        ...

    def set_state(self, problem_id: int, state: ProblemState, *, failed_fix: bool = False) -> None:
        """Written by S1, called by S2 and S4: change a problem's state and count a failed fix."""
        ...


@runtime_checkable
class CardStore(Protocol):
    def open_count(self) -> int:
        """Written by S4, called by S2 and S3: count the open cards."""
        ...

    def places_left(self, app_id: str) -> int:
        """Called by the diagnosis: how many new cards this application may get now."""
        ...

    def create(self, app_id: str, draft: CardDraft, now: datetime) -> Card:
        """Written by S4, called by S2 and S3: save a draft as a new open card."""
        ...

    def get(self, card_id: int) -> Card | None:
        """Written by S4, called by S2 and S3: give one card, or None."""
        ...

    def list(self, status: CardStatus | None = None) -> Sequence[Card]:
        """Written by S4, called by S2 and S3: give all cards, or those in one status."""
        ...

    def decide(
        self,
        card_id: int,
        decision: Decision,
        now: datetime,
        reason: RejectReason | None = None,
        note: str | None = None,
    ) -> Card:
        """Written by S4, called by S2 and S3: record yes, no with a reason, or later."""
        ...

    def rate_cause(self, card_id: int, rating: CauseRating, now: datetime, note: str | None = None) -> None:
        """Written by S4, called by S2 and S3: record whether the named cause was right."""
        ...

    def set_release(
        self, card_id: int, *, version: str | None = None, day: date | None = None
    ) -> Card:
        """Written by S4, called by S2 and S3: record the version or day that released the fix."""
        ...

    def work_order(self, card_id: int) -> str:
        """Written by S4, called by S2 and S3: give the text of the repair task."""
        ...

    def history(self, problem_id: int, *, before_card: int | None = None) -> Sequence[PastFix]:
        """Written by S4, called by S2 and S3: give a problem's fixes, or those before a card."""
        ...

    def record(self, card_id: int) -> CardRecord:
        """Written by S4, called by S3: give the ratings, reason and verdict of a card."""
        ...


@runtime_checkable
class Notifier(Protocol):
    def cards_waiting(self, count: int, panel_url: str) -> bool:
        """Written by S3, called by S6: tell the owner that cards wait; say whether it was sent."""
        ...

    def releases_waiting(self, count: int, panel_url: str) -> bool:
        """Written by S3, called by S6: remind the owner of approved cards without a release."""
        ...
