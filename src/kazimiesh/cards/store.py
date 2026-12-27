"""Cards in SQLite, with their decisions, ratings and waiting times."""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta

from kazimiesh.cards import order
from kazimiesh.core.contracts import CardRecord, CardResult, PastFix, ProblemQueue
from kazimiesh.core import own
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.settings import Settings
from kazimiesh.core.types import (
    REMIND_DAYS,
    Card,
    CardDraft,
    CardKind,
    CardStatus,
    CauseRating,
    Confidence,
    Decision,
    NotAllowed,
    Problem,
    ProblemKey,
    ProblemKind,
    ProblemState,
    Promise,
    RejectReason,
    Risk,
    Verdict,
    move,
    owner_note,
)

LATER_DAYS = 30

_VERSION = re.compile(r"[A-Za-z0-9_.+\-]{1,64}")  # as the export allows it


class QueueFull(ValueError):
    """As many cards are open as the settings allow."""


class CardNotFound(LookupError):
    """There is no card with this id."""


def load_problem(conn: sqlite3.Connection, problem_id: int) -> Problem | None:
    """Read a problem. The queue's contract has no way to ask for one by its id."""
    row = conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
    if row is None:
        return None
    key = ProblemKey(
        ProblemKind(row["kind"]),
        operation=row["operation"],
        error_type=row["error_type"],
        module=row["module"],
        code_location=row["code_location"],
        level=row["level"],
    )
    return Problem(row["id"], row["app_id"], key, ProblemState(row["state"]), row["failed_fixes"])


class SqliteCards:
    def __init__(self, conn: sqlite3.Connection, queue: ProblemQueue, settings: Settings) -> None:
        self._conn = conn
        self._queue = queue
        self._settings = settings

    def open_count(self) -> int:
        query = "SELECT count(*) FROM cards WHERE status = 'open'"
        return self._conn.execute(query).fetchone()[0]

    def places_left(self, app_id: str) -> int:
        """Kazimiesh itself has one card at a time, up to its verdict, beside those of the others: so it
        never takes a place from an application."""
        own_app = self._settings.own_app
        if own_app is not None and app_id == own_app.id:
            active = self._conn.execute(
                "SELECT count(*) FROM cards WHERE app_id = ? AND status IN ('open', 'later', 'in_repair', 'measuring')",
                (app_id,)).fetchone()[0]
            return max(own.MOST_CARDS - active, 0)
        waiting = self._conn.execute(
            "SELECT count(*) FROM cards WHERE status = 'open' AND app_id IS NOT ?", (own_app and own_app.id,)).fetchone()[0]
        return max(self._settings.max_open_cards - waiting, 0)

    def unannounced(self) -> int:
        """Count the waiting cards that the owner was not told about."""
        query = "SELECT count(*) FROM cards WHERE status = 'open' AND announced = 0"
        return self._conn.execute(query).fetchone()[0]

    def mark_announced(self) -> None:
        with transaction(self._conn):
            self._conn.execute("UPDATE cards SET announced = 1 WHERE status = 'open'")

    def create(self, app_id: str, draft: CardDraft, now: datetime) -> Card:
        promise = draft.promise
        if promise is not None and not (
            math.isfinite(promise.target) and promise.target >= 0 and promise.days >= 1
        ):
            raise ValueError("promise_invalid")
        with transaction(self._conn):
            # Counted under the write lock, so two at once cannot pass the limit.
            if self.places_left(app_id) <= 0:
                raise QueueFull("queue_full")
            problem = load_problem(self._conn, draft.problem_id)
            if problem is None or problem.app_id != app_id:
                raise ValueError("problem_unknown")
            active = self._conn.execute(
                "SELECT 1 FROM cards WHERE problem_id = ?"
                " AND status IN ('open', 'later', 'in_repair', 'measuring')",
                (draft.problem_id,),
            ).fetchone()
            if active:
                raise NotAllowed("the problem already has an active card")
            card_id = self._conn.execute(
                "INSERT INTO cards (app_id, problem_id, kind, evidence, cause, cause_location,"
                " confidence, fix, risk, promise_target, promise_days, language, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    app_id,
                    draft.problem_id,
                    draft.kind,
                    draft.evidence,
                    draft.cause,
                    draft.cause_location,
                    draft.confidence,
                    draft.fix,
                    draft.risk,
                    None if promise is None else promise.target,
                    None if promise is None else promise.days,
                    draft.language,
                    utc_text(now),
                ),
            ).lastrowid
        return self._card(card_id)

    def get(self, card_id: int) -> Card | None:
        row = self._conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        return None if row is None else _read(row)

    def list(self, status: CardStatus | None = None) -> Sequence[Card]:
        rows = self._conn.execute(
            "SELECT * FROM cards WHERE ?1 IS NULL OR status = ?1 ORDER BY id", (status,)
        )
        return [_read(row) for row in rows]

    def decide(
        self,
        card_id: int,
        decision: Decision,
        now: datetime,
        reason: RejectReason | None = None,
        note: str | None = None,
    ) -> Card:
        note = owner_note(note)
        if note is not None and decision != Decision.NO:
            raise ValueError("a note belongs only to a no")
        if (reason is not None) != (decision == Decision.NO):
            raise ValueError("a reason is needed for no, and only for no")
        target = {
            Decision.YES: CardStatus.IN_REPAIR,
            Decision.NO: CardStatus.REJECTED,
            Decision.LATER: CardStatus.LATER,
        }[decision]
        decided_at = utc_text(now)
        reject = None
        if decision == Decision.NO:
            # Computed before the transaction: the ranking must not hold the write lock.
            reject = self._queue.prepare_rejection(self._card(card_id).draft.problem_id)
        with transaction(self._conn):
            card = self._card(card_id)
            status = move(card.status, target)
            hidden = None
            if decision == Decision.LATER:
                hidden = (now.astimezone(UTC).date() + timedelta(days=LATER_DAYS)).isoformat()
            self._conn.execute(
                "UPDATE cards SET status = ?, hidden_until = ? WHERE id = ?",
                (status, hidden, card_id),
            )
            self._conn.execute(
                "INSERT INTO decisions (card_id, decision, reason, decided_at, note) VALUES (?, ?, ?, ?, ?)",
                (card_id, decision, reason, decided_at, note),
            )
            if decision == Decision.NO:
                # In the same transaction: the card and its problem change together or not at all.
                reject()
        return self._card(card_id)

    def rate_cause(self, card_id: int, rating: CauseRating, now: datetime, note: str | None = None) -> None:
        note = owner_note(note)
        with transaction(self._conn):
            self._card(card_id)
            self._conn.execute(
                "INSERT INTO cause_ratings (card_id, rating, rated_at, note) VALUES (?, ?, ?, ?)",
                (card_id, rating, utc_text(now), note),
            )

    def set_release(
        self, card_id: int, *, version: str | None = None, day: date | None = None
    ) -> Card:
        if (version is None) == (day is None):
            raise ValueError("give a version or a day")
        if version is not None:
            version = version.strip()
            if not _VERSION.fullmatch(version):
                raise ValueError("version_invalid")
        elif type(day) is not date:
            raise ValueError("day_invalid")
        with transaction(self._conn):
            if self._card(card_id).status != CardStatus.IN_REPAIR:
                raise NotAllowed("only a card in repair takes a release")
            self._conn.execute(
                "UPDATE cards SET release_version = ?, release_day = ? WHERE id = ?",
                (version, None if day is None else day.isoformat(), card_id),
            )
        return self._card(card_id)

    def recognise_releases(
        self, app_id: str, marks: Mapping[int, datetime], version: str | None, day: date
    ) -> list[int]:
        """Record the release of the cards in repair that a commit in the running code is for.

        A commit older than its card belongs to a card of an earlier database. What the owner recorded
        stays, and so does a change that the service releases itself, which it follows step by step,
        unless that release came to nothing."""
        if version is not None and not _VERSION.fullmatch(version):
            version = None
        recorded = []
        with transaction(self._conn):
            for card_id, moment in sorted(marks.items()):
                changed = self._conn.execute(
                    "UPDATE cards SET release_version = ?, release_day = ?"
                    " WHERE id = ? AND app_id = ? AND status = 'in_repair' AND created_at <= ?"
                    "  AND release_version IS NULL AND release_day IS NULL"
                    "  AND NOT EXISTS (SELECT 1 FROM changes c JOIN release_steps s ON s.id ="
                    "    (SELECT max(id) FROM release_steps WHERE change_id = c.id)"
                    "   WHERE c.card_id = cards.id AND s.step NOT IN ('failed', 'rolled_back'))",
                    (version, None if version is not None else day.isoformat(), card_id, app_id, utc_text(moment)),
                )
                if changed.rowcount == 1:
                    recorded.append(card_id)
        return recorded

    def work_order(self, card_id: int) -> str:
        card = self._card(card_id)
        return order.render(card, load_problem(self._conn, card.draft.problem_id))

    def history(self, problem_id: int, *, before_card: int | None = None) -> Sequence[PastFix]:
        rows = self._conn.execute(
            "SELECT c.fix, c.cause, d.decision, d.reason,"
            " (SELECT verdict FROM verdicts WHERE card_id = c.id AND final = 1"
            "  ORDER BY id DESC LIMIT 1) AS verdict"
            " FROM cards c LEFT JOIN decisions d"
            "  ON d.id = (SELECT max(id) FROM decisions WHERE card_id = c.id)"
            " WHERE c.problem_id = ?1 AND (?2 IS NULL OR c.id < ?2) ORDER BY c.created_at, c.id",
            (problem_id, before_card),
        )
        return [
            PastFix(
                row["fix"],
                row["cause"],
                _optional(Decision, row["decision"]),
                _optional(RejectReason, row["reason"]),
                _optional(Verdict, row["verdict"]),
            )
            for row in rows
        ]

    def record(self, card_id: int) -> CardRecord:
        self._card(card_id)
        rating = self._newest("SELECT rating FROM cause_ratings WHERE card_id = ?", card_id)
        reason = self._newest(
            "SELECT reason FROM decisions WHERE card_id = ? AND decision = 'no'", card_id
        )
        approved = self._newest(
            "SELECT decided_at FROM decisions WHERE card_id = ? AND decision = 'yes'", card_id
        )
        verdict = self._conn.execute(
            "SELECT * FROM verdicts WHERE card_id = ? AND final = 1 ORDER BY id DESC LIMIT 1",
            (card_id,),
        ).fetchone()
        result = None
        if verdict is not None:
            result = CardResult(
                Verdict(verdict["verdict"]),
                verdict["before_value"],
                verdict["after_value"],
                verdict["before_calls"],
                verdict["after_calls"],
                date.fromisoformat(verdict["first_day"]),
                date.fromisoformat(verdict["last_day"]),
            )
        return CardRecord(
            _optional(CauseRating, rating),
            _optional(RejectReason, reason),
            None if approved is None else read_utc(approved).date(),
            result,
            self._newest("SELECT note FROM cause_ratings WHERE card_id = ?", card_id),
            self._newest("SELECT note FROM decisions WHERE card_id = ? AND decision = 'no'", card_id),
        )

    def _newest(self, query: str, card_id: int) -> str | None:
        row = self._conn.execute(f"{query} ORDER BY id DESC LIMIT 1", (card_id,)).fetchone()
        return None if row is None else row[0]

    def wake(self, today: date) -> int:
        """Open hidden cards again, the oldest first, as far as there are free places."""
        with transaction(self._conn):
            due = self._conn.execute(
                "SELECT id, app_id, status FROM cards WHERE status = 'later' AND hidden_until <= ?"
                " ORDER BY created_at, id",
                (today.isoformat(),),
            ).fetchall()
            own_app = self._settings.own_app
            own_id = own_app and own_app.id
            others = [row for row in due if row["app_id"] != own_id]
            # The one card about Kazimiesh itself has a place beside those of the others.
            rows = [*others[:self.places_left("")], *(row for row in due if row["app_id"] == own_id)]
            for row in rows:
                status = move(CardStatus(row["status"]), CardStatus.OPEN)
                self._conn.execute(
                    "UPDATE cards SET status = ?, hidden_until = NULL, announced = 0 WHERE id = ?",
                    (status, row["id"]),
                )
        return len(rows)

    def reminders(self, today: date) -> Sequence[Card]:
        """Give the cards in repair for 60 days that the owner was not reminded of."""
        said_yes_until = (today - timedelta(days=REMIND_DAYS)).isoformat()
        rows = self._conn.execute(
            "SELECT * FROM cards c WHERE status = 'in_repair' AND reminded_at IS NULL"
            " AND (SELECT substr(max(decided_at), 1, 10) FROM decisions"
            "      WHERE card_id = c.id AND decision = 'yes') <= ?"
            " ORDER BY id",
            (said_yes_until,),
        ).fetchall()
        return [_read(row) for row in rows]

    def mark_reminded(self, cards: Sequence[Card], today: date) -> None:
        """Each card is reminded of once."""
        reminded_at = utc_text(datetime.combine(today, time(), UTC))
        with transaction(self._conn):
            for card in cards:
                self._conn.execute("UPDATE cards SET reminded_at = ? WHERE id = ?", (reminded_at, card.id))

    def _card(self, card_id: int) -> Card:
        card = self.get(card_id)
        if card is None:
            raise CardNotFound("card_unknown")
        return card


def _optional(kind, value):
    return None if value is None else kind(value)


def _read(row: sqlite3.Row) -> Card:
    promise = None
    if row["promise_target"] is not None:
        promise = Promise(row["promise_target"], row["promise_days"])
    draft = CardDraft(
        problem_id=row["problem_id"],
        kind=CardKind(row["kind"]),
        evidence=row["evidence"],
        cause=row["cause"],
        cause_location=row["cause_location"],
        confidence=_optional(Confidence, row["confidence"]),
        fix=row["fix"],
        risk=Risk(row["risk"]),
        promise=promise,
        language=row["language"],
    )
    return Card(
        id=row["id"],
        app_id=row["app_id"],
        draft=draft,
        status=CardStatus(row["status"]),
        created_at=read_utc(row["created_at"]),
        hidden_until=_optional(date.fromisoformat, row["hidden_until"]),
        release_version=row["release_version"],
        release_day=_optional(date.fromisoformat, row["release_day"]),
    )
