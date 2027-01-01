"""The fixed rules by which a change of an idea goes out without a second question.

The owner has already said to build it, so no level of autonomy is asked for. In doubt a rule is not
met, the owner is asked, and that stays so for the change. Plain code, no model.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime

from kazimiesh.changes.allowed import STYLES, changed, known_language, plain_change
from kazimiesh.changes.automation import NOTED_WITHIN
from kazimiesh.changes.messages import READY
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReadyChange
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.settings import AppSettings
from kazimiesh.core.types import Risk
from kazimiesh.core.version import engine_version
from kazimiesh.growth.guard import card_touches
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaDecision, awaits_build, named_files, shown_file
from kazimiesh.release.gate import ChangedFile, Code, has_migration, needs_owner
from kazimiesh.release.rules import MOST_LINES, Rules, ask_all, asks_by_name, changed_lines, plain_text
from kazimiesh.repairs import rules_of

# Consent and legal texts always wait for the owner, and the list of touchy words of the repairs does
# not name them.
_LEGAL = re.compile(r"consent|gdpr|(?<![a-z])rodo(?![a-z])|privacy|(?<![a-z])terms|(?<![a-z])legal|newsletter"
                    r"|zgod[aęyąo]|regulamin|prywatno", re.IGNORECASE)


def _read(path: str | None, line: str) -> str:
    """In a style sheet a percentage is a length, not a discount, unless it stands in a shown text."""
    if path is None or not path.lower().endswith(STYLES) or "content" in line.lower():
        return line
    return re.sub(r"(?<=\d)%", "", line)


class IdeaAutomatic:
    """Implements `release.flow.Automatic` for the changes of one idea."""

    def __init__(self, conn: sqlite3.Connection, app: AppSettings, clock: Callable[[], datetime], idea_id: int) -> None:
        self._conn = conn
        self._app = app
        self._clock = clock
        self._idea_id = idea_id
        self._store = SqliteChanges(conn)

    def judge(self, change: ReadyChange, files: Sequence[ChangedFile], patch: str) -> Code | None:
        """None: it may go out now. NOT_APPROVED: the owner is asked, and it stays so for this change."""
        view = self._store.view(change.app_id, change.commit)
        if (change.app_id != self._app.id or change.idea_id != self._idea_id or view is None
                or self._said(view.id) == "asked"):
            return Code.NOT_APPROVED
        run = self._store.last_repair(change.subject)
        noted = run is not None and run["finished_at"] is not None
        if not noted and self._clock() - view.saved_at < NOTED_WITHIN:
            return Code.BUSY  # the workshop is just writing down how it went
        idea = self._idea()
        told = self._conn.execute(
            "SELECT 1 FROM messages WHERE event = ? AND topic LIKE ?", (READY, f"change {view.id} %")).fetchone()
        is_test = rules_of(self._app).is_test
        fixed = {file.path for file in files if not (file.added and is_test(file.path))}
        paths = {*idea.draft.files, *(file.path for file in files)}
        # Without the unchanged lines around: a word that stood there before is no reason to ask.
        new = "\n".join(_read(path, line[1:]) for path, line in changed(patch))
        rules = {
            "owner_said_yes": lambda: self._said_yes(idea),
            "owner_not_asked_yet": lambda: told is None,
            "newest_change": lambda: view.newest,
            "of_the_newest_order": lambda: run["order_id"] == self._store.last_again(change.subject),
            "workshop_finished": lambda: noted,
            "tested_and_reviewed": lambda: change.releasable,
            "not_the_first_here": lambda: self._released_before(view.id),
            "risk_not_high": lambda: idea.draft.risk != Risk.HIGH and change.risk != Risk.HIGH,
            "only_files_of_the_card": lambda: bool(fixed) and fixed <= named_files(idea.draft),
            "no_migration": lambda: not has_migration(change, files),
            "no_guarded_files": lambda: not any(needs_owner(self._app, file) for file in files),
            "no_touchy_text": lambda: plain_text(patch),
            "no_legal_text": lambda: not _LEGAL.search("\n".join((new, *(file.path for file in files)))),
            "plain_paths": lambda: not any(asks_by_name(self._app, path) for path in paths),
            "no_sensitive_words": lambda: not card_touches(idea.words, idea.draft, (new, *paths)),
            "reviewer_saw_no_topic": lambda: change.topics == (),
            "known_languages": lambda: all(known_language(file.path) for file in files),
        }
        # Nobody looked at an idea that started alone, so what was built has to be small, whatever the
        # model called it.
        if SqliteIdeas(self._conn, None).started_alone(idea.id) and self._decided(idea) is None:
            rules |= {
                "only_shown_files": lambda: all(
                    shown_file(file.path) or (file.added and is_test(file.path)) for file in files),
                "few_lines": lambda: changed_lines(patch) <= MOST_LINES,
                "only_plain_lines": lambda: plain_change(
                    "\n".join(_without_new_tests(patch, files, is_test)), view.material.path),
            }
        met = ask_all(rules)
        if not all(met.values()):
            with transaction(self._conn):
                self._write(view.id, False, met)
            return Code.NOT_APPROVED
        self._met = change.commit, met
        return None

    def begin(self, change: ReadyChange) -> None:
        commit, met = self._met
        if commit != change.commit:
            raise ValueError("this change was not judged")
        view = self._store.view(change.app_id, change.commit)
        if self._said(view.id) is None:
            with transaction(self._conn):
                self._write(view.id, True, met)

    def still_on(self) -> bool:
        return awaits_build(self._idea())

    def _idea(self) -> Idea:
        return SqliteIdeas(self._conn, None).get(self._idea_id)  # `get` needs no settings

    def _said_yes(self, idea: Idea) -> bool:
        """By the owner's decision, or by the rules that start a small idea, which write that down as a
        passed decision without a change."""
        if not awaits_build(idea):
            return False
        decided = self._decided(idea)
        # A talked over idea starts to be built when the owner sets its last stage.
        return decided in (IdeaDecision.YES, IdeaDecision.TALK) or (
            SqliteIdeas(self._conn, None).started_alone(idea.id))

    def _decided(self, idea: Idea) -> IdeaDecision | None:
        return SqliteIdeas(self._conn, None).record(idea.id).decision

    def _released_before(self, change_id: int) -> bool:
        """One that was taken back or failed afterwards says nothing of the way out."""
        return self._conn.execute(
            "SELECT 1 FROM changes c WHERE c.app_id = ? AND c.id != ? AND"
            " (SELECT step FROM release_steps WHERE change_id = c.id ORDER BY id DESC LIMIT 1) = 'healthy'",
            (self._app.id, change_id)).fetchone() is not None

    def _said(self, change_id: int) -> str | None:
        row = self._conn.execute(
            "SELECT result FROM automatic_decisions WHERE idea_id = ? AND change_id = ? ORDER BY id DESC LIMIT 1",
            (self._idea_id, change_id)).fetchone()
        return None if row is None else row["result"]

    def _write(self, change_id: int, passed: bool, met: Rules) -> None:
        self._conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, change_id, result, rules, engine_version, decided_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self._app.id, self._idea_id, change_id, "passed" if passed else "asked", json.dumps(dict(met)),
             engine_version(), utc_text(self._clock())))


def _without_new_tests(patch: str, files: Sequence[ChangedFile], is_test: Callable[[str], bool]) -> list[str]:
    """Give the patch without the new tests: they run only in the tester, and never reach a visitor."""
    added = {file.path for file in files if file.added and is_test(file.path)}
    kept, section = [], []
    for line in [*patch.split("\n"), "diff --git "]:
        if line.startswith("diff --git ") and section:
            # The names stand above the first hunk; below it a line of a page could pose as one.
            hunk = next((i for i, entry in enumerate(section) if entry.startswith("@@")), len(section))
            if not any(entry == f"+++ b/{path}" for entry in section[:hunk] for path in added):
                kept.extend(section)
            section = []
        section.append(line)
    return kept
