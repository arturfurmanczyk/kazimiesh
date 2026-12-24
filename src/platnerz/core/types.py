"""Shared types: problems, cards, their states and verdicts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


REMIND_DAYS = 60  # in repair this long without a result, the owner is reminded


class ProblemKind(StrEnum):
    ERROR_RATE = "error_rate"
    ERROR_VOLUME = "error_volume"
    REPEATED_WORK = "repeated_work"


class ProblemState(StrEnum):
    QUEUED = "queued"
    HAS_CARD = "has_card"
    REJECTED = "rejected"
    SOLVED = "solved"
    MANUAL = "manual"


class CardKind(StrEnum):
    FIX = "fix"
    NEEDS_DATA = "needs_data"


class CardStatus(StrEnum):
    OPEN = "open"
    LATER = "later"
    REJECTED = "rejected"
    IN_REPAIR = "in_repair"
    MEASURING = "measuring"
    CLOSED = "closed"


class Decision(StrEnum):
    YES = "yes"
    NO = "no"
    LATER = "later"


class RejectReason(StrEnum):
    WRONG_CAUSE = "wrong_cause"
    NOT_A_PROBLEM = "not_a_problem"
    NOT_WORTH_IT = "not_worth_it"
    ALREADY_FIXED = "already_fixed"


class CauseRating(StrEnum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class Confidence(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Verdict(StrEnum):
    HELPED = "helped"
    WORSE = "worse"
    NO_CHANGE = "no_change"
    NOT_ENOUGH_DATA = "not_enough_data"


class ConnectorCommand(StrEnum):
    EXPORT = "export"
    TEST = "test"
    DEPLOY = "deploy"
    HEALTH = "health"
    ROLLBACK = "rollback"


@dataclass(frozen=True)
class ProblemKey:
    kind: ProblemKind
    operation: str | None = None
    error_type: str | None = None
    module: str | None = None
    code_location: str | None = None
    level: str | None = None

    def __post_init__(self) -> None:
        if self.kind == ProblemKind.ERROR_RATE:
            if self.operation is None or self.error_type is None:
                raise ValueError("error_rate needs operation and error_type")
        elif self.kind == ProblemKind.REPEATED_WORK:
            if self.operation is None:
                raise ValueError("repeated_work needs operation")
        elif self.kind == ProblemKind.ERROR_VOLUME:
            fields = (self.error_type, self.module, self.code_location, self.level)
            if all(value is None for value in fields):
                raise ValueError("error_volume needs error_type, module, code_location or level")

    def fingerprint(self) -> str:
        """Return 16 hex characters that identify this key."""
        fields = [
            self.kind,
            self.operation,
            self.error_type,
            self.module,
            self.code_location,
            self.level,
        ]
        text = json.dumps(fields)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Problem:
    id: int
    app_id: str
    key: ProblemKey
    state: ProblemState
    failed_fixes: int


@dataclass(frozen=True)
class Promise:
    target: float  # rate 0..1, errors per day, or calls per item
    days: int = 14


@dataclass(frozen=True)
class CardDraft:
    problem_id: int
    kind: CardKind
    evidence: str
    cause: str | None
    cause_location: str | None
    confidence: Confidence | None
    fix: str
    risk: Risk
    promise: Promise | None
    language: str = "en"  # of its texts, fixed when the card is written

    def __post_init__(self) -> None:
        if not self.evidence.strip() or not self.fix.strip():
            raise ValueError("a card needs evidence and fix")
        if self.kind == CardKind.FIX:
            if not (self.cause or "").strip() or self.confidence is None or self.promise is None:
                raise ValueError("a fix needs cause, confidence and promise")
        elif self.kind == CardKind.NEEDS_DATA:
            if self.cause is not None or self.promise is not None:
                raise ValueError("needs_data must not have cause or promise")


@dataclass(frozen=True)
class Card:
    id: int
    app_id: str
    draft: CardDraft
    status: CardStatus
    created_at: datetime
    hidden_until: date | None
    release_version: str | None
    release_day: date | None


NOTE_LIMIT = 500  # characters of the owner's note


def owner_note(text: str | None) -> str | None:
    """The owner's own words about a card: trimmed, or None. They never go to a model or a log."""
    note = (text or "").replace("\r\n", "\n").strip()
    if len(note) > NOTE_LIMIT:
        raise ValueError("note_too_long")
    return note or None


class NotAllowed(ValueError):
    """A card cannot move between these two states."""


_MOVES: dict[CardStatus, frozenset[CardStatus]] = {
    CardStatus.OPEN: frozenset({CardStatus.IN_REPAIR, CardStatus.REJECTED, CardStatus.LATER}),
    CardStatus.LATER: frozenset({CardStatus.OPEN}),
    CardStatus.IN_REPAIR: frozenset({CardStatus.MEASURING, CardStatus.CLOSED}),
    CardStatus.MEASURING: frozenset({CardStatus.CLOSED}),
}


def move(current: CardStatus, target: CardStatus) -> CardStatus:
    """Return `target`, or raise `NotAllowed`."""
    if target not in _MOVES.get(current, frozenset()):
        raise NotAllowed(f"cannot move a card from {current} to {target}")
    return target
