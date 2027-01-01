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

from kazimiesh.core.changes import UNFINISHED, Material, ReadyChange, ReleaseStep, Subject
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
    newest: bool  # of its card or idea; a yes to an older one does not hold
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
        """Whether this change can no longer solve its card or build its idea, so that another may be written."""
        return (not self.change.releasable or self.outdated or self.last_step == ReleaseStep.ROLLED_BACK
                or (not self.steps and self.answer == Order.REJECT))


class SqliteChanges:
    """Implements `ChangeStore`."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def save(self, change: ReadyChange, now: datetime, material: Material) -> None:
        subject = change.subject
        values = (
            change.app_id, change.commit, change.base_commit, change.card_id, change.idea_id, json.dumps(change.files),
            change.tests_passed, change.review_passed, change.author_model, change.reviewer_model,
            change.has_migration, change.risk, str(material.path), material.diff, material.review,
            None if change.topics is None else json.dumps(change.topics),
        )
        with transaction(self._conn):
            row = self._subject_row(subject)
            if row is None or row["app_id"] != change.app_id:
                raise ValueError(f"the {subject.kind} is of another application")
            # Under the lock: the owner may have talked it over, or asked anew, since the last call of a model.
            if subject.kind == "idea":
                run = self.last_repair(subject)
                if not self._takes_change(subject) or (run and run["order_id"] != self.last_again(subject)):
                    raise NotAllowed("this change is no longer wanted")
            # Two changes of one subject under way would each undo the other.
            if any(view.last_step in UNFINISHED for view in self.of_subject(subject)):
                raise NotAllowed(f"a change of this {subject.kind} is going out")
            self._conn.execute(
                "INSERT INTO changes (app_id, commit_id, base_commit, card_id, idea_id, files, tests_passed,"
                " review_passed, author_model, reviewer_model, has_migration, risk, path, diff, review, topics,"
                " saved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
        return self.of_subject(Subject("card", card_id))

    def of_subject(self, subject: Subject) -> list[ChangeView]:
        """Give the changes of a card or an idea, the newest first."""
        rows = self._conn.execute(
            f"SELECT * FROM changes WHERE {subject.kind}_id = ? ORDER BY id DESC", (subject.id,))
        return [self._view(row) for row in rows.fetchall()]

    def newest_of_cards(self, app_id: str) -> list[ChangeView]:
        """Give the newest change of every card of an application, the oldest card first."""
        return self._newest_of(app_id, "card_id")

    def newest_of_ideas(self, app_id: str) -> list[ChangeView]:
        """The same for ideas."""
        return self._newest_of(app_id, "idea_id")

    def _newest_of(self, app_id: str, column: str) -> list[ChangeView]:
        rows = self._conn.execute(
            f"SELECT * FROM changes WHERE id IN (SELECT max(id) FROM changes WHERE app_id = ? AND {column} IS NOT NULL"
            f" GROUP BY {column}) ORDER BY {column}", (app_id,))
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
        if view is None:
            return False
        # A no to an idea holds also for a change that the workshop saved after it.
        return view.answer == Order.REJECT or self._refused(view.change.subject)

    def ask_rollback(self, app_id: str, commit: str, now: datetime) -> None:
        with transaction(self._conn):
            view = self.view(app_id, commit)
            if view is None or not view.can_roll_back:
                raise NotAllowed("this change is not released")
            self._order(view.change.subject, view.id, Order.ROLL_BACK, now)

    def ask_again(self, subject: Subject | int, now: datetime) -> None:
        """Let the workshop write another change for a card or an idea."""
        subject = Subject.of(subject)
        with transaction(self._conn):
            if not self._takes_change(subject):
                raise NotAllowed("this card is not in repair" if subject.kind == "card" else "this idea is not built")
            newest = next(iter(self.of_subject(subject)), None)
            last = self.last_repair(subject)
            if last is None or last["finished_at"] is None or last["order_id"] != self.last_again(subject):
                raise NotAllowed("the workshop has not finished")
            if newest is not None and not newest.over and last["reason"] == "ready":
                raise NotAllowed("the last change is still open")
            self._order(subject, None, Order.AGAIN, now)

    def start_over(self, subject: Subject, now: datetime) -> None:
        """Take the owner's word for a build, with a count of tries of its own; what was built before does
        not go out. Within a transaction of the caller."""
        self._order(subject, None, Order.AGAIN, now)
        self.drop_pending(subject, now)

    def drop_pending(self, subject: Subject, now: datetime) -> None:
        """Say no to the newest change that has not gone out. Within a transaction of the caller."""
        views = self.of_subject(subject)
        if views and views[0].answer != Order.REJECT and (not views[0].steps or views[0].under_way):
            self._order(subject, views[0].id, Order.REJECT, now)

    def last_again(self, subject: Subject | int) -> int:
        """The number of the newest order for another fix, or 0."""
        subject = Subject.of(subject)
        return self._conn.execute(
            f"SELECT coalesce(max(id), 0) FROM orders WHERE {subject.kind}_id = ? AND kind = 'again'", (subject.id,)
        ).fetchone()[0]

    def last_repair(self, subject: Subject | int) -> sqlite3.Row | None:
        subject = Subject.of(subject)
        return self._conn.execute(
            f"SELECT * FROM repairs WHERE {subject.kind}_id = ? ORDER BY id DESC LIMIT 1", (subject.id,)).fetchone()

    def refuse(self, subject: Subject, now: datetime) -> None:
        """Take the owner's no to an idea to its newest change. Within a transaction of the caller, so that
        the idea and the change do not disagree."""
        views = self.of_subject(subject)
        # From the deploy on only taking back helps.
        if any(view.last_step in (ReleaseStep.DEPLOYED, ReleaseStep.HEALTHY, ReleaseStep.ROLLING_BACK)
               for view in views):
            raise NotAllowed("this change is released: take it back instead")
        self.drop_pending(subject, now)

    def record_step(self, app_id: str, commit: str, step: ReleaseStep, now: datetime) -> None:
        with transaction(self._conn):
            view = self.view(app_id, commit)
            if view is None:
                raise ValueError("this change is not known")
            # An idea may have gone to a talk, or to the owner's own hands, without any no.
            subject = view.change.subject
            if not view.steps and subject.kind == "idea" and not self._takes_change(subject):
                raise NotAllowed("this idea is not built")
            # Asked again under the lock: the owner may have said no since the release was judged.
            if ((not view.steps or step == ReleaseStep.DEPLOYED)
                    and (self.rejected(app_id, commit) or not view.newest)):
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
            subject = view.change.subject
            if not self._takes_change(subject):
                raise NotAllowed("this card is not in repair" if subject.kind == "card" else "this idea is not built")
            self._order(subject, view.id, order, now)

    def _order(self, subject: Subject, change_id: int | None, order: Order, now: datetime) -> None:
        self._conn.execute(f"INSERT INTO orders ({subject.kind}_id, change_id, kind, ordered_at) VALUES (?, ?, ?, ?)",
                           (subject.id, change_id, order, utc_text(now)))

    def held(self, idea_id: int) -> bool:
        """The owner builds it from the file, and has not asked the service to since. It must not be
        built by both."""
        row = self._conn.execute(
            "SELECT result FROM automatic_decisions WHERE idea_id = ? AND change_id IS NULL"
            " AND json_extract(rules, '$.after_pause') IS NULL AND json_extract(rules, '$.taken_back') IS NULL"
            " ORDER BY id DESC LIMIT 1", (idea_id,)).fetchone()
        return row is not None and row[0] == "asked"

    def _subject_row(self, subject: Subject) -> sqlite3.Row | None:
        return self._conn.execute(f"SELECT * FROM {subject.kind}s WHERE id = ?", (subject.id,)).fetchone()

    def _takes_change(self, subject: Subject) -> bool:
        """Whether the card or idea waits for its change from the service, and none was released by hand."""
        row = self._subject_row(subject)
        wanted = "in_repair" if subject.kind == "card" else "building"
        return (row is not None and row["status"] == wanted and row["release_version"] is None
                and row["release_day"] is None and not (subject.kind == "idea" and self.held(subject.id)))

    def _refused(self, subject: Subject) -> bool:
        return subject.kind == "idea" and self._subject_row(subject)["status"] == "rejected"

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
        column = "card_id" if row["idea_id"] is None else "idea_id"
        newest = self._conn.execute(
            f"SELECT max(id) FROM changes WHERE {column} = ?", (row[column],)).fetchone()[0]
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


def _change(row: sqlite3.Row) -> ReadyChange:
    return ReadyChange(
        card_id=row["card_id"], idea_id=row["idea_id"], app_id=row["app_id"], base_commit=row["base_commit"], commit=row["commit_id"],
        files=tuple(json.loads(row["files"])), tests_passed=bool(row["tests_passed"]),
        review_passed=bool(row["review_passed"]), author_model=row["author_model"],
        topics=None if row["topics"] is None else tuple(json.loads(row["topics"])),
        reviewer_model=row["reviewer_model"], has_migration=bool(row["has_migration"]), risk=Risk(row["risk"]),
    )
