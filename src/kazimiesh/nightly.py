"""What the service does on its own: collect and measure every night, diagnose once a week.

Both take `now` and an open database. One application that fails does not stop the others.
Logs carry application ids, codes and counts only.
"""

import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kazimiesh.cards.store import SqliteCards
from kazimiesh.core.contracts import Notifier
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.types import CardStatus
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.code import CodeReader, Hiding
from kazimiesh.diagnosis.diagnose import run as diagnose_application
from kazimiesh.diagnosis.model import Model
from kazimiesh.growth.jobs import measure_ideas
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.outcomes.run import measure_releases
from kazimiesh.signals.collect import collect
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.signals.store import SqliteSignals
from kazimiesh.source import CopyError, is_commit

_log = logging.getLogger(__name__)

# Reasons of BudgetReached. Such a week is not tried again on its own, only by hand.
BUDGET_STOPS = ("budget_reached", "cost_not_written")


@dataclass(frozen=True)
class NightReport:
    failed: tuple[str, ...]  # ids of the applications that could not be collected or measured
    measured: int  # cards closed
    reminded: int


@dataclass(frozen=True)
class WeekReport:
    failed: tuple[str, ...]
    woken: int  # postponed cards that wait again
    made: int  # new cards
    failure: str | None = None  # why the run is not done and has to be tried again


class _CardsOf:
    """The cards of one application, so that measuring one cannot stop on the card of another."""

    def __init__(self, cards: SqliteCards, app_id: str) -> None:
        self._cards = cards
        self._app_id = app_id

    def list(self, status: CardStatus | None = None):
        return [card for card in self._cards.list(status) if card.app_id == self._app_id]


def latest_slot(job: str, settings: Settings, now: datetime) -> datetime:
    """The last time, not after `now`, at which the job was to start."""
    now = now.astimezone(UTC)
    hour = settings.night_at if job == "night" else settings.diagnosis_at
    slot = datetime.combine(now.date(), hour, UTC)
    step = timedelta(days=1)
    if job == "week":
        step = timedelta(days=7)
        slot -= timedelta(days=(now.weekday() - settings.diagnosis_day) % 7)
    return slot if slot <= now else slot - step


def _tell(notifier: Notifier | None, cards: SqliteCards, panel_url: str) -> None:
    """Say that cards wait, from the cards and not from one run: what was not sent goes again."""
    if notifier is not None and cards.unannounced():
        if notifier.cards_waiting(cards.open_count(), panel_url):
            cards.mark_announced()


def _recognise(app: AppSettings, version: str | None, marks_of: Callable[[AppSettings, str | None], Mapping[int, datetime]],
               record: Callable, what: str, today: date) -> None:
    """Record the release of the cards or ideas whose mark is in the code that runs."""
    try:
        marks = marks_of(app, version)
    except CopyError as error:  # the owner can still record a release by hand
        _log.warning("releases not recognised: app %s, %s", app.id, error)
        return
    # On a branch only a commit names a release: another version may be the same for years.
    named = app.release_by == "version" and (not app.code_branch or is_commit(version))
    for number in record(app.id, marks, version if named else None, today):
        _log.info("release recognised: app %s, %s %d", app.id, what, number)


def night(
    settings: Settings,
    conn: sqlite3.Connection,
    fetch_of: Callable[[AppSettings], Callable[[], str]],
    now: datetime,
    *,
    notifier: Notifier | None = None,
    panel_url: str = "",
    clock: Callable[[], datetime] | None = None,
    update_code: Callable[[AppSettings, str | None], None] | None = None,
    marks_of: Callable[[AppSettings, str | None], Mapping[int, datetime]] | None = None,
    idea_marks_of: Callable[[AppSettings, str | None], Mapping[int, datetime]] | None = None,
) -> NightReport:
    """Collect the export of every application, rank its problems and measure its releases and ideas.

    `update_code` brings the copy of the code to the version that the export reports.
    `marks_of` then gives the cards that this code says it is for, and `idea_marks_of` the ideas; see
    `source.marked_cards` and `source.marked_ideas`."""
    today = now.astimezone(UTC).date()
    signals = SqliteSignals(conn)
    queue = SqliteQueue(conn, settings)
    cards = SqliteCards(conn, queue, settings)
    ideas = SqliteIdeas(conn, settings)
    failed, measured = [], 0
    try:
        ideas.wake(today)
    except Exception as error:
        _log.error("ideas not woken: %s", type(error).__name__)
    for app in settings.apps:
        try:
            error_code = None
            if app.watched:
                collected = collect(conn, app, signals, fetch_of(app), now, clock=clock,
                                    profile=settings.profile_of(app.id))
                error_code = collected.error
                if error_code:
                    _log.warning("collect failed: app %s, %s", app.id, error_code)
                    failed.append(app.id)
                else:
                    _log.info("collected: app %s, %d rows, %d rejected",
                              app.id, collected.row_count, collected.rejected)
            # A part without a source has its code all the same, for the ideas about it.
            if not error_code and update_code is not None and app.code_remote:
                try:
                    version = signals.latest_version(app.id)
                    update_code(app, version)
                    if marks_of is not None:
                        _recognise(app, version, marks_of, cards.recognise_releases, "card", today)
                    if idea_marks_of is not None:
                        _recognise(app, version, idea_marks_of, ideas.recognise, "idea", today)
                except CopyError as error:  # the old copy stays
                    _log.error("code not updated: app %s, %s", app.id, error, extra={"error_code": str(error)})
                    failed.append(app.id)
            queue.refresh(app.id, today)
            measured += len(measure_releases(conn, _CardsOf(cards, app.id), signals, queue, today))
            # After the repairs, and on their own: an idea that fails costs no repair its verdict.
            try:
                measure_ideas(conn, settings, app.id, today, now=now)
            except Exception as error:
                _log.error("ideas not measured: app %s, %s", app.id, type(error).__name__)
        except Exception as error:
            # Only the type: the message of an unknown error may contain anything.
            _log.error("night failed: app %s, %s", app.id, type(error).__name__)
            failed.append(app.id)
    reminded = 0
    _tell(notifier, cards, panel_url)
    if notifier is not None:
        due = cards.reminders(today)
        # Marked only once it is sent, so that the next night tries again.
        if due and notifier.releases_waiting(len(due), panel_url):
            cards.mark_reminded(due, today)
            reminded = len(due)
    _log.info("night done: %d failed, %d measured, %d reminded", len(failed), measured, reminded)
    return NightReport(tuple(dict.fromkeys(failed)), measured, reminded)


def week(
    settings: Settings,
    conn: sqlite3.Connection,
    model: Model,
    now: datetime,
    *,
    notifier: Notifier | None = None,
    panel_url: str = "",
) -> WeekReport:
    """Open postponed cards again, diagnose the first problems and tell the owner once.

    Only one may work on a database at a time; the caller holds the lock.
    """
    signals = SqliteSignals(conn)
    queue = SqliteQueue(conn, settings)
    cards = SqliteCards(conn, queue, settings)
    budget = Budget.of(conn, settings)
    woken = cards.wake(now.astimezone(UTC).date())
    slot = latest_slot("week", settings, now)
    done = _done_apps(conn, slot)
    failed, made, failures = [], 0, []
    for app in settings.apps:
        # Without a source there is nothing to diagnose, and CodeReader of an empty path would read
        # the folder the service runs in.
        if app.id in done or not app.watched:
            continue
        if is_paused(conn, app.id):  # its turn comes in the first week after the pause
            _log.info("diagnosis skipped: app %s is paused", app.id)
            continue
        down, spent = [], []
        try:
            made += diagnose_application(
                app, queue, cards, signals, CodeReader(Path(app.code_path), Hiding.of(app)), model, budget, settings, now,
                unavailable=lambda: down.append(True), slot=slot, stopped=spent.append,
            )
            failure = None
        except Exception as error:
            _log.error("diagnosis failed: app %s, %s", app.id, type(error).__name__)
            failed.append(app.id)
            failure = "diagnosis_failed"
        if spent:
            failure = spent[0]
        elif down:
            failure = "model_unavailable"
        elif not _has_data(conn, app.id):
            failure = failure or "no_data"  # before the first collection that brought something
        _record(conn, slot, app.id, failure)
        failures.append(failure)
    _tell(notifier, cards, panel_url)
    _log.info("week done: %d failed, %d woken, %d new cards", len(failed), woken, made)
    worst = next((f for f in (*BUDGET_STOPS, "model_unavailable", "no_data", "diagnosis_failed") if f in failures), None)
    return WeekReport(tuple(failed), woken, made, worst)


def _done_apps(conn: sqlite3.Connection, slot: datetime) -> set[str]:
    rows = conn.execute("SELECT app_id FROM week_apps WHERE slot = ? AND failure IS NULL", (utc_text(slot),))
    return {row[0] for row in rows}


def _has_data(conn: sqlite3.Connection, app_id: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM covered_days WHERE app_id = ? LIMIT 1", (app_id,)).fetchone())


def _record(conn: sqlite3.Connection, slot: datetime, app_id: str, failure: str | None) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT OR REPLACE INTO week_apps (slot, app_id, failure) VALUES (?, ?, ?)",
            (utc_text(slot), app_id, failure),
        )
