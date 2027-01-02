"""One pass of the release part: finish what was cut off, take back what has to go, release what may.

It runs in a process of its own, the only one that holds the keys to production. It talks to the
panel and the workshop through the database, and works only for applications where releases are
switched on.
"""

import logging
import sqlite3
from collections.abc import Callable, Collection, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.automation import Automation
from kazimiesh.changes.idea_rules import IdeaAutomatic
from kazimiesh.changes.messages import (
    KEYS_MISSING,
    KEYS_MISSING_ROLLBACK,
    KEYS_MISSING_WORSE,
    READY,
    ROLLBACK_PROPOSED,
    ChangeOwner,
    Messages,
)
from kazimiesh.changes.store import ChangeView, Order, SqliteChanges
from kazimiesh.core.changes import UNFINISHED, ReleaseStep, Subject
from kazimiesh.core.db import transaction
from kazimiesh.core.own import is_own_code
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import Card, CardKind, CardStatus, NotAllowed, ProblemState, Verdict, move
from kazimiesh.growth.store import IdeaUnreadable, SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaStatus, awaits_build
from kazimiesh.release.flow import Connector, Event, Releases, Repository, Result
from kazimiesh.release.gate import Code
from kazimiesh.release.window import Window
from kazimiesh.signals.queue import SqliteQueue

# Something outside the change stands in the way; the owner is told once and it is tried again.
_BLOCKED = (Code.REPOSITORY, Code.PRODUCTION_UNHEALTHY, Code.PRODUCTION_DIFFERS)
_AGAIN = (*_BLOCKED, Code.BUSY, Code.OUTSIDE_WINDOW, Code.PAUSED, Code.UNFINISHED, Code.TRY_LATER)
_PUT_OFF = timedelta(minutes=10)  # then the server is asked again
_log = logging.getLogger(__name__)


class ReleasePart:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        repository_of: Callable[[AppSettings, Path], Repository],
        connector_of: Callable[[AppSettings], Connector],
        locks: Path,
        clock: Callable[[], datetime],
        *,
        without_keys: Collection[str] = (),
    ) -> None:
        """`repository_of` gets the application and the workshop's clone that holds the change.
        For an application in `without_keys` neither of the two is ever asked."""
        self._without_keys = frozenset(without_keys)
        self._reported: set[str] = set()
        self._settings = settings
        self._conn = conn
        self._repository_of = repository_of
        self._connector_of = connector_of
        self._locks = locks
        self._clock = clock
        self._store = SqliteChanges(conn)
        self._queue = SqliteQueue(conn, settings)
        self._cards = SqliteCards(conn, self._queue, settings)
        self._ideas = SqliteIdeas(conn, settings)
        self._messages = Messages(conn, clock)

    def run(self, stopping: Callable[[], bool] = lambda: False) -> None:
        for app in self._settings.apps:
            try:
                self._automation(app).follow_settings()
            except Exception as error:  # then it is as it was, and off when it never was on
                _log.error("automation not updated: app %s, %s", app.id, type(error).__name__)
            if not app.release.remote or app.own:
                continue
            # Switched off, nothing is deployed: what is on its way is stopped or taken back.
            new = (self._release_new,) if app.release.enabled else ()
            steps = (self._finish, self._take_back, self._judge, *new, self._ask, self._tell_cards, self._tell_ideas,
                     self._automate)
            if app.id in self._without_keys:  # only what needs neither the server nor the repository
                steps = (self._report_held_up, self._judge_without_keys, self._tell_waiting, self._ask,
                         self._tell_cards, self._tell_ideas)
            for step in steps:
                if stopping():
                    return
                try:
                    step(app, stopping)
                except Exception as error:
                    # Only the type: the message of an unknown error may contain anything.
                    _log.error("releases failed: app %s, %s", app.id, type(error).__name__)
                    if not isinstance(error, NotAllowed):  # the owner said no; the next pass acts on it
                        self._tell_stuck(app)

    def _report_held_up(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """What was begun or ordered waits for the keys; whoever runs this must not miss that."""
        unfinished = self._store.unfinished(app.id)
        ordered = [view for view in self._changes(app) if view.rollback_asked]
        if not unfinished and not ordered:
            self._reported.discard(app.id)
            return
        if app.id not in self._reported:  # once, not with every pass
            self._reported.add(app.id)
            _log.error("releases held up: app %s has unfinished work and no usable keys", app.id)
        if unfinished:
            self._tell_stuck(app)
        for view in ordered:
            self._messages.write(f"change {view.id}", view.change.subject, KEYS_MISSING_ROLLBACK)

    def _tell_waiting(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Tell once of each finished change that `_release_new` would take up if there were keys."""
        if not app.release.enabled:
            return
        cards = [view for view in self._store.newest_of_cards(app.id)
                 if self._card_open(view, self._cards.get(view.change.card_id))
                 and (view.answer == Order.APPROVE or (view.answer is None and app.autonomy == 3))]
        ideas = [view for view in self._store.newest_of_ideas(app.id)
                 if view.decidable and not view.steps and view.answer != Order.REJECT
                 and self._to_release(self._idea_of(view))]
        for view in (*cards, *ideas):
            if not is_own_code(view.material.path):
                self._messages.write(f"change {view.id}", view.change.subject, KEYS_MISSING)

    def _tell_stuck(self, app: AppSettings) -> None:
        """An unfinished release holds up all others and may be a sick version, so it is not silent."""
        try:
            for commit in self._store.unfinished(app.id):
                view = self._store.view(app.id, commit)
                self._messages.write(f"change {view.id}", view.change.subject, str(Event.WAITING))
        except Exception as error:
            _log.error("owner not told: app %s, %s", app.id, type(error).__name__)

    def _finish(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        for commit in self._store.unfinished(app.id):
            view = self._store.view(app.id, commit)
            if is_own_code(view.material.path):  # merged by a version that did not look: it goes back
                app = replace(app, release=replace(app.release, enabled=False))
            # What stops it does not wait.
            if (view.put_off_at and self._clock() - view.put_off_at < _PUT_OFF and app.release.enabled
                    and view.answer != Order.REJECT):
                continue
            result = self._try(app, view, lambda releases: releases.release(commit))
            if result.code == Code.NOT_APPROVED:
                self._messages.write(f"change {view.id}", view.change.subject, READY)

    def _automate(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Say yes to a small new card, and tell the owner when that was switched off."""
        automation = self._automation(app)
        automation.tell_when_off(self._messages)
        automation.pass_cards(self._cards, self._messages)

    def _automation(self, app: AppSettings) -> Automation:
        return Automation(self._conn, app, self._clock)

    def _take_back(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        for view in self._changes(app):
            if view.rollback_asked and view.last_step not in UNFINISHED:
                self._try(app, view, lambda releases: releases.roll_back(view.change.commit), ordered=True)

    def _judge(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Act once on the verdict "worse" of a released change."""
        for view, card in self._made_worse(app):
            result = self._try(app, view, lambda releases: releases.judged(view.change.commit, Verdict.WORSE))
            if result.code == Code.ROLLBACK_PROPOSED:
                self._messages.write(f"change {view.id}", card.id, ROLLBACK_PROPOSED)
        self._propose_taking_back(app)

    def _judge_without_keys(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Only the part of `_judge` that informs the owner."""
        for view, card in self._made_worse(app):
            if app.autonomy == 3 and app.release.enabled:
                # Nothing is recorded, so that `_judge` takes it back once the keys are there.
                self._messages.write(f"change {view.id}", card.id, KEYS_MISSING_WORSE)
            else:  # the same as `_judge` leaves behind, so that it does not propose it again
                self._messages.write(f"change {view.id}", card.id, ROLLBACK_PROPOSED)
                self._store.record_try(view, Code.ROLLBACK_PROPOSED, self._clock())
        self._propose_taking_back(app)

    def _made_worse(self, app: AppSettings) -> Iterator[tuple[ChangeView, Card]]:
        """The released changes of cards that were measured as worse and not acted on yet."""
        for view in self._store.newest_of_cards(app.id):
            if view.last_step != ReleaseStep.HEALTHY or view.rollback_asked or (
                    view.code is not None and view.code not in _AGAIN):
                continue
            card = self._cards.get(view.change.card_id)
            result = self._cards.record(card.id).result
            if (card.status != CardStatus.CLOSED or result is None or result.verdict != Verdict.WORSE
                    or card.release_day != _released_on(view)):
                continue
            yield view, card

    def _propose_taking_back(self, app: AppSettings) -> None:
        """Of an idea that made things worse. It is never taken back without the owner's word."""
        for view in self._store.newest_of_ideas(app.id):
            released = _released_on(view)
            if view.last_step != ReleaseStep.HEALTHY or view.rollback_asked:
                continue
            idea = self._idea_of(view)
            if (idea is not None and idea.status == IdeaStatus.CLOSED and idea.release_day == released
                    and self._ideas.record(idea.id).verdict == Verdict.WORSE):
                self._messages.write(f"change {view.id}", view.change.subject, ROLLBACK_PROPOSED)

    def _release_new(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        for view in self._store.newest_of_cards(app.id):
            if stopping():
                return
            view = self._store.view(app.id, view.change.commit)  # an earlier release took its time
            card = self._cards.get(view.change.card_id)
            if is_own_code(view.material.path):  # whatever the settings call it
                self._store.record_try(view, Code.OWN_CODE, self._clock())
                continue
            if not self._card_open(view, card):
                continue
            if view.answer is None and view.code == Code.NOT_APPROVED:
                # Again, for the process may have died before it was written. It is sent once.
                self._messages.write(f"change {view.id}", card.id, READY)
                continue
            unasked = app.autonomy == 3 and view.answer is None
            if view.answer != Order.APPROVE and not unasked:
                continue
            if unasked and not self._automation(app).configured:  # the gate says the same; this saves the way there
                self._store.record_try(view, Code.NOT_APPROVED, self._clock())
                self._messages.write(f"change {view.id}", card.id, READY)
                continue
            self._send_out(app, view)
        self._release_ideas(app, stopping)

    def _release_ideas(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        for view in self._store.newest_of_ideas(app.id):
            if stopping():
                return
            view = self._store.view(app.id, view.change.commit)  # an earlier release took its time
            if is_own_code(view.material.path):
                self._store.record_try(view, Code.OWN_CODE, self._clock())
                continue
            if not view.decidable or view.steps or not self._to_release(self._idea_of(view)):
                continue
            if view.answer is None and view.code == Code.NOT_APPROVED:
                self._messages.write(f"change {view.id}", view.change.subject, READY)
                continue
            if view.answer != Order.REJECT:  # no level of autonomy is asked for: the owner said to build it
                self._send_out(app, view)

    def _send_out(self, app: AppSettings, view: ChangeView) -> None:
        """Try to release a change that nothing was done with yet, and say what stands in the way."""
        subject = view.change.subject
        try:
            result = self._try(app, view, lambda releases: releases.release(view.change.commit))
        except NotAllowed:
            raise
        except Exception as error:  # the other changes do not wait for this one
            _log.error("releases failed: app %s, %s", app.id, type(error).__name__)
            self._messages.write(f"change {view.id}", subject, str(Event.WAITING))
            return
        if result.code == Code.NOT_APPROVED:
            self._messages.write(f"change {view.id}", subject, READY)
        elif result.step is None and result.code in (*_BLOCKED, Code.STALE, Code.FILES_DIFFER, Code.CLOSED_PATH):
            self._messages.write(f"change {view.id}", subject, str(Event.WAITING), str(result.code))

    def _ask(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Where every change needs the owner, tell of each that waits. The workshop did so already, unless
        the settings said then that the rules may decide. The message comes only once."""
        if not app.release.enabled:  # otherwise `_release_ideas` finds out whether the owner is needed
            self._ask_about_ideas(app)
        if app.autonomy == 3 and app.release.enabled:
            return  # `_release_new` finds out whether the owner is needed
        for view in self._store.newest_of_cards(app.id):
            card = self._cards.get(view.change.card_id)
            if view.answer is None and self._card_open(view, card):
                self._messages.write(f"change {view.id}", card.id, READY)

    def _card_open(self, view: ChangeView, card: Card) -> bool:
        """Whether the change of a card can still go out, and nothing was done with it yet."""
        return (view.decidable and not view.steps and card.status == CardStatus.IN_REPAIR
                and not card.release_day and not card.release_version)

    def _ask_about_ideas(self, app: AppSettings) -> None:
        for view in self._store.newest_of_ideas(app.id):
            if view.decidable and not view.steps and view.answer is None and self._to_release(self._idea_of(view)):
                self._messages.write(f"change {view.id}", view.change.subject, READY)

    def _try(self, app: AppSettings, view: ChangeView, act: Callable[[Releases], Result], *,
             ordered: bool = False) -> Result:
        """`ordered`: the owner asked for it, and the order stays open while something outside is in the way."""
        known = self._store.newest_order()
        hours = app.release.window
        releases = Releases(
            app, store=self._store, repository=self._repository_of(app, view.material.path),
            connector=self._connector_of(app), owner=ChangeOwner(self._messages, view.id), locks=self._locks,
            clock=self._clock, window=Window(*hours, app.release.zone) if hours else None,
            automatic=self._automatic(app, view.change.subject), paused=lambda: is_paused(self._conn, app.id))
        result = act(releases)
        code = None if result.code is None else str(result.code)
        answered = ordered and not (result.step is None and result.code in _AGAIN)
        self._store.record_try(view, code, self._clock(), known if answered else None)
        _log.info("release: app %s, change %d, step %s, code %s", app.id, view.id, result.step, code)
        return result

    def _automatic(self, app: AppSettings, subject: Subject) -> Automation | IdeaAutomatic:
        if subject.kind == "card":
            return self._automation(app)
        return IdeaAutomatic(self._conn, app, self._clock, subject.id)

    def _changes(self, app: AppSettings) -> list[ChangeView]:
        """Every change of the application, for an older one may have to go as well."""
        return [view for newest in (*self._store.newest_of_cards(app.id), *self._store.newest_of_ideas(app.id))
                for view in self._store.of_subject(newest.change.subject)]

    def _tell_cards(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """Bring the cards in line with the steps. Done from the history, so nothing is lost when a
        process dies between a step and the card."""
        for view in self._store.newest_of_cards(app.id):
            card = self._cards.get(view.change.card_id)
            released = _released_on(view)
            if released is None:
                continue
            if view.last_step == ReleaseStep.HEALTHY:
                if card.status == CardStatus.IN_REPAIR and not card.release_day and not card.release_version:
                    self._cards.set_release(card.id, day=released)
            elif view.last_step == ReleaseStep.ROLLED_BACK and card.release_day == released:
                self._undo_release(card)

    def _tell_ideas(self, app: AppSettings, stopping: Callable[[], bool]) -> None:
        """The same for ideas."""
        for view in self._store.newest_of_ideas(app.id):
            released = _released_on(view)
            if released is None:
                continue
            idea = self._idea_of(view)
            if view.last_step == ReleaseStep.HEALTHY and _awaits(idea):
                self._ideas.set_release(idea.id, day=released)
            elif view.last_step == ReleaseStep.ROLLED_BACK and idea is not None:
                self._ideas.take_back_release(idea.id, view.id, self._clock())

    def _idea_of(self, view: ChangeView) -> Idea | None:
        """One damaged idea must not hold up the others."""
        try:
            return self._ideas.get(view.change.idea_id)
        except IdeaUnreadable:
            return None

    def _to_release(self, idea: Idea | None) -> bool:
        """One given to the owner as a file is not released beside what they build from it."""
        return _awaits(idea) and not self._ideas.held(idea.id)

    def _undo_release(self, card: Card) -> None:
        """There is nothing to measure any more: the numbers are again those of the old version."""
        with transaction(self._conn):
            if card.status == CardStatus.IN_REPAIR:
                self._conn.execute("UPDATE cards SET release_day = NULL WHERE id = ? AND status = 'in_repair'", (card.id,))
            elif card.status == CardStatus.CLOSED and card.draft.kind == CardKind.NEEDS_DATA:
                # Closed on the day after its release without a measurement; its problem waits already.
                self._conn.execute("UPDATE cards SET release_day = NULL WHERE id = ? AND status = 'closed'", (card.id,))
            elif card.status == CardStatus.MEASURING:
                changed = self._conn.execute(
                    "UPDATE cards SET status = ? WHERE id = ? AND status = 'measuring'",
                    (move(card.status, CardStatus.CLOSED), card.id))
                if changed.rowcount == 1:
                    self._queue.set_state(card.draft.problem_id, ProblemState.QUEUED, failed_fix=True)


def _released_on(view: ChangeView) -> date | None:
    """The day of the first healthy check, in UTC like the days of the export."""
    return next((moment.astimezone(UTC).date() for step, moment in view.steps if step == ReleaseStep.HEALTHY), None)


def _awaits(idea: Idea | None) -> bool:
    return idea is not None and awaits_build(idea)
