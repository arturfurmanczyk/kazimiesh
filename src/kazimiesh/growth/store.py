"""Ideas in SQLite, with their decisions and verdicts.

Every change reads the state under the write lock, so a form sent twice, or two processes, change an
idea once."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta

from kazimiesh.changes.messages import IDEA_STARTED, Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import UNFINISHED, Subject
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import NotAllowed, Risk, Verdict, owner_note
from kazimiesh.core.version import engine_version
from kazimiesh.growth.guard import plain_idea
from kazimiesh.growth.measure import too_few_entries
from kazimiesh.growth.types import (
    WORDS_LIMIT, Idea, IdeaDecision, IdeaDraft, IdeaReject, IdeaStatus, Judged, Size, Stage, draft_from_json,
    draft_to_json, move_idea, starts_alone,
)

LATER_DAYS = 30

_RISKS = (Risk.LOW, Risk.MEDIUM, Risk.HIGH)
_SIZES = (Size.MEDIUM, Size.LARGE)
_log = logging.getLogger(__name__)

_VERSION = re.compile(r"[A-Za-z0-9_.+\-]{1,64}")  # as the export allows it


class IdeaNotFound(LookupError):
    """There is no idea with this id."""


class IdeaUnreadable(RuntimeError):
    """What is stored of an idea cannot be read; str() is a reason code."""


@dataclass(frozen=True)
class IdeaRecord:
    """The newest decision and the newest verdict of an idea."""

    decision: IdeaDecision | None
    reason: IdeaReject | None
    note: str | None
    verdict: Verdict | None
    given_by: str | None
    before: float | None
    after: float | None


class SqliteIdeas:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._settings = settings

    def create(self, app_id: str, words: str, now: datetime) -> Idea:
        app = next((app for app in self._settings.apps if app.id == app_id), None)
        if app is None:
            raise IdeaNotFound("app_unknown")
        words = words.replace("\r\n", "\n").strip()  # a form sends two characters for one line break
        # SQLite counts a text only up to its first zero character.
        if not 1 <= len(words) <= WORDS_LIMIT or "\0" in words:
            raise ValueError("words_invalid")
        with transaction(self._conn):
            idea_id = self._conn.execute(
                "INSERT INTO ideas (project, app_id, words, created_at) VALUES (?, ?, ?, ?)",
                (app.project_id, app_id, words, utc_text(now)),
            ).lastrowid
        return self._idea(idea_id)

    def get(self, idea_id: int) -> Idea | None:
        row = self._conn.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,)).fetchone()
        if row is None:
            return None
        idea = _readable(row)
        if idea is None:
            raise IdeaUnreadable("idea_unreadable")
        return idea

    def list(self, *, project: str | None = None, status: IdeaStatus | None = None) -> list[Idea]:
        rows = self._conn.execute(
            "SELECT * FROM ideas WHERE (?1 IS NULL OR project = ?1) AND (?2 IS NULL OR status = ?2) ORDER BY id",
            (project, status),
        )
        # One damaged row must not take every page that lists ideas with it.
        return [idea for row in rows if (idea := _readable(row)) is not None]

    def builds(self, app_id: str) -> bool:
        """Whether the service builds the ideas of this application: it writes them and releases them."""
        app = self._app(app_id)
        return bool(app and app.workshop.enabled and app.release.enabled and not app.own)

    def save_draft(self, idea_id: int, draft: IdeaDraft, *, alone: datetime | None = None) -> Idea:
        """Keep the card the model wrote; it waits for the owner's decision.

        `alone`: the present moment; a small idea then starts without that decision where the service
        builds. The card, the start, the note that the rules decided and the message are written together.
        While the application is paused, only a note that it is to start afterwards."""
        with transaction(self._conn):
            card = self._card(idea_id, draft, (IdeaStatus.WAITING,))
            idea = self._idea(idea_id)
            if alone is not None and self._may_start(idea, card):
                if is_paused(self._conn, idea.app_id):
                    self._mark(idea, "asked", {"after_pause": True}, alone)
                else:
                    self._start_alone(idea_id, alone)
        return self._idea(idea_id)

    def publish(self, idea_id: int, draft: IdeaDraft, *, shown: IdeaStatus | None = None) -> Idea:
        """Keep the card as the owner has it, whether the model wrote one or not. `shown` as in `decide`."""
        with transaction(self._conn):
            self._card(idea_id, draft, (IdeaStatus.WAITING, IdeaStatus.OPEN), shown)
            if self._after_pause(idea_id):
                self._mark(self._idea(idea_id), "asked", {"after_pause": False}, datetime.now(UTC))
        return self._idea(idea_id)

    def start_after_pause(self, now: datetime) -> None:
        """Start the small ideas that met a pause, unless the owner has touched them since."""
        for idea in self.list(status=IdeaStatus.OPEN):
            with transaction(self._conn):
                idea = self._idea(idea.id)
                if (idea.status == IdeaStatus.OPEN and self._after_pause(idea.id)
                        and self.record(idea.id).decision is None and not is_paused(self._conn, idea.app_id)
                        and self._may_start(idea, idea.draft)):
                    self._start_alone(idea.id, now)

    def _may_start(self, idea: Idea, card: IdeaDraft) -> bool:
        return (self.builds(idea.app_id) and starts_alone(card)
                and plain_idea(self._app(idea.app_id), idea.words, card))

    def _card(
        self, idea_id: int, draft: IdeaDraft, sources: tuple[IdeaStatus, ...], shown: IdeaStatus | None = None,
    ) -> IdeaDraft:
        """Within a transaction of the caller; give the card as it is kept."""
        idea = self._idea(idea_id)
        status = idea.status
        # The table of moves also leads from `later` to `open`, and that is not a new card.
        if status not in sources:
            raise NotAllowed("this idea has its card")
        if shown is not None and shown != status:
            raise NotAllowed("the idea has changed since the form was drawn")
        # Another process may have drafted since the caller read the idea. What it found stays.
        if idea.draft is not None:
            draft = replace(draft, risk=max(draft.risk, idea.draft.risk, key=_RISKS.index),
                            size=max(draft.size, idea.draft.size, key=_SIZES.index))
        self._conn.execute(
            "UPDATE ideas SET status = ?, draft = ?, failure = NULL WHERE id = ?",
            (status if status == IdeaStatus.OPEN else move_idea(status, IdeaStatus.OPEN), draft_to_json(draft),
             idea_id),
        )
        return draft

    def _start_alone(self, idea_id: int, now: datetime) -> None:
        idea = self._idea(idea_id)
        self._conn.execute("UPDATE ideas SET status = ?, stage = ? WHERE id = ?",
                           (move_idea(idea.status, IdeaStatus.BUILDING), Stage.BUILD, idea_id))
        self._mark(idea, "passed", {"small_idea": True}, now)
        Messages(self._conn, lambda: now).add(f"idea {idea_id}", Subject("idea", idea_id), IDEA_STARTED)

    def _mark(self, idea: Idea, result: str, rules: Mapping[str, int], now: datetime) -> None:
        """A decision of the rules about the idea itself, without a change. Within a transaction."""
        self._conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (idea.app_id, idea.id, result, json.dumps(dict(rules)), engine_version(), utc_text(now)))

    def _after_pause(self, idea_id: int) -> bool:
        row = self._conn.execute(
            "SELECT json_extract(rules, '$.after_pause') FROM automatic_decisions WHERE idea_id = ?"
            " AND change_id IS NULL AND json_extract(rules, '$.after_pause') IS NOT NULL ORDER BY id DESC LIMIT 1",
            (idea_id,)).fetchone()
        return row is not None and bool(row[0])

    def entries_too_few(self, idea: Idea, today: date) -> int | None:
        """How many entries there were before today, when the card's measure cannot be judged by them."""
        expected = idea.draft and idea.draft.expected
        return too_few_entries(self._conn, idea.app_id, expected.measure, today) if expected else None

    def started_alone(self, idea_id: int) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM automatic_decisions WHERE idea_id = ? AND change_id IS NULL"
            " AND json_extract(rules, '$.small_idea')", (idea_id,)).fetchone() is not None

    def held(self, idea_id: int) -> bool:
        """The owner was given a file for it while the service did not build, and has not asked it to
        since. It must not be built by both."""
        row = self._conn.execute(
            "SELECT result FROM automatic_decisions WHERE idea_id = ? AND change_id IS NULL"
            " AND json_extract(rules, '$.after_pause') IS NULL AND json_extract(rules, '$.taken_back') IS NULL"
            " ORDER BY id DESC LIMIT 1", (idea_id,)).fetchone()
        return row is not None and row[0] == "asked"

    def hold(self, idea_id: int, now: datetime) -> None:
        """The file for an idea in building was downloaded where the service does not build it."""
        with transaction(self._conn):
            idea = self._idea(idea_id)
            if idea.status == IdeaStatus.BUILDING and not self.builds(idea.app_id) and not self.held(idea_id):
                self._mark(idea, "asked", {"built_by_hand": True}, now)
                SqliteChanges(self._conn).drop_pending(Subject("idea", idea_id), now)

    def unhold(self, idea_id: int, now: datetime) -> None:
        """The owner asks the service to build what was given as a file. Within a transaction of the caller."""
        self._mark(self._idea(idea_id), "passed", {"build_asked": True}, now)

    def _enter_building(self, idea: Idea, now: datetime) -> None:
        """Within a transaction of the caller. A yes given where nothing is built is a yes to a file, also
        when building is switched on later."""
        if not self.builds(idea.app_id):
            self._mark(idea, "asked", {"built_by_hand": True}, now)
        elif self.held(idea.id):
            self.unhold(idea.id, now)
        self._built_anew(idea.id, now)

    def _app(self, app_id: str) -> AppSettings | None:
        return next((app for app in self._settings.apps if app.id == app_id), None)

    def _built_anew(self, idea_id: int, now: datetime) -> None:
        """An idea that comes back from a talk starts over: what was tried before does not count."""
        subject = Subject("idea", idea_id)
        changes = SqliteChanges(self._conn)
        if changes.last_repair(subject) is not None or changes.of_subject(subject):
            changes.start_over(subject, now)

    def decide(
        self, idea_id: int, decision: IdeaDecision, now: datetime,
        reason: IdeaReject | None = None, note: str | None = None, *, shown: IdeaStatus | None = None,
    ) -> Idea:
        """`shown` is the state the owner saw when deciding: a form drawn from another one is refused."""
        note = owner_note(note)
        if note is not None and decision != IdeaDecision.NO:
            raise ValueError("a note belongs only to a no")
        if (reason is not None) != (decision == IdeaDecision.NO):
            raise ValueError("a reason is needed for no, and only for no")
        target, stage = {
            IdeaDecision.YES: (IdeaStatus.BUILDING, Stage.BUILD),
            IdeaDecision.TALK: (IdeaStatus.TALKING, Stage.TALK),
            IdeaDecision.LATER: (IdeaStatus.LATER, None),
            IdeaDecision.NO: (IdeaStatus.REJECTED, None),
        }[decision]
        hidden = None
        if decision == IdeaDecision.LATER:
            hidden = (now.astimezone(UTC).date() + timedelta(days=LATER_DAYS)).isoformat()
        with transaction(self._conn):
            idea = self._idea(idea_id)
            if shown is not None and shown != idea.status:
                raise NotAllowed("the idea has changed since the form was drawn")
            status = move_idea(idea.status, target)
            if decision in (IdeaDecision.NO, IdeaDecision.TALK) and idea.status == IdeaStatus.BUILDING:
                # It reaches a change that is going out, in the same transaction as the idea.
                SqliteChanges(self._conn).refuse(Subject("idea", idea_id), now)
            if status == IdeaStatus.BUILDING:
                self._enter_building(idea, now)
            self._conn.execute(
                "UPDATE ideas SET status = ?, stage = ?, hidden_until = ? WHERE id = ?",
                (status, stage, hidden, idea_id),
            )
            self._conn.execute(
                "INSERT INTO idea_decisions (idea_id, decision, reason, note, decided_at) VALUES (?, ?, ?, ?, ?)",
                (idea_id, decision, reason, note, utc_text(now)),
            )
        return self._idea(idea_id)

    def set_stage(self, idea_id: int, stage: Stage, *, shown: Stage | None = None,
                  now: datetime | None = None) -> Idea:
        """Mark how far a talked over idea is; the last stage starts the building. `shown` as in `decide`."""
        with transaction(self._conn):
            idea = self._idea(idea_id)
            status = idea.status
            if status != IdeaStatus.TALKING:
                raise NotAllowed("only an idea that is talked over has stages")
            if shown is not None and shown != idea.stage:
                raise NotAllowed("the idea has changed since the form was drawn")
            if stage == Stage.BUILD:
                status = move_idea(status, IdeaStatus.BUILDING)
                self._enter_building(idea, now or datetime.now(UTC))
            self._conn.execute("UPDATE ideas SET status = ?, stage = ? WHERE id = ?", (status, stage, idea_id))
        return self._idea(idea_id)

    def set_release(self, idea_id: int, *, version: str | None = None, day: date | None = None) -> Idea:
        if (version is None) == (day is None):
            raise ValueError("give a version or a day")
        if version is not None:
            version = version.strip()
            if not _VERSION.fullmatch(version):
                raise ValueError("version_invalid")
        elif type(day) is not date:
            raise ValueError("day_invalid")
        with transaction(self._conn):
            if self._idea(idea_id).status != IdeaStatus.BUILDING:
                raise NotAllowed("only an idea that is built takes a release")
            # With a release recorded nothing else of the application could finish the one under way.
            if any(view.last_step in UNFINISHED
                   for view in SqliteChanges(self._conn).of_subject(Subject("idea", idea_id))):
                raise ValueError("release_under_way")
            self._conn.execute(
                "UPDATE ideas SET release_version = ?, release_day = ? WHERE id = ?",
                (version, None if day is None else day.isoformat(), idea_id),
            )
        return self._idea(idea_id)

    def take_back_release(self, idea_id: int, change_id: int, now: datetime) -> None:
        """The change that the service released was taken back. An idea that was being measured is closed
        without a verdict, for there is nothing to measure any more.

        Once for each change, whatever day stands at the idea: the owner may have corrected it, and may
        record a release of their own afterwards."""
        with transaction(self._conn):
            idea = self._idea(idea_id)
            if self._conn.execute(
                    "SELECT 1 FROM automatic_decisions WHERE idea_id = ? AND json_extract(rules, '$.taken_back') = ?",
                    (idea_id, change_id)).fetchone() is not None:
                return
            self._mark(idea, "asked", {"taken_back": change_id}, now)
            if idea.status not in (IdeaStatus.BUILDING, IdeaStatus.MEASURING):
                return
            status = idea.status
            if status == IdeaStatus.MEASURING:
                status = move_idea(status, IdeaStatus.CLOSED)
            self._conn.execute("UPDATE ideas SET status = ?, release_version = NULL, release_day = NULL WHERE id = ?",
                               (status, idea_id))

    def recognise(self, app_id: str, marks: Mapping[int, datetime], version: str | None, day: date) -> list[int]:
        """Record the release of the ideas in building that a commit in the running code is for.

        A commit older than its idea belongs to one of an earlier database. What the owner recorded stays. So
        does an idea whose change the service releases itself: its commit carries the same line and stays in
        the history also after it was taken back, so such an idea is recorded from its steps alone."""
        if version is not None and not _VERSION.fullmatch(version):
            version = None
        recorded = []
        with transaction(self._conn):
            for idea_id, moment in sorted(marks.items()):
                changed = self._conn.execute(
                    "UPDATE ideas SET release_version = ?, release_day = ?"
                    " WHERE id = ? AND app_id = ? AND status = 'building' AND created_at <= ?"
                    "  AND release_version IS NULL AND release_day IS NULL"
                    "  AND NOT EXISTS (SELECT 1 FROM changes c JOIN release_steps s ON s.change_id = c.id"
                    "   WHERE c.idea_id = ideas.id)",
                    (version, None if version is not None else day.isoformat(), idea_id, app_id, utc_text(moment)),
                )
                if changed.rowcount == 1:
                    recorded.append(idea_id)
        return recorded

    def start_measuring(self, idea_id: int, day: date, *, read: Idea | None = None) -> Idea:
        """`day` is the day of the release. `read` is the idea it was taken from: a release that has been
        corrected since is not overwritten."""
        with transaction(self._conn):
            idea = self._idea(idea_id)
            if read is not None and (idea.release_version, idea.release_day) != (read.release_version,
                                                                                read.release_day):
                raise NotAllowed("the release has changed since it was read")
            status = move_idea(idea.status, IdeaStatus.MEASURING)
            self._conn.execute(
                "UPDATE ideas SET status = ?, stage = NULL, release_day = ? WHERE id = ?",
                (status, day.isoformat(), idea_id),
            )
        return self._idea(idea_id)

    def close(self, idea_id: int, judged: Judged, first: date, last: date, now: datetime) -> Idea:
        with transaction(self._conn):
            status = move_idea(self._idea(idea_id).status, IdeaStatus.CLOSED)
            self._conn.execute("UPDATE ideas SET status = ? WHERE id = ?", (status, idea_id))
            self._conn.execute(
                "INSERT INTO idea_verdicts (idea_id, verdict, given_by, before_value, after_value, first_day,"
                " last_day, decided_at) VALUES (?, ?, 'measured', ?, ?, ?, ?, ?)",
                (idea_id, judged.verdict, judged.before, judged.after, first.isoformat(), last.isoformat(),
                 utc_text(now)),
            )
        return self._idea(idea_id)

    def owner_verdict(self, idea_id: int, verdict: Verdict, now: datetime) -> None:
        """The owner's word, once, where the numbers could not tell."""
        if verdict == Verdict.NOT_ENOUGH_DATA:
            raise ValueError("verdict_invalid")
        with transaction(self._conn):
            self._idea(idea_id)
            if self.record(idea_id).verdict != Verdict.NOT_ENOUGH_DATA:
                raise NotAllowed("the owner judges only what the numbers could not")
            self._conn.execute(
                "INSERT INTO idea_verdicts (idea_id, verdict, given_by, decided_at) VALUES (?, ?, 'owner', ?)",
                (idea_id, verdict, utc_text(now)),
            )

    def failed(self, idea_id: int, code: str, now: datetime, *, counts: bool) -> None:
        """Note why no card was drafted. `counts`: this was a try, of which an idea has only a few."""
        with transaction(self._conn):
            self._waiting(idea_id)
            self._conn.execute(
                "UPDATE ideas SET failure = ?, tried_at = ?, tries = tries + ? WHERE id = ?",
                (code, utc_text(now), int(counts), idea_id),
            )

    def start_try(self, idea_id: int, now: datetime) -> None:
        """Count a try before it is paid for, so that a process that is killed leaves it counted."""
        with transaction(self._conn):
            self._waiting(idea_id)
            self._conn.execute(
                "UPDATE ideas SET failure = NULL, tried_at = ?, tries = tries + 1 WHERE id = ?",
                (utc_text(now), idea_id),
            )

    def tried_at(self, idea_id: int) -> datetime | None:
        row = self._conn.execute("SELECT tried_at FROM ideas WHERE id = ?", (idea_id,)).fetchone()
        return None if row is None or row[0] is None else read_utc(row[0])

    def try_again(self, idea_id: int) -> Idea:
        with transaction(self._conn):
            self._waiting(idea_id)
            self._conn.execute(
                "UPDATE ideas SET tries = 0, tried_at = NULL, failure = NULL WHERE id = ?", (idea_id,))
        return self._idea(idea_id)

    def wake(self, today: date) -> int:
        """Open again the ideas whose time of waiting is over."""
        with transaction(self._conn):
            woken = self._conn.execute(
                "UPDATE ideas SET status = ?, hidden_until = NULL WHERE status = ? AND hidden_until <= ?",
                (move_idea(IdeaStatus.LATER, IdeaStatus.OPEN), IdeaStatus.LATER, today.isoformat()),
            )
        return woken.rowcount

    def record(self, idea_id: int) -> IdeaRecord:
        self._idea(idea_id)
        decided = self._newest("SELECT decision, reason, note FROM idea_decisions", idea_id)
        judged = self._newest("SELECT verdict, given_by, before_value, after_value FROM idea_verdicts", idea_id)
        return IdeaRecord(
            None if decided is None else IdeaDecision(decided["decision"]),
            None if decided is None or decided["reason"] is None else IdeaReject(decided["reason"]),
            None if decided is None else decided["note"],
            None if judged is None else Verdict(judged["verdict"]),
            None if judged is None else judged["given_by"],
            None if judged is None else judged["before_value"],
            None if judged is None else judged["after_value"],
        )

    def _newest(self, query: str, idea_id: int) -> sqlite3.Row | None:
        return self._conn.execute(f"{query} WHERE idea_id = ? ORDER BY id DESC LIMIT 1", (idea_id,)).fetchone()

    def _waiting(self, idea_id: int) -> None:
        if self._idea(idea_id).status != IdeaStatus.WAITING:
            raise NotAllowed("only an idea without a card is drafted")

    def _idea(self, idea_id: int) -> Idea:
        idea = self.get(idea_id)
        if idea is None:
            raise IdeaNotFound("idea_unknown")
        return idea


def _readable(row: sqlite3.Row) -> Idea | None:
    try:
        return _read(row)
    except (ValueError, KeyError, TypeError, AttributeError):
        # The number alone: what cannot be read may hold the words of the owner.
        _log.error("idea not read: idea %d", row["id"], extra={"error_code": "idea_unreadable"})
        return None


def _read(row: sqlite3.Row) -> Idea:
    return Idea(
        id=row["id"],
        project=row["project"],
        app_id=row["app_id"],
        words=row["words"],
        status=IdeaStatus(row["status"]),
        stage=None if row["stage"] is None else Stage(row["stage"]),
        draft=None if row["draft"] is None else draft_from_json(row["draft"]),
        created_at=read_utc(row["created_at"]),
        hidden_until=None if row["hidden_until"] is None else date.fromisoformat(row["hidden_until"]),
        release_version=row["release_version"],
        release_day=None if row["release_day"] is None else date.fromisoformat(row["release_day"]),
        tries=row["tries"],
        failure=row["failure"],
    )
