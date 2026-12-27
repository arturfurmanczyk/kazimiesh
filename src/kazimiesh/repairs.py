"""Which approved card the workshop takes next, and what becomes of the result.

The workshop works only for applications where it is switched on, one card at a time, under the same
lock and from the same monthly limit as the diagnosis.
"""

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.messages import NOT_REPAIRED, READY, Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import UNFINISHED
from kazimiesh.core.own import is_own_code
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import Card, CardStatus
from kazimiesh.core.version import engine_version
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.model import Model
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.workshop import talk
from kazimiesh.workshop.paths import RepoRules
from kazimiesh.workshop.repair import Workshop, remove
from kazimiesh.workshop.repo import RepoError, head
from kazimiesh.workshop.runner import Runner

MOST_RUNS = 5  # of the workshop for one card, until the owner asks for more
_AFTER_FAILURE = timedelta(hours=1)
_AFTER_LIMIT = timedelta(days=1)
_KEEP_CLONES = timedelta(days=7)  # of changes that are over
# Not the fault of the fix: such a run is tried again on its own.
_PASSING = ("tester_unavailable", "tester_failed", "workshop_failed", "git_failed", "cost_not_written", "interrupted",
            "copy_unreadable")
_LIMIT = "budget_reached"
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Repaired:
    card_id: int
    reason: str


def passes(reason: str) -> bool:
    """Say whether the workshop tries again by itself after this result."""
    return (reason in _PASSING or reason == _LIMIT
            or (reason.startswith("model_") and reason != "model_context_window_exceeded"))


def next_card(conn: sqlite3.Connection, settings: Settings, now: datetime) -> Card | None:
    """Give the first approved card that waits for the workshop now."""
    apps = {app.id: app for app in settings.apps if app.workshop.enabled and not app.own and not is_paused(conn, app.id)}
    if not apps:
        return None
    for card in SqliteCards(conn, SqliteQueue(conn, settings), settings).list(CardStatus.IN_REPAIR):
        if (card.app_id in apps
                and card.release_version is None and card.release_day is None
                and _waits(conn, card, apps[card.app_id], now)):
            return card
    return None


def runs_since_order(conn: sqlite3.Connection, card_id: int) -> list[sqlite3.Row]:
    """Give the runs since the owner last asked for a fix, oldest first."""
    order = SqliteChanges(conn).last_again(card_id)
    return conn.execute(
        "SELECT * FROM repairs WHERE card_id = ? AND order_id = ? ORDER BY id", (card_id, order)).fetchall()


def given_up(runs: list[sqlite3.Row]) -> bool:
    return sum(run["reason"] != _LIMIT for run in runs) >= MOST_RUNS


def _waits(conn: sqlite3.Connection, card: Card, app: AppSettings, now: datetime) -> bool:
    runs = runs_since_order(conn, card.id)
    if not runs:
        return True
    if given_up(runs):
        return False
    last = runs[-1]
    if last["finished_at"] is None:
        return True  # cut off: no other run is under way, or this one would hold the lock
    reason, ended = last["reason"], read_utc(last["finished_at"])
    if reason == _LIMIT:
        return now - ended >= _AFTER_LIMIT
    if passes(reason):
        return now - ended >= _AFTER_FAILURE
    if reason != "ready":
        return False
    newest = next(iter(SqliteChanges(conn).of_card(card.id)), None)
    if newest is None or not newest.outdated:
        return False
    # Main has moved. On the same old copy of the code the next fix would be outdated as well.
    try:
        return head(Path(app.code_path)) != newest.change.base_commit
    except RepoError:
        return False


def repair_next(
    settings: Settings,
    conn: sqlite3.Connection,
    author: Model,
    reviewer: Model,
    runner_of: Callable[[AppSettings], Runner],
    work_root: Path,
    clock: Callable[[], datetime],
) -> Repaired | None:
    """Let the workshop work on the next card. The caller holds the lock of the weekly diagnosis."""
    now = clock()
    clean(conn, work_root, now)
    card = next_card(conn, settings, now)
    if card is None:
        return None
    app = next(app for app in settings.apps if app.id == card.app_id)
    store = SqliteChanges(conn)
    with transaction(conn):
        run_id = conn.execute(
            "INSERT INTO repairs (card_id, order_id, started_at, engine_version, prompt_version, model,"
            " reviewer_model) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (card.id, store.last_again(card.id), utc_text(now), engine_version(), talk.prompt_version(),
             getattr(author, "name", None), getattr(reviewer, "name", None)),
        ).lastrowid
    attempts, change, rejections = 0, None, None
    try:
        source = Path(app.code_path)
        own_code = is_own_code(source)  # also when the settings call it by another name
        base = None if own_code else head(source)
    except RepoError:
        own_code, base = False, None
    if base is None:
        reason = "own_code" if own_code else "copy_unreadable"
    else:
        budget = Budget.of(conn, settings, repair_id=run_id)
        workshop = Workshop(budget, author, reviewer, runner_of(app), store, work_root,
                            progress=partial(_note_progress, conn, run_id))
        try:
            outcome = workshop.repair(card, app, source, base, now, rules_of(app))
            reason, attempts, change = outcome.reason, outcome.attempts, outcome.change
            rejections = outcome.review_rejections
        except Exception as error:
            _log.error("repair failed: card %d, %s", card.id, type(error).__name__)
            reason = "workshop_failed"
        except BaseException:
            # Without finished_at, as before: the run is made up, and it shows as cut off.
            with transaction(conn):
                conn.execute("UPDATE repairs SET reason = 'interrupted' WHERE id = ?", (run_id,))
            raise
    # The message first: cut off between the two, it is written again and comes once.
    messages = Messages(conn, clock)
    if reason == "ready":
        # On level 3 the release part decides whether the owner is needed at all.
        if app.autonomy != 3 or not app.release.enabled:
            messages.write(f"change {store.view(app.id, change.commit).id}", card.id, READY)
    elif not passes(reason) or given_up([*runs_since_order(conn, card.id)]):
        messages.write(f"repair {run_id}", card.id, NOT_REPAIRED)
    with transaction(conn):
        conn.execute(
            "UPDATE repairs SET finished_at = ?, reason = ?, attempts = max(attempts, ?),"
            " review_rejections = coalesce(?, review_rejections) WHERE id = ?",
            (utc_text(clock()), reason, attempts, rejections, run_id))
    _log.info("repair done: card %d, %s, %d attempts", card.id, reason, attempts)
    return Repaired(card.id, reason)


def _note_progress(conn: sqlite3.Connection, run_id: int, attempts: int, rejections: int) -> None:
    with transaction(conn):
        conn.execute("UPDATE repairs SET attempts = ?, review_rejections = ? WHERE id = ?",
                     (attempts, rejections, run_id))


def rules_of(app: AppSettings) -> RepoRules:
    given = {name: getattr(app.workshop, name) for name in ("command", "test_folders", "test_names")}
    return RepoRules(**{name: value for name, value in given.items() if value is not None})


def clean(conn: sqlite3.Connection, work_root: Path, now: datetime) -> None:
    """Remove the clones that nobody needs any more, and what a killed run left."""
    known = SqliteChanges(conn).paths()
    for app_folder in work_root.iterdir() if work_root.is_dir() else ():
        for folder in app_folder.iterdir():
            view = known.get(folder / "code")
            finished = view is not None and (view.over or not view.newest or bool(view.steps))
            if view is None or (finished and view.last_step not in UNFINISHED and now - view.saved_at >= _KEEP_CLONES):
                remove(folder)
