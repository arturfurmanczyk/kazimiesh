"""What the panel shows of a change and what the owner may do with it."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from kazimiesh.changes.messages import READY
from kazimiesh.changes.store import ChangeView, SqliteChanges
from kazimiesh.core.db import read_utc
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings, is_sensitive
from kazimiesh.core.types import Card, CardStatus, NotAllowed
from kazimiesh.repairs import given_up, passes, runs_since_order

# Reasons with a text of their own; all others are proposals that broke a rule for files.
REASONS = (
    "base_tests_fail", "base_checks_fail", "base_slow_tests_fail", "secret_files_left_out", "tests_fail", "checks_fail",
    "slow_tests_fail",
    "review_rejected", "new_test_passes_on_old_code", "new_test_does_not_run",
    "budget_reached", "no_submission", "refusal", "model_context_window_exceeded", "diff_too_large",
    "tester_unavailable", "tester_failed", "app_unknown", "command_differs", "code_too_large", "copy_unreadable",
    "own_code",
)
_OWN_FAULT = ("workshop_failed", "git_failed", "cost_not_written", "interrupted", "copy_exists", "commit_changed",
              "not_a_full_commit", "link_in_path", "bad_request")


@dataclass(frozen=True)
class Work:
    """Where the workshop is with a card."""

    state: str  # off, waiting, working, later (tried again by itself), stopped, ready
    reason: str | None  # of the last run, as the name of a text
    code: str | None  # the same as the workshop said it
    attempts: int
    changes: tuple[ChangeView, ...]  # the newest first
    can_ask_again: bool


class ChangeDesk:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._store = SqliteChanges(conn)
        self._apps = {app.id: app for app in settings.apps}

    def workshop_takes(self, card: Card) -> bool:
        app = self._app(card.app_id)
        return bool(app and app.workshop.enabled and not app.own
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

    def change(self, card: Card, commit: str) -> ChangeView | None:
        view = self._store.view(card.app_id, commit)
        return view if view is not None and view.change.card_id == card.id else None

    def sensitive_files(self, view: ChangeView) -> tuple[str, ...]:
        app = self._app(view.change.app_id)
        return tuple(path for path in view.change.files if app is not None and is_sensitive(path, app))

    def can_decide(self, card: Card, view: ChangeView) -> bool:
        return (view.decidable and card.status == CardStatus.IN_REPAIR
                and not card.release_day and not card.release_version)

    def waiting(self, card: Card) -> ChangeView | None:
        """Give the finished change that the owner has not answered yet."""
        newest = next(iter(self._store.of_card(card.id)), None) if card.status == CardStatus.IN_REPAIR else None
        if newest is None or newest.answer is not None or (newest.steps and not self._asked(newest)) or not self.can_decide(card, newest):
            return None
        return newest

    def _asked(self, view: ChangeView) -> bool:
        """Whether a change that is already on its way was put to the owner. A pause hides the code."""
        return view.code == "not_approved" or (view.code == "paused" and self._conn.execute(
            "SELECT 1 FROM messages WHERE event = ? AND topic LIKE ?", (READY, f"change {view.id} %")).fetchone() is not None)

    def approve(self, card: Card, view: ChangeView, now: datetime) -> None:
        if not self.releases_on(card.app_id):
            raise NotAllowed("releases are switched off")
        self._store.approve(card.app_id, view.change.commit, now)

    def reject(self, card: Card, view: ChangeView, now: datetime) -> None:
        self._store.reject(card.app_id, view.change.commit, now)

    def can_take_back(self, app_id: str) -> bool:
        """Also when releases are switched off: that stops only new ones."""
        app = self._app(app_id)
        return bool(app and app.release.remote)

    def roll_back(self, card: Card, view: ChangeView, now: datetime) -> None:
        if not self.can_take_back(card.app_id):
            raise NotAllowed("releases are switched off")
        self._store.ask_rollback(card.app_id, view.change.commit, now)

    def again(self, card: Card, now: datetime) -> None:
        if not self.workshop_takes(card):
            raise NotAllowed("the workshop is switched off")
        self._store.ask_again(card.id, now)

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
