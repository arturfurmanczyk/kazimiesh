"""The changes in SQLite: what was made, what the owner said, and every step of the release.

All of it is only ever added to. What a change may do next is read from that history, so a process
that dies leaves nothing half said.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from kazimiesh.core.changes import UNFINISHED, Material, ReadyChange, ReleaseStep
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.types import NotAllowed, Risk


class Order(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"
    ROLL_BACK = "roll_back"
    AGAIN = "again"


# Results of a try after which only a new fix helps: the old one can never go out.
BACK_TO_WORKSHOP = ("stale", "files_differ", "closed_path")


@dataclass(frozen=True)
class ChangeView:
    """A change with everything that happened to it."""

    id: int
    change: ReadyChange
    material: Material
    saved_at: datetime
    newest: bool  # of its card; a yes to an older one does not hold
    answer: Order | None  # the newest of approve and reject
    steps: tuple[tuple[ReleaseStep, datetime], ...]
    code: str | None  # why the last try of the release part changed nothing, or how it ended
    rollback_asked: bool  # and not tried since

    @property
    def last_step(self) -> ReleaseStep | None:
        return self.steps[-1][0] if self.steps else None

    @property
    def progress(self) -> tuple[tuple[ReleaseStep, datetime], ...]:
        """The steps without the deploys that the server put off: there may be hundreds."""
        shown: list[tuple[ReleaseStep, datetime]] = []
        for step in self.steps:
            if step[0] == ReleaseStep.MERGED and shown and shown[-1][0] == ReleaseStep.DEPLOYED:
                shown.pop()
            else:
                shown.append(step)
        return tuple(shown)

    @property
    def put_off_at(self) -> datetime | None:
        """When the server put the deploy off, if that is where it stands."""
        steps = [step for step, _ in self.steps[-2:]]
        return self.steps[-1][1] if steps == [ReleaseStep.DEPLOYED, ReleaseStep.MERGED] else None

    @property
    def outdated(self) -> bool:
        return not self.steps and self.code in BACK_TO_WORKSHOP

    @property
    def under_way(self) -> bool:
        """Whether it may have reached main, but nothing was deployed: it can still be stopped."""
        return self.last_step in (ReleaseStep.MERGING, ReleaseStep.MERGED)

    @property
    def decidable(self) -> bool:
        """Whether the owner may still say yes or no."""
        return self.newest and self.change.releasable and not self.outdated and (not self.steps or self.under_way)

    @property
    def can_roll_back(self) -> bool:
        return self.last_step in (ReleaseStep.HEALTHY, ReleaseStep.FAILED) and not self.rollback_asked

    @property
    def over(self) -> bool:
        """Whether this change can no longer solve its card, so that another may be written."""
        return (not self.change.releasable or self.outdated or self.last_step == ReleaseStep.ROLLED_BACK
                or (not self.steps and self.answer == Order.REJECT))


class SqliteChanges:
    """Implements `ChangeStore`."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, change: ReadyChange, now: datetime, material: Material) -> None:
        values = (
            change.app_id, change.commit, change.base_commit, change.card_id, json.dumps(change.files),
            change.tests_passed, change.review_passed, change.author_model, change.reviewer_model,
            change.has_migration, change.risk, str(material.path), material.diff, material.review,
        )
        with transaction(self._conn):
            card = self._conn.execute("SELECT app_id FROM cards WHERE id = ?", (change.card_id,)).fetchone()
            if card is None or card["app_id"] != change.app_id:
                raise ValueError("the card is of another application")
            # Two changes of one card under way would each undo the other.
            if any(view.last_step in UNFINISHED for view in self.of_card(change.card_id)):
                raise NotAllowed("a change of this card is going out")
            self._conn.execute(
                "INSERT INTO changes (app_id, commit_id, base_commit, card_id, files, tests_passed,"
                " review_passed, author_model, reviewer_model, has_migration, risk, path, diff, review,"
                " saved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, utc_text(now)),
            )

    def get(self, app_id: str, commit: str) -> ReadyChange | None:
        row = self._row(app_id, commit)
        return None if row is None else _change(row)

    def view(self, app_id: str, commit: str) -> ChangeView | None:
        row = self._row(app_id, commit)
        return None if row is None else self._view(row)

    def of_card(self, card_id: int) -> list[ChangeView]:
        """Give the changes of a card, the newest first."""
        rows = self._conn.execute("SELECT * FROM changes WHERE card_id = ? ORDER BY id DESC", (card_id,))
        return [self._view(row) for row in rows.fetchall()]

    def newest_of_cards(self, app_id: str) -> list[ChangeView]:
        """Give the newest change of every card of an application, the oldest card first."""
        rows = self._conn.execute(
            "SELECT * FROM changes WHERE id IN (SELECT max(id) FROM changes WHERE app_id = ? GROUP BY card_id)"
            " ORDER BY card_id", (app_id,))
        return [self._view(row) for row in rows.fetchall()]

    def approve(self, app_id: str, commit: str, now: datetime) -> None:
        self._decide(app_id, commit, Order.APPROVE, now)

    def reject(self, app_id: str, commit: str, now: datetime) -> None:
        self._decide(app_id, commit, Order.REJECT, now)

    def approved(self, app_id: str, commit: str) -> bool:
        view = self.view(app_id, commit)
        # Once it is on its way, a newer change no longer takes the yes away.
        return view is not None and view.answer == Order.APPROVE and (view.newest or bool(view.steps))

    def rejected(self, app_id: str, commit: str) -> bool:
        view = self.view(app_id, commit)
        return view is not None and view.answer == Order.REJECT

    def ask_rollback(self, app_id: str, commit: str, now: datetime) -> None:
        with transaction(self._conn):
            view = self.view(app_id, commit)
            if view is None or not view.can_roll_back:
                raise NotAllowed("this change is not released")
            self._order(view.change.card_id, view.id, Order.ROLL_BACK, now)

    def ask_again(self, card_id: int, now: datetime) -> None:
        """Let the workshop write another fix for a card."""
        with transaction(self._conn):
            card = self._conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            if card is None or not _open_for_repair(card):
                raise NotAllowed("this card is not in repair")
            newest = next(iter(self.of_card(card_id)), None)
            last = self.last_repair(card_id)
            if last is None or last["finished_at"] is None or last["order_id"] != self.last_again(card_id):
                raise NotAllowed("the workshop has not finished")
            if newest is not None and not newest.over and last["reason"] == "ready":
                raise NotAllowed("the last change is still open")
            self._order(card_id, None, Order.AGAIN, now)

    def last_again(self, card_id: int) -> int:
        """The number of the newest order for another fix, or 0."""
        return self._conn.execute(
            "SELECT coalesce(max(id), 0) FROM orders WHERE card_id = ? AND kind = 'again'", (card_id,)
        ).fetchone()[0]

    def last_repair(self, card_id: int) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM repairs WHERE card_id = ? ORDER BY id DESC LIMIT 1", (card_id,)).fetchone()

    def record_step(self, app_id: str, commit: str, step: ReleaseStep, now: datetime) -> None:
        with transaction(self._conn):
            view = self.view(app_id, commit)
            if view is None:
                raise ValueError("this change is not known")
            # Asked again under the lock: the owner may have said no since the release was judged.
            if ((not view.steps or step == ReleaseStep.DEPLOYED)
                    and (view.answer == Order.REJECT or not view.newest)):
                raise NotAllowed("this change is no longer wanted")
            self._conn.execute("INSERT INTO release_steps (change_id, step, recorded_at) VALUES (?, ?, ?)",
                               (view.id, step, utc_text(now)))

    def steps(self, app_id: str, commit: str) -> Sequence[ReleaseStep]:
        view = self.view(app_id, commit)
        return () if view is None else tuple(step for step, _ in view.steps)

    def unfinished(self, app_id: str) -> Sequence[str]:
        marks = ", ".join("?" * len(UNFINISHED))
        rows = self._conn.execute(
            "SELECT c.commit_id FROM changes c JOIN release_steps s ON s.change_id = c.id"
            f" WHERE c.app_id = ? AND s.step IN ({marks})"
            " AND s.id = (SELECT max(id) FROM release_steps WHERE change_id = c.id) ORDER BY s.id",
            (app_id, *sorted(UNFINISHED)))
        return [row[0] for row in rows]

    def newest_order(self) -> int:
        """Read before a try, so that an order given during it is not taken for a handled one."""
        return self._conn.execute("SELECT coalesce(max(id), 0) FROM orders").fetchone()[0]

    def record_try(self, view: ChangeView, code: str | None, now: datetime, answered: int | None = None) -> None:
        """Note what a try of the release part gave. `answered`: the newest order that it dealt with;
        None leaves the orders of the owner open."""
        with transaction(self._conn):
            self._conn.execute(
                "INSERT INTO release_tries (change_id, code, last_order, tried_at) VALUES (?1, ?2, coalesce(?3, 0), ?4)"
                " ON CONFLICT (change_id) DO UPDATE SET code = ?2, tried_at = ?4,"
                " last_order = coalesce(?3, last_order)",
                (view.id, code, answered, utc_text(now)))

    def paths(self) -> dict[Path, ChangeView]:
        """Give the clone of every change."""
        rows = self._conn.execute("SELECT * FROM changes").fetchall()
        return {Path(row["path"]): self._view(row) for row in rows}

    def _decide(self, app_id: str, commit: str, order: Order, now: datetime) -> None:
        with transaction(self._conn):
            view = self.view(app_id, commit)
            if view is None or not view.decidable or view.answer == Order.REJECT:
                raise NotAllowed("this change takes no decision")
            card = self._conn.execute("SELECT * FROM cards WHERE id = ?", (view.change.card_id,)).fetchone()
            if not _open_for_repair(card):
                raise NotAllowed("this card is not in repair")
            self._order(view.change.card_id, view.id, order, now)

    def _order(self, card_id: int, change_id: int | None, order: Order, now: datetime) -> None:
        self._conn.execute("INSERT INTO orders (card_id, change_id, kind, ordered_at) VALUES (?, ?, ?, ?)",
                           (card_id, change_id, order, utc_text(now)))

    def _row(self, app_id: str, commit: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM changes WHERE app_id = ? AND commit_id = ?", (app_id, commit)).fetchone()

    def _view(self, row: sqlite3.Row) -> ChangeView:
        steps = self._conn.execute(
            "SELECT step, recorded_at FROM release_steps WHERE change_id = ? ORDER BY id", (row["id"],)).fetchall()
        orders = self._conn.execute(
            "SELECT id, kind FROM orders WHERE change_id = ? ORDER BY id", (row["id"],)).fetchall()
        tried = self._conn.execute(
            "SELECT code, last_order FROM release_tries WHERE change_id = ?", (row["id"],)).fetchone()
        newest = self._conn.execute(
            "SELECT max(id) FROM changes WHERE card_id = ?", (row["card_id"],)).fetchone()[0]
        answers = [order["kind"] for order in orders if order["kind"] in (Order.APPROVE, Order.REJECT)]
        asked = [order["id"] for order in orders if order["kind"] == Order.ROLL_BACK]
        return ChangeView(
            id=row["id"],
            change=_change(row),
            material=Material(Path(row["path"]), row["diff"], row["review"]),
            saved_at=read_utc(row["saved_at"]),
            newest=newest == row["id"],
            answer=Order(answers[-1]) if answers else None,
            steps=tuple((ReleaseStep(step["step"]), read_utc(step["recorded_at"])) for step in steps),
            code=tried["code"] if tried else None,
            rollback_asked=bool(asked) and (tried is None or asked[-1] > tried["last_order"]),
        )


def _open_for_repair(card: sqlite3.Row) -> bool:
    """Whether the card waits for a fix, and none was released by hand."""
    return card["status"] == "in_repair" and card["release_version"] is None and card["release_day"] is None


def _change(row: sqlite3.Row) -> ReadyChange:
    return ReadyChange(
        card_id=row["card_id"], app_id=row["app_id"], base_commit=row["base_commit"], commit=row["commit_id"],
        files=tuple(json.loads(row["files"])), tests_passed=bool(row["tests_passed"]),
        review_passed=bool(row["review_passed"]), author_model=row["author_model"],
        reviewer_model=row["reviewer_model"], has_migration=bool(row["has_migration"]), risk=Risk(row["risk"]),
    )
