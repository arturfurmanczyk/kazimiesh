"""What the panel shows of a change and what the owner may do with it."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from kazimiesh.changes.messages import READY
from kazimiesh.changes.store import ChangeView, Order, SqliteChanges
from kazimiesh.core.changes import ReleaseStep, Subject
from kazimiesh.core.db import read_utc, transaction
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings, is_sensitive
from kazimiesh.core.types import Card, CardStatus, NotAllowed
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaStatus, awaits_build
from kazimiesh.repairs import SPENT, given_up, passes, runs_since_order, too_dear

# Reasons with a text of their own; all others are proposals that broke a rule for files.
REASONS = (
    "base_tests_fail", "base_checks_fail", "base_slow_tests_fail", "secret_files_left_out", "tests_fail", "checks_fail",
    "slow_tests_fail",
    "review_rejected", "new_test_passes_on_old_code", "new_test_does_not_run",
    "budget_reached", "no_submission", "refusal", "model_context_window_exceeded", "diff_too_large",
    "tester_unavailable", "tester_failed", "app_unknown", "command_differs", "code_too_large", "copy_unreadable",
    "own_code", "not_wanted",
)
_OWN_FAULT = ("workshop_failed", "git_failed", "cost_not_written", "interrupted", "copy_exists", "commit_changed",
              "not_a_full_commit", "link_in_path", "bad_request")
# What the owner of an idea is told why it was not built, by the reason of the run.
_WHY = {
    **dict.fromkeys(("base_tests_fail", "base_checks_fail", "base_slow_tests_fail"), "base"),
    **dict.fromkeys(("tests_fail", "checks_fail", "slow_tests_fail", "new_test_passes_on_old_code",
                     "new_test_does_not_run"), "tests"),
    **dict.fromkeys(("no_submission", "refusal", "model"), "model"),
    **dict.fromkeys(("diff_too_large", "code_too_large", "model_context_window_exceeded"), "too_large"),
    **dict.fromkeys(("tester_unavailable", "tester_failed", "app_unknown", "command_differs", "copy_unreadable",
                     "own_fault", "secret_files_left_out"), "kazimiesh"),
    **dict.fromkeys(("review_rejected", "rules", "own_code", "closed_path", "not_wanted", "too_dear"), None),
}
# From the deploy on a no is too late.
_DEPLOYED = (ReleaseStep.DEPLOYED, ReleaseStep.HEALTHY, ReleaseStep.ROLLING_BACK)


@dataclass(frozen=True)
class Work:
    """Where the workshop is with a card."""

    state: str  # off, waiting, working, later (tried again by itself), stopped, ready
    reason: str | None  # of the last run, as the name of a text
    code: str | None  # the same as the workshop said it
    attempts: int
    changes: tuple[ChangeView, ...]  # the newest first
    can_ask_again: bool


@dataclass(frozen=True)
class Build:
    """Where the service is with building an idea."""

    # by_hand, waiting, working, later, next_month, stopped, rejected, asks, ready, going_out, released,
    # taken_back, failed
    state: str
    why: str | None  # of `stopped`, as the name of a text
    change: ChangeView | None
    can_ask_again: bool
    can_talk: bool
    can_drop: bool
    can_take_back: bool
    deployed: bool  # only taking it back helps now


Subjected = Card | Idea


def _subject(found: Subjected) -> Subject:
    return Subject("idea" if isinstance(found, Idea) else "card", found.id)


class ChangeDesk:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._store = SqliteChanges(conn)
        self._ideas = SqliteIdeas(conn, settings)
        self._apps = {app.id: app for app in settings.apps}

    def builds(self, app_id: str) -> bool:
        return self._ideas.builds(app_id)

    def workshop_takes(self, card: Subjected) -> bool:
        app = self._app(card.app_id)
        return bool(app and app.workshop.enabled and not app.own
                    and (app.release.enabled or not isinstance(card, Idea))
                    and not card.release_version and not card.release_day)

    def has_changes(self, card: Card) -> bool:
        return bool(self._store.of_card(card.id))

    def releases_on(self, app_id: str) -> bool:
        app = self._app(app_id)
        return bool(app and app.release.enabled and not app.own)

    def work(self, card: Card) -> Work | None:
        """Give None when there is nothing to show."""
        changes = tuple(self._store.of_card(card.id))
        repairing = card.status == CardStatus.IN_REPAIR and self.workshop_takes(card)
        last = self._store.last_repair(card.id)
        if not repairing and not changes and last is None:
            return None
        runs = runs_since_order(self._conn, card.id)
        code = last["reason"] if last else None
        if not repairing:
            state = "off"
        elif not runs:
            state = "waiting"
        elif runs[-1]["finished_at"] is None:
            state = "working"
        elif code == "ready":
            state = "ready"
        elif passes(code) and not given_up(runs):
            state = "later"
        else:
            state = "stopped"
        reason = None if code in (None, "ready") else reason_text(code)
        return Work(state, reason, code, last["attempts"] if last else 0, changes,
                    repairing and state in ("ready", "stopped", "later") and self._may_ask_again(changes, code))

    def build(self, idea: Idea) -> Build | None:
        """Give None when there is nothing to show: nothing was written and nothing will be."""
        subject = _subject(idea)
        newest = next(iter(self._store.of_subject(subject)), None)
        building = idea.status == IdeaStatus.BUILDING and awaits_build(idea)
        if building and self._ideas.held(idea.id):
            return Build("by_hand", None, None, False, False, True, False, False)
        if not building and (newest is None or not newest.steps):
            return None
        if building and newest is None and not self.builds(idea.app_id):
            return None
        state, why = self._state(idea, subject, newest)
        deployed = newest is not None and newest.last_step in _DEPLOYED
        stuck = idea.status == IdeaStatus.BUILDING and state in ("stopped", "rejected", "taken_back")
        return Build(
            state, why, newest,
            can_ask_again=stuck and building and self.builds(idea.app_id) and self._run_over(subject),
            can_talk=stuck or (building and state == "next_month"),
            can_drop=idea.status == IdeaStatus.BUILDING and not deployed,
            can_take_back=bool(newest and newest.can_roll_back and self.can_take_back(idea.app_id)),
            deployed=deployed)

    def _state(self, idea: Idea, subject: Subject, newest: ChangeView | None) -> tuple[str, str | None]:
        runs = runs_since_order(self._conn, subject)
        last = self._store.last_repair(subject)
        # After "try again" the old change says nothing of where the idea stands.
        passed_by = newest is not None and newest.over and (
            not runs and self._store.last_again(subject) > 0 or bool(runs) and runs[-1]["reason"] != "ready")
        if newest is not None and not passed_by:
            if newest.steps:
                if self.waiting(idea) is not None:
                    return "asks", None
                return {ReleaseStep.HEALTHY: "released", ReleaseStep.ROLLED_BACK: "taken_back",
                        ReleaseStep.FAILED: "failed"}.get(newest.last_step, "going_out"), None
            if newest.change.releasable and not newest.outdated:
                if newest.answer == Order.REJECT:
                    return "rejected", None
                if self.waiting(idea) is not None:
                    return "asks", None
                return "going_out" if newest.answer == Order.APPROVE else "ready", None
            if newest.outdated and newest.code == "closed_path":
                return "stopped", "closed_path"
        if not runs:
            return "waiting", None
        if runs[-1]["finished_at"] is None:
            return "working", None
        code = last["reason"]
        if code == "ready":
            if given_up(runs) and newest is not None and newest.outdated:
                return "stopped", "outdated"
            return "waiting", None
        if too_dear(self._conn, runs):
            return "stopped", "too_dear"
        if code in SPENT:
            return "next_month", None
        if passes(code) and not given_up(runs):
            return "later", None
        return "stopped", _WHY.get(reason_text(code), None) or reason_text(code)

    def _run_over(self, subject: Subject) -> bool:
        last = self._store.last_repair(subject)
        return (last is not None and last["finished_at"] is not None
                and last["order_id"] == self._store.last_again(subject))

    def start(self, idea: Idea, now: datetime) -> None:
        """Build automatically what was given to the owner as a file."""
        if not self.workshop_takes(idea):
            raise NotAllowed("the workshop is switched off")
        with transaction(self._conn):
            if self._ideas.get(idea.id).status != IdeaStatus.BUILDING or not self._ideas.held(idea.id):
                raise NotAllowed("this idea is not waiting to be started")
            self._ideas.unhold(idea.id, now)
            self._store.start_over(_subject(idea), now)

    def change(self, card: Subjected, commit: str) -> ChangeView | None:
        view = self._store.view(card.app_id, commit)
        return view if view is not None and view.change.subject == _subject(card) else None

    def sensitive_files(self, view: ChangeView) -> tuple[str, ...]:
        app = self._app(view.change.app_id)
        return tuple(path for path in view.change.files if app is not None and is_sensitive(path, app))

    def can_decide(self, card: Subjected, view: ChangeView) -> bool:
        wanted = IdeaStatus.BUILDING if isinstance(card, Idea) else CardStatus.IN_REPAIR
        return view.decidable and card.status == wanted and not card.release_day and not card.release_version

    def waiting(self, card: Subjected) -> ChangeView | None:
        """Give the finished change that the owner has not answered yet."""
        idea = isinstance(card, Idea)
        wanted = IdeaStatus.BUILDING if idea else CardStatus.IN_REPAIR
        newest = next(iter(self._store.of_subject(_subject(card))), None) if card.status == wanted else None
        if newest is None or newest.answer is not None or not self.can_decide(card, newest):
            return None
        # A change of an idea goes out by itself unless the release part found a reason to ask.
        if idea:
            return newest if self._told(newest) and (not newest.steps or self._asked(newest)) else None
        return None if newest.steps and not self._asked(newest) else newest

    def _asked(self, view: ChangeView) -> bool:
        """Whether a change that is already on its way was put to the owner. A pause hides the code."""
        return view.code == "not_approved" or (view.code == "paused" and self._told(view))

    def _told(self, view: ChangeView) -> bool:
        return self._conn.execute("SELECT 1 FROM messages WHERE event = ? AND topic LIKE ?",
                                  (READY, f"change {view.id} %")).fetchone() is not None

    def approve(self, card: Subjected, view: ChangeView, now: datetime) -> None:
        if not self.releases_on(card.app_id):
            raise NotAllowed("releases are switched off")
        self._store.approve(card.app_id, view.change.commit, now)

    def reject(self, card: Subjected, view: ChangeView, now: datetime) -> None:
        self._store.reject(card.app_id, view.change.commit, now)

    def can_take_back(self, app_id: str) -> bool:
        """Also when releases are switched off: that stops only new ones."""
        app = self._app(app_id)
        return bool(app and app.release.remote)

    def roll_back(self, card: Subjected, view: ChangeView, now: datetime) -> None:
        if not self.can_take_back(card.app_id):
            raise NotAllowed("releases are switched off")
        self._store.ask_rollback(card.app_id, view.change.commit, now)

    def again(self, card: Subjected, now: datetime) -> None:
        if not self.workshop_takes(card):
            raise NotAllowed("the workshop is switched off")
        self._store.ask_again(_subject(card), now)

    def passed_by_rules(self, card: Card) -> datetime | None:
        """When the rules approved this card, without the owner's word."""
        row = self._conn.execute(
            "SELECT decided_at FROM automatic_decisions WHERE card_id = ? AND change_id IS NULL AND result = 'passed'"
            " ORDER BY id DESC LIMIT 1", (card.id,)).fetchone()
        return None if row is None else read_utc(row[0])

    def paused(self, app_id: str) -> bool:
        return is_paused(self._conn, app_id)

    def _app(self, app_id: str) -> AppSettings | None:
        return self._apps.get(app_id)

    @staticmethod
    def _may_ask_again(changes: tuple[ChangeView, ...], code: str | None) -> bool:
        return code != "ready" or not changes or changes[0].over


def reason_text(code: str) -> str:
    if code in REASONS:
        return code
    if code.startswith("model_"):
        return "model"
    return "own_fault" if code in _OWN_FAULT else "rules"
