"""What the service does with ideas on its own: draft the card of a new one, and measure what was released.

The caller holds the lock of the database. One idea that fails stops nothing else.
Logs carry numbers of ideas, application ids and codes only."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from kazimiesh.core.export import MAX_DAYS
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.profiles import Profile
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import NotAllowed, Verdict
from kazimiesh.diagnosis.budget import Budget, BudgetReached
from kazimiesh.diagnosis.code import CodeError, CodeReader, Hiding
from kazimiesh.diagnosis.model import Model, ModelError, Reply, Request
from kazimiesh.growth.draft import Counts, DraftError, choices, draft_idea
from kazimiesh.growth.measure import BEFORE_DAYS, LAST_DAYS, DayValue, days_of, judge_idea, value_of
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaStatus, Judged, Measure, MeasureKind
from kazimiesh.signals.store import SqliteSignals

MOST_TRIES = 3  # at a draft; then the idea waits for the owner
_ASKED_AFTER = 28  # days after the release of an idea that has no measure
_NOW_DAYS = 28  # days with data that a card shows as today
AGAIN_AFTER = timedelta(hours=1)  # a try older than this is over, whatever became of it
# Nothing more can be paid before the month ends, unless the owner raises a limit and asks again.
_SPENT = ("budget_reached", "own_budget_reached", "growth_budget_reached")
# Kinds that are counted under names the application sends and the profile has to know.
_NAMED = (MeasureKind.ACTION_USE, MeasureKind.STEP_SHARE)
# Refusals after which the other counts of a download are still kept.
_KEEPING = frozenset({"unknown_name", "not_kept_yet", "duplicate", "outside_period"})

_log = logging.getLogger(__name__)


class _Paid:
    """The model, writing the try down before its first call.

    The budget looks at the limits before it asks the model, so a draft that cannot be paid for costs no
    try; one that paid for a call does, also when a limit or a killed process stops it."""

    def __init__(self, model: Model, write_down: Callable[[], None]) -> None:
        self.name = model.name
        self.price = getattr(model, "price", None)
        self._model = model
        self._write_down = write_down
        self.tried = False

    def turn(self, request: Request) -> Reply:
        if not self.tried:
            try:
                self._write_down()
            except Exception:
                # Nothing was sent yet, so the budget must not keep the price of the call it reserved.
                raise ModelError("not_started") from None
            self.tried = True
        return self._model.turn(request)


def next_idea(conn: sqlite3.Connection, settings: Settings, now: datetime) -> Idea | None:
    """The oldest idea that is to be drafted now."""
    ideas = SqliteIdeas(conn, settings)
    apps = {app.id for app in settings.apps}
    month = now.astimezone(UTC).strftime("%Y-%m")
    for idea in ideas.list(status=IdeaStatus.WAITING):
        if idea.app_id not in apps or idea.tries >= MOST_TRIES or is_paused(conn, idea.app_id):
            continue
        tried = ideas.tried_at(idea.id)
        if tried is not None:
            if idea.failure in _SPENT and tried.astimezone(UTC).strftime("%Y-%m") == month:
                continue
            if now - tried < AGAIN_AFTER:
                continue
        return idea
    return None


def draft_next(settings: Settings, conn: sqlite3.Connection, model: Model, clock: Callable[[], datetime]) -> int | None:
    """Draft the card of the next idea; give its number, or None when none was due."""
    now = clock()
    idea = next_idea(conn, settings, now)
    if idea is None:
        return None
    ideas = SqliteIdeas(conn, settings)
    paid = _Paid(model, lambda: ideas.start_try(idea.id, clock()))
    try:
        app = next(app for app in settings.apps if app.id == idea.app_id)
        profile = settings.profile_of(app.id)
        reader = None
        if app.has_code:
            try:
                reader = CodeReader(Path(app.code_path), Hiding.of(app))
            except CodeError:
                # A copy that is not downloaded yet is no fault of the idea, and nothing was paid.
                _keep(idea.id, lambda: ideas.failed(idea.id, "code_missing", clock(), counts=False))
                _log.warning("idea not drafted: idea %d, code_missing", idea.id)
                return idea.id
        offered = _offered(conn, app, profile, now.astimezone(UTC).date())
        draft = draft_idea(idea, app, profile, offered, reader, paid, Budget.of(conn, settings, idea=idea), now,
                           language=settings.language)
        # A pause stops the build, so nothing is started that would only lie there.
        builds = app.workshop.enabled and app.release.enabled and not app.own and not is_paused(conn, app.id)
        _keep(idea.id, lambda: ideas.save_draft(idea.id, draft, alone=clock() if builds else None))
        _log.info("idea drafted: idea %d, app %s", idea.id, idea.app_id)
    except BudgetReached as error:
        # A try that paid for a call is already counted: a draft too dear for its limit must not be
        # bought again every month.
        code = str(error)
        _keep(idea.id, lambda: ideas.failed(idea.id, code, clock(), counts=False))
        _log.warning("idea not drafted: idea %d, %s", idea.id, code)
    except Exception as error:
        # Only a code or the type: the message of an unknown error may contain anything.
        code = str(error) if isinstance(error, (ModelError, DraftError)) else "failed"
        if code == "not_started":  # the owner moved the idea on, or the database was busy
            _keep(idea.id, lambda: ideas.failed(idea.id, code, clock(), counts=False))
            _log.warning("idea not drafted: idea %d, %s", idea.id, code)
        else:
            _keep(idea.id, lambda: ideas.failed(idea.id, code, clock(), counts=not paid.tried))
            _log.error("idea not drafted: idea %d, %s", idea.id,
                       code if code != "failed" else type(error).__name__, extra={"error_code": code})
    return idea.id


def _keep(idea_id: int, change: Callable[[], object]) -> None:
    """Make a change of an idea, unless the owner has published or rejected it meanwhile."""
    try:
        change()
    except NotAllowed:
        _log.info("idea left as the owner has it: idea %d", idea_id)


def _offered(conn: sqlite3.Connection, app: AppSettings, profile: Profile | None, today: date):
    """The measures a card may pick, with what each showed on the last days that were heard of."""
    seen: dict[Measure, list[DayValue]] = {}

    def days(app_id: str, measure: Measure) -> list[DayValue]:
        if measure not in seen:
            found = days_of(conn, app_id, measure, today - timedelta(days=MAX_DAYS), today - timedelta(days=1))
            seen[measure] = found[-_NOW_DAYS:]
        return seen[measure]

    def counts(app_id: str, measure: Measure) -> Counts | None:
        if measure.kind != MeasureKind.STEP_SHARE:
            return None
        whole = sum(day.whole or 0 for day in days(app_id, measure))
        return (int(sum(day.part for day in days(app_id, measure))), whole) if whole else None

    return choices(app, profile, lambda app_id, measure: value_of(measure.kind, days(app_id, measure)),
                   counts=counts)


def measure_ideas(
    conn: sqlite3.Connection, settings: Settings, app_id: str, today: date, *, now: datetime | None = None
) -> list[int]:
    """Start measuring the released ideas of one part and close those whose time has come; give the closed."""
    now = now or datetime.combine(today, time(), UTC)
    ideas, signals = SqliteIdeas(conn, settings), SqliteSignals(conn)
    waiting = [idea for idea in ideas.list()
               if idea.app_id == app_id and idea.status in (IdeaStatus.BUILDING, IdeaStatus.MEASURING)]
    closed = []
    for idea in waiting:
        try:
            if _measure(conn, settings, ideas, signals, idea, today, now):
                closed.append(idea.id)
        except Exception as error:
            _log.error("idea not measured: idea %d, %s", idea.id, type(error).__name__)
    return closed


def _measure(
    conn: sqlite3.Connection, settings: Settings, ideas: SqliteIdeas, signals: SqliteSignals, idea: Idea,
    today: date, now: datetime,
) -> bool:
    release = idea.release_day
    if release is None and idea.release_version is not None:
        release = signals.version_first_seen(idea.app_id, idea.release_version)
    if release is None or release > today or idea.draft is None:
        return False
    if idea.status == IdeaStatus.BUILDING:
        try:
            idea = replace(ideas.start_measuring(idea.id, release, read=idea), release_day=release)
        except NotAllowed:
            return False  # the owner corrected the release meanwhile; the next run reads it

    # Full days after the release: neither the release day nor today is one of them.
    elapsed = (today - release).days - 1
    expected = idea.draft.expected
    if elapsed < (expected.days if expected else _ASKED_AFTER):
        return False
    first = release + timedelta(days=1)
    last = release + timedelta(days=min(elapsed, LAST_DAYS))
    if expected is None:
        judged = Judged(Verdict.NOT_ENOUGH_DATA, None, None)
    else:
        measure = expected.measure
        before = days_of(conn, idea.app_id, measure, release - timedelta(days=BEFORE_DAYS),
                         release - timedelta(days=1))
        after = days_of(conn, idea.app_id, measure, first, last)
        judged = judge_idea(expected, _better(settings, idea.app_id, measure), before, after, elapsed=elapsed)
        if judged is None:
            return False
        if measure.kind in _NAMED and _names_in_doubt(conn, idea.app_id, judged.verdict, release, first, last):
            if elapsed < LAST_DAYS:
                return False
            judged = replace(judged, verdict=Verdict.NOT_ENOUGH_DATA)
    ideas.close(idea.id, judged, first, last, now)
    _log.info("idea measured: idea %d, %s", idea.id, judged.verdict)
    return True


def _better(settings: Settings, app_id: str, measure: Measure) -> str:
    profile = settings.profile_of(app_id)
    if measure.kind == MeasureKind.METRIC and profile is not None:
        for metric in profile.metrics:
            if (metric.id, metric.app_id) == (measure.name, app_id):
                return metric.better
    return "higher"


def _names_in_doubt(
    conn: sqlite3.Connection, app_id: str, verdict: Verdict, release: date, first: date, last: date,
) -> bool:
    """Whether counts that were refused for their names may have made the verdict."""
    after = _span(first, last)
    # A renamed button or step is refused under its new name, and so reads as one nobody uses.
    if verdict in (Verdict.NO_CHANGE, Verdict.WORSE):
        return _refused_names(conn, app_id, after)
    # A name added to the profile late leaves zeros before the release, which anything is better than.
    # A first step that is refused afterwards makes a share look larger.
    if verdict == Verdict.HELPED:
        return _refused_names(conn, app_id, after | _span(release - timedelta(days=BEFORE_DAYS),
                                                          release - timedelta(days=1)))
    return False


def _span(first: date, last: date) -> set[date]:
    return {first + timedelta(days=n) for n in range((last - first).days + 1)}


def _refused_names(conn: sqlite3.Connection, app_id: str, days: set[date]) -> bool:
    """Whether the newest download that counted one of these days had names the profile does not know."""
    found = conn.execute(
        "SELECT first_day, last_day, observations_refused FROM fetches WHERE app_id = ? AND error IS NULL"
        " AND first_day <= ? AND last_day >= ? ORDER BY id DESC",
        (app_id, max(days).isoformat(), min(days).isoformat()),
    )
    for row in found:
        refused = json.loads(row["observations_refused"] or "{}")
        # Any other reason means that no counts of that download were kept: those of before stand.
        if refused.keys() - _KEEPING:
            continue
        spoken = {day for day in days if row["first_day"] <= day.isoformat() <= row["last_day"]}
        if spoken and refused.get("unknown_name"):
            return True
        days = days - spoken
    return False
