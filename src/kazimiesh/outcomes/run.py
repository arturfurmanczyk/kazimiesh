"""Measure the cards whose fix was released, and tell the queue the result."""

import sqlite3
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

from kazimiesh.cards.store import load_problem
from kazimiesh.core.contracts import CardStore, ProblemQueue, SignalStore
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.types import (
    Card,
    CardKind,
    CardStatus,
    ProblemState,
    Verdict,
    move,
)
from kazimiesh.outcomes.measure import Judgement, judge

BEFORE_DAYS = 28
FIRST_DAYS = 14
LAST_DAYS = 56


@dataclass(frozen=True)
class Measured:
    card_id: int
    problem_id: int
    verdict: Verdict | None  # None: a needs_data card, which is closed and not measured


def measure_releases(
    conn: sqlite3.Connection,
    cards: CardStore,
    signals: SignalStore,
    queue: ProblemQueue,
    today: date,
) -> list[Measured]:
    """Give the cards closed by this run. `queue` must work on the same connection."""
    waiting = [*cards.list(CardStatus.IN_REPAIR), *cards.list(CardStatus.MEASURING)]
    closed = (_measure(conn, card, signals, queue, today) for card in waiting)
    return [result for result in closed if result is not None]


def _measure(
    conn: sqlite3.Connection,
    card: Card,
    signals: SignalStore,
    queue: ProblemQueue,
    today: date,
) -> Measured | None:
    release = card.release_day
    if release is None and card.release_version is not None:
        release = signals.version_first_seen(card.app_id, card.release_version)
    # A release older than the card is measured too: its numbers come from history.
    if release is None or release > today:
        return None
    problem_id = card.draft.problem_id

    if card.draft.kind == CardKind.NEEDS_DATA:
        with transaction(conn):
            if not _advance(conn, card, CardStatus.CLOSED, release):
                return None
            queue.set_state(problem_id, ProblemState.QUEUED)
        return Measured(card.id, problem_id, None)

    if card.status == CardStatus.IN_REPAIR:
        with transaction(conn):
            if not _advance(conn, card, CardStatus.MEASURING, release):
                return None
        card = replace(card, status=CardStatus.MEASURING, release_day=release)

    # Full days after the release: neither the release day nor today is one of them.
    elapsed = (today - release).days - 1
    if elapsed < min(max(FIRST_DAYS, card.draft.promise.days), LAST_DAYS):
        return None
    problem = load_problem(conn, problem_id)
    first = release + timedelta(days=1)
    last = release + timedelta(days=min(elapsed, LAST_DAYS))
    judgement = judge(
        problem.key.kind,
        signals.totals(problem, release - timedelta(days=BEFORE_DAYS), release - timedelta(days=1)),
        signals.totals(problem, first, last),
        card.draft.promise,
        release_day=release,
        last_chance=elapsed >= LAST_DAYS,
    )
    if judgement is None:
        return None

    with transaction(conn):
        if not _advance(conn, card, CardStatus.CLOSED, release):
            return None
        _record(conn, card.id, judgement, first, last, today)
        if judgement.verdict == Verdict.HELPED:
            queue.set_state(problem_id, ProblemState.SOLVED)
        else:
            failed = judgement.verdict in (Verdict.NO_CHANGE, Verdict.WORSE)
            queue.set_state(problem_id, ProblemState.QUEUED, failed_fix=failed)
    return Measured(card.id, problem_id, judgement.verdict)


def _advance(conn: sqlite3.Connection, card: Card, target: CardStatus, release: date) -> bool:
    """Move the card; False, to try again next run, when it changed since it was read."""
    changed = conn.execute(
        "UPDATE cards SET status = ?, release_day = ?"
        " WHERE id = ? AND status = ? AND release_version IS ? AND release_day IS ?",
        (
            move(card.status, target),
            release.isoformat(),
            card.id,
            card.status,
            card.release_version,
            None if card.release_day is None else card.release_day.isoformat(),
        ),
    )
    return changed.rowcount == 1


def _record(
    conn: sqlite3.Connection,
    card_id: int,
    judgement: Judgement,
    first: date,
    last: date,
    today: date,
) -> None:
    # first_day and last_day are the first and last day of the judged period AFTER the
    # release. The queue relies on it: a solved problem returns only because of days later
    # than last_day.
    conn.execute(
        "INSERT INTO verdicts (card_id, verdict, before_value, after_value, before_calls,"
        " after_calls, first_day, last_day, final, decided_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (
            card_id,
            judgement.verdict,
            judgement.before_value,
            judgement.after_value,
            judgement.before_calls,
            judgement.after_calls,
            first.isoformat(),
            last.isoformat(),
            utc_text(datetime.combine(today, time(), UTC)),
        ),
    )
