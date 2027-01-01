"""Which approved card or idea the workshop takes next, and what becomes of the result.

The workshop works only for applications where it is switched on, one thing at a time, under the same
lock and from the same monthly limit as the diagnosis. Cards come first. An idea is built only where
releases are switched on as well; elsewhere its owner builds it with a file.
"""

import logging
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.messages import NOT_BUILT, NOT_REPAIRED, READY, TOO_DEAR, Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import UNFINISHED, Subject
from kazimiesh.core.own import is_own_code
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import Card, CardStatus
from kazimiesh.core.version import engine_version
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.model import Model
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaStatus, awaits_build
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.workshop import talk
from kazimiesh.workshop.paths import RepoRules
from kazimiesh.workshop.repair import Workshop, order_of_idea, remove
from kazimiesh.workshop.repo import RepoError, head
from kazimiesh.workshop.runner import Runner

MOST_RUNS = 5  # of the workshop for one card or idea, until the owner asks for more
# Of the runs of an idea that were paid for and then met a limit: it costs more than the limit allows,
# and waiting for the next month would buy the same again.
MOST_TOO_DEAR = 2
_AFTER_FAILURE = timedelta(hours=1)
_AFTER_LIMIT = timedelta(days=1)
_KEEP_CLONES = timedelta(days=7)  # of changes that are over
# Not the fault of the fix: such a run is tried again on its own.
_PASSING = ("tester_unavailable", "tester_failed", "workshop_failed", "git_failed", "cost_not_written", "interrupted",
            "copy_unreadable", "paused")
_LIMIT = "budget_reached"
SPENT = (_LIMIT, "own_budget_reached", "growth_budget_reached")  # nothing was wrong with the change
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Repaired:
    card_id: int | None
    reason: str
    idea_id: int | None = None


def passes(reason: str) -> bool:
    """Say whether the workshop tries again by itself after this result."""
    return (reason in _PASSING or reason in SPENT
            or (reason.startswith("model_") and reason != "model_context_window_exceeded"))


def next_card(conn: sqlite3.Connection, settings: Settings, now: datetime) -> Card | None:
    """Give the first approved card that waits for the workshop now."""
    apps = _workshop_apps(conn, settings)
    if not apps:
        return None
    for card in SqliteCards(conn, SqliteQueue(conn, settings), settings).list(CardStatus.IN_REPAIR):
        if (card.app_id in apps
                and card.release_version is None and card.release_day is None
                and _waits(conn, Subject("card", card.id), apps[card.app_id], now)):
            return card
    return None


def next_build(conn: sqlite3.Connection, settings: Settings, now: datetime) -> Idea | None:
    """Give the oldest idea that is to be built now."""
    apps = {key: app for key, app in _workshop_apps(conn, settings).items() if app.release.enabled}
    if not apps:
        return None
    ideas = SqliteIdeas(conn, settings)
    for idea in ideas.list(status=IdeaStatus.BUILDING):
        if (idea.app_id in apps and idea.draft is not None and awaits_build(idea) and not ideas.held(idea.id)
                and _waits(conn, Subject("idea", idea.id), apps[idea.app_id], now)):
            return idea
    return None


def next_work(conn: sqlite3.Connection, settings: Settings, now: datetime) -> Card | Idea | None:
    return next_card(conn, settings, now) or next_build(conn, settings, now)


def _workshop_apps(conn: sqlite3.Connection, settings: Settings) -> dict[str, AppSettings]:
    return {app.id: app for app in settings.apps
            if app.workshop.enabled and not app.own and not is_paused(conn, app.id)}


def runs_since_order(conn: sqlite3.Connection, subject: Subject | int) -> list[sqlite3.Row]:
    """Give the runs since the owner last asked for a change, oldest first."""
    subject = Subject.of(subject)
    order = SqliteChanges(conn).last_again(subject)
    return conn.execute(
        f"SELECT * FROM repairs WHERE {subject.kind}_id = ? AND order_id = ? ORDER BY id",
        (subject.id, order)).fetchall()


def given_up(runs: list[sqlite3.Row]) -> bool:
    return sum(run["reason"] not in (*SPENT, "paused") for run in runs) >= MOST_RUNS


def too_dear(conn: sqlite3.Connection, runs: list[sqlite3.Row], ending: tuple[int, str] | None = None) -> bool:
    """Whether an idea was paid for twice and could not be finished within the limits. A run that met a
    limit before its first call does not count. `ending`: the run that is just being closed, and how."""
    found = 0
    for run in runs:
        reason = ending[1] if ending and run["id"] == ending[0] else run["reason"]
        if reason in SPENT and conn.execute(
                "SELECT 1 FROM model_calls WHERE repair_id = ?", (run["id"],)).fetchone() is not None:
            found += 1
    return found >= MOST_TOO_DEAR


def _waits(conn: sqlite3.Connection, subject: Subject, app: AppSettings, now: datetime) -> bool:
    store = SqliteChanges(conn)
    if subject.kind == "idea":
        newest = next(iter(store.of_subject(subject)), None)
        # A release that began is never followed by a build that nobody asked for, whatever became of the
        # note of the run: one of them may have been lost when the process was killed.
        if newest is not None and newest.steps and not (newest.over and store.last_again(subject)):
            return False
    runs = runs_since_order(conn, subject)
    if not runs:
        return True
    if given_up(runs) or (subject.kind == "idea" and too_dear(conn, runs)):
        return False
    last = runs[-1]
    if last["finished_at"] is None:
        return True  # cut off: no other run is under way, or this one would hold the lock
    reason, ended = last["reason"], read_utc(last["finished_at"])
    if reason == "paused":
        return True  # a paused application is not asked about at all
    if subject.kind == "idea" and reason in SPENT:
        return ended.strftime("%Y-%m") != now.astimezone(UTC).strftime("%Y-%m")  # the limits of ideas are monthly
    if reason == _LIMIT:
        return now - ended >= _AFTER_LIMIT
    if passes(reason):
        return now - ended >= _AFTER_FAILURE
    if reason != "ready":
        return False
    newest = next(iter(store.of_subject(subject)), None)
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
    idea_author: Model | None = None,
) -> Repaired | None:
    """Let the workshop work on the next card or idea. The caller holds the lock of the weekly diagnosis.

    `idea_author` writes the changes of ideas; None: `author` does."""
    now = clock()
    clean(conn, work_root, now)
    _settle(conn, settings, clock)
    SqliteIdeas(conn, settings).start_after_pause(now)
    work = next_work(conn, settings, now)
    if work is None:
        return None
    idea = work if isinstance(work, Idea) else None
    subject = Subject("card" if idea is None else "idea", work.id)
    app = next(app for app in settings.apps if app.id == work.app_id)
    if idea is not None:
        author = idea_author or author
    store = SqliteChanges(conn)
    with transaction(conn):
        run_id = conn.execute(
            f"INSERT INTO repairs ({subject.kind}_id, order_id, started_at, engine_version, prompt_version, model,"
            " reviewer_model) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (subject.id, store.last_again(subject), utc_text(now), engine_version(),
             talk.prompt_version() if idea is None else talk.idea_prompt_version(),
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
        budget = Budget.of(conn, settings, repair_id=run_id, idea=idea)
        order = store.last_again(subject)
        extra = {} if idea is None else {"wanted": partial(_still_built, conn, settings, idea.id, order),
                                         "halted": partial(is_paused, conn, app.id)}
        workshop = Workshop(budget, author, reviewer, runner_of(app), store, work_root,
                            progress=partial(_note_progress, conn, run_id), **extra)
        try:
            job = work if idea is None else order_of_idea(idea, settings.profile_of(app.id))
            outcome = workshop.repair(job, app, source, base, now, rules_of(app))
            reason, attempts, change = outcome.reason, outcome.attempts, outcome.change
            rejections = outcome.review_rejections
        except Exception as error:
            _log.error("repair failed: %s %d, %s", subject.kind, subject.id, type(error).__name__)
            reason = "workshop_failed"
        except BaseException:
            # Without finished_at, as before: the run is made up, and it shows as cut off.
            with transaction(conn):
                conn.execute("UPDATE repairs SET reason = 'interrupted' WHERE id = ?", (run_id,))
            raise
    # The message first: cut off between the two, it is written again and comes once.
    messages = Messages(conn, clock)
    if reason == "ready":
        # On level 3 the release part decides whether the owner is needed at all, and for an idea it
        # always does.
        if idea is None and (app.autonomy != 3 or not app.release.enabled):
            messages.write(f"change {store.view(app.id, change.commit).id}", subject, READY)
    else:
        runs = runs_since_order(conn, subject)
        dear = idea is not None and too_dear(conn, runs, (run_id, reason))
        wanted = idea is None or _still_built(conn, settings, idea.id, store.last_again(subject))
        if (dear or not passes(reason) or given_up(runs)) and wanted and reason != "not_wanted":
            event = NOT_REPAIRED if idea is None else TOO_DEAR if dear else NOT_BUILT
            messages.write(f"repair {run_id}", subject, event)
    with transaction(conn):
        conn.execute(
            "UPDATE repairs SET finished_at = ?, reason = ?, attempts = max(attempts, ?),"
            " review_rejections = coalesce(?, review_rejections) WHERE id = ?",
            (utc_text(clock()), reason, attempts, rejections, run_id))
    _log.info("repair done: %s %d, %s, %d attempts", subject.kind, subject.id, reason, attempts)
    return Repaired(None, reason, subject.id) if idea is not None else Repaired(subject.id, reason)


def _still_built(conn: sqlite3.Connection, settings: Settings, idea_id: int, order: int) -> bool:
    """Whether the build that was started for this order is still what the owner wants."""
    idea = SqliteIdeas(conn, settings).get(idea_id)
    store = SqliteChanges(conn)
    return awaits_build(idea) and not store.held(idea_id) and store.last_again(Subject("idea", idea_id)) == order


def _settle(conn: sqlite3.Connection, settings: Settings, clock: Callable[[], datetime]) -> None:
    """Close what killed runs of ideas left, and tell the owner when no more will be tried. The caller
    holds the lock, so an unfinished run is a dead one."""
    messages = Messages(conn, clock)
    for idea_id, run, reason in _left_over(conn, settings, clock):
        if reason != "ready":
            messages.write(f"repair {run['id']}", Subject("idea", idea_id), NOT_BUILT)
        if run["finished_at"] is None:
            with transaction(conn):
                conn.execute("UPDATE repairs SET finished_at = ?, reason = ? WHERE id = ?",
                             (utc_text(clock()), reason, run["id"]))


def _left_over(
    conn: sqlite3.Connection, settings: Settings, clock: Callable[[], datetime],
) -> Iterator[tuple[int, sqlite3.Row, str]]:
    """Give what `_settle` still has to do: the idea, its last run and how that run ended. Nothing that
    is done is given again, or the job would stay due for ever."""
    store, messages = SqliteChanges(conn), Messages(conn, clock)
    for idea in SqliteIdeas(conn, settings).list(status=IdeaStatus.BUILDING):
        subject = Subject("idea", idea.id)
        runs = runs_since_order(conn, subject)
        if not runs or not awaits_build(idea) or store.held(idea.id):
            continue
        last, newest = runs[-1], next(iter(store.of_subject(subject)), None)
        if last["finished_at"] is not None:
            # Every try ended outdated: nothing failed at the time, so nothing was said then.
            if (last["reason"] == "ready" and given_up(runs) and newest is not None and newest.outdated
                    and not messages.written(f"repair {last['id']}", NOT_BUILT)):
                yield idea.id, last, "outdated"
        elif (newest is not None and newest.change.releasable and not newest.over
                and newest.saved_at >= read_utc(last["started_at"]) and newest.material.path.exists()):
            yield idea.id, last, "ready"  # saved, and killed before it was noted: not to be paid for again
        elif given_up(runs):
            yield idea.id, last, "interrupted"


def has_work(conn: sqlite3.Connection, settings: Settings, now: datetime) -> bool:
    """Whether `repair_next` would do anything: build, or put right what a pause or a killed run left."""
    if not any(app.workshop.enabled for app in settings.apps):
        return False
    return (next_work(conn, settings, now) is not None
            or next(_left_over(conn, settings, lambda: now), None) is not None
            or bool(SqliteIdeas(conn, settings).waiting_for_a_pause_to_end()))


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
