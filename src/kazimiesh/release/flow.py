"""One release from the merge to the check, and back. It may be cut off anywhere and called again.

After a deploy was ordered, a restart does not know how its check went, so the version is taken
back. Only a server that put the deploy off, and still runs the version from before, is asked again. The meaning of each step is in `core/changes.py`.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from kazimiesh.core.changes import ChangeStore, ReadyChange, ReleaseStep as Step, Subject
from kazimiesh.core.settings import AppSettings
from kazimiesh.core.types import Verdict
from kazimiesh.release.connector import ConnectorError, Health, NotNow
from kazimiesh.release.gate import ChangedFile, Code, has_migration, refusal, refused_record
from kazimiesh.release.repository import GitError
from kazimiesh.release.window import Window, in_window

log = logging.getLogger(__name__)


class Repository(Protocol):
    def take(self, commit: str) -> None: ...
    def read_main(self) -> str: ...
    def contains(self, commit: str, ancestor: str) -> bool: ...
    def same_tree(self, one: str, other: str) -> bool: ...
    def diff(self, base: str, commit: str) -> Sequence[ChangedFile]: ...
    def patch(self, base: str, commit: str) -> str: ...
    def merge(self, base: str, commit: str) -> None: ...
    def revert(self, base: str, commit: str, now: datetime) -> None: ...


class Connector(Protocol):
    def deploy(self, commit: str) -> None: ...
    def health(self) -> Health: ...
    def rollback(self, commit: str) -> None: ...


class Event(StrEnum):  # the texts are in notify/telegram.py
    RELEASED = "released"  # and nobody was asked
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"
    WAITING = "waiting"  # an unfinished release cannot go on; tried again later
    ROLLBACK_BLOCKED = "rollback_blocked"  # worse, but it could not be taken back


class Owner(Protocol):
    def tell(self, app_id: str, subject: Subject, event: Event, code: Code | None) -> bool:
        """Store the message, to be sent until it arrives, and say whether it was stored.

        Nobody asks again later, so sending it directly is not enough. The same message may come
        many times; the owner is to get it once."""
        ...


class Automatic(Protocol):
    """Decides about a change that the owner has not approved, by fixed rules."""

    def judge(self, change: ReadyChange, files: Sequence[ChangedFile], patch: str) -> Code | None:
        """None: it may go out now. NOT_APPROVED: the owner is asked, for good. Others: not yet."""
        ...

    def begin(self, change: ReadyChange) -> None:
        """Record the yes of the rules, before anything is changed."""
        ...

    def still_on(self) -> bool:
        """Asked again just before the deploy."""
        ...


@dataclass(frozen=True)
class Result:
    step: Step | None  # where the release ended; None: this call changed nothing
    code: Code | None = None
    told: bool = False  # whether a message to the owner was stored, if there was one

    @property
    def back_to_workshop(self) -> bool:
        return self.code in (Code.STALE, Code.FILES_DIFFER, Code.CLOSED_PATH)


@contextmanager
def app_lock(folder: Path, app_id: str) -> Iterator[bool]:
    """Give False when another process or thread holds it. It ends with the process."""
    conn = sqlite3.connect(folder / f"release-{app_id}.lock", timeout=0, isolation_level=None)
    try:
        try:
            conn.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            yield False
        else:
            yield True
    finally:
        conn.close()


class Releases:
    def __init__(self, app: AppSettings, *, store: ChangeStore, repository: Repository, connector: Connector,
                 owner: Owner, locks: Path, clock: Callable[[], datetime], window: Window | None = None,
                 automatic: Automatic | None = None, paused: Callable[[], bool] = lambda: False) -> None:
        """Without `automatic` nothing goes out unasked. `paused` stops releases, never a rollback."""
        self._app = app
        self._store = store
        self._repository = repository
        self._connector = connector
        self._owner = owner
        self._locks = locks
        self._clock = clock
        self._window = window
        self._automatic = automatic
        self._paused = paused

    def release(self, commit: str) -> Result:
        """Release this commit, or finish what was cut off."""
        with app_lock(self._locks, self._app.id) as mine:
            if not mine:
                return Result(None, Code.BUSY)
            result = self._release(commit)
            # An unfinished release holds up all others, so it does not wait in silence.
            change = self._store.get(self._app.id, commit)
            if (result.step is None and change and result.code != Code.OUTSIDE_WINDOW
                    and self._last(commit) is not None):
                return Result(None, result.code, self._tell(change, Event.WAITING, result.code))
            return result

    def judged(self, commit: str, verdict: Verdict) -> Result:
        """Act on a final verdict: only level 3 takes a worse change back without asking."""
        if verdict != Verdict.WORSE:
            return Result(self._last(commit))
        if self._app.autonomy != 3 or not self._app.release.enabled:
            return Result(None, Code.ROLLBACK_PROPOSED)
        return self._take_back(commit, Code.WORSE)

    def roll_back(self, commit: str) -> Result:
        """Take a released change back because the owner said so."""
        return self._take_back(commit, Code.ASKED)

    def _release(self, commit: str) -> Result:
        app_id = self._app.id
        change = self._store.get(app_id, commit)
        reason = refused_record(self._app, change, commit)
        if reason == Code.UNKNOWN_CHANGE:
            return Result(None, reason)
        last = self._last(commit)
        # Before anything else: whatever changed in the record since, this must be taken back.
        if last in (Step.DEPLOYED, Step.ROLLING_BACK):
            return self._undo(change, Code.INTERRUPTED)
        if last not in (None, Step.MERGING, Step.MERGED):
            return Result(last)
        if last and self._store.rejected(app_id, commit):
            return self._stop(change, Code.ASKED)
        if last and not self._app.release.enabled:
            return self._stop(change, Code.SWITCHED_OFF)
        if reason:
            return Result(None, reason)
        if any(other != commit for other in self._store.unfinished(app_id)):
            return Result(None, Code.UNFINISHED)
        try:
            self._repository.take(commit)
            files = self._repository.diff(change.base_commit, commit)
            approved = self._store.approved(app_id, commit)
            reason = refusal(self._app, change, commit, files, approved=approved)
            if reason == Code.NOT_APPROVED and self._automatic is not None:
                if self._paused():
                    return Result(None, Code.PAUSED)  # nothing is decided either
                reason = self._automatic.judge(change, files, self._repository.patch(change.base_commit, commit))
            if last and reason == Code.CLOSED_PATH:  # closed since the merge: it would hold up all others
                return self._stop(change, reason)
            if reason:
                return Result(None, reason)
            if self._paused():
                return Result(None, Code.PAUSED)
            if self._closed():
                return Result(None, Code.OUTSIDE_WINDOW)
            if not self._repository.contains(commit, change.base_commit):
                return Result(None, Code.STALE)
            main = self._repository.read_main()
            if main != commit and (main != change.base_commit or last == Step.MERGED):
                # The merge may have been cut off before it was recorded.
                if last == Step.MERGED or self._repository.contains(main, commit):
                    return self._end(change, Step.FAILED, Code.MAIN_MOVED)
                if last:
                    return self._end(change, Step.FAILED, Code.STALE)
                return Result(None, Code.STALE)
            health = self._connector.health()
            if not health.ok:
                return Result(None, Code.PRODUCTION_UNHEALTHY)
            if not self._is_before(health, change):
                if last:
                    return self._end(change, Step.FAILED, Code.PRODUCTION_DIFFERS)
                return Result(None, Code.PRODUCTION_DIFFERS)
            if not approved:
                self._automatic.begin(change)
            if main != commit:
                if last is None:
                    self._record(change, Step.MERGING)
                if not self._merge(change):
                    return self._end(change, Step.FAILED, Code.STALE)
        except GitError as error:
            log.warning("release_git_failed app=%s command=%s", app_id, error)
            return Result(None, Code.REPOSITORY)
        if last != Step.MERGED:
            self._record(change, Step.MERGED)

        if self._store.rejected(app_id, commit):  # the owner said no in the meantime
            return self._stop(change, Code.ASKED)
        if self._paused():  # main has the change already, so `release` tells the owner
            return Result(None, Code.PAUSED)
        # A yes that came in the meantime does as well.
        if not approved and not self._automatic.still_on() and not self._store.approved(app_id, commit):
            return Result(None, Code.NOT_APPROVED)
        self._record(change, Step.DEPLOYED)
        try:
            self._connector.deploy(commit)
        except NotNow:
            health = self._connector.health()
            if not health.ok or not self._is_before(health, change):
                return self._undo(change, Code.DEPLOY_FAILED)  # its word does not fit what runs
            self._record(change, Step.MERGED)  # where it stood before the order
            return Result(None, Code.TRY_LATER)
        except ConnectorError:
            return self._undo(change, Code.DEPLOY_FAILED)
        if self._connector.health() != Health(True, commit):
            return self._undo(change, Code.HEALTH_FAILED)
        told = not approved and self._tell(change, Event.RELEASED, None)
        self._record(change, Step.HEALTHY)
        return Result(Step.HEALTHY, None, told)

    def _stop(self, change: ReadyChange, why: Code) -> Result:
        """End it before the deploy, which is recorded before it is ordered: at most main has to go back."""
        if self._connector.health().version == change.commit:
            return self._undo(change, why)  # something else put it there, such as a job that follows main
        try:
            self._repository.take(change.commit)  # to know the new main
            main = self._repository.read_main()
            if main != change.base_commit and self._repository.contains(main, change.commit):
                if not any(self._repository.same_tree(main, one) for one in (change.commit, change.base_commit)):
                    return self._end(change, Step.FAILED, Code.MAIN_MOVED)
                self._repository.revert(change.base_commit, change.commit, self._clock())
        except GitError as error:
            log.warning("release_git_failed app=%s command=%s", change.app_id, error)
            return Result(None, Code.REPOSITORY)
        return self._end(change, Step.ROLLED_BACK, why)

    def _merge(self, change: ReadyChange) -> bool:
        """Say whether main is at the commit; False: main moved. Raises when it may be tried again."""
        try:
            self._repository.merge(change.base_commit, change.commit)
        except GitError:
            # The answer may have been lost after main had moved.
            main = self._repository.read_main()
            if main == change.base_commit:
                raise
            return main == change.commit
        return True

    def _take_back(self, commit: str, why: Code) -> Result:
        with app_lock(self._locks, self._app.id) as mine:
            if not mine:
                return Result(None, Code.BUSY)
            change = self._store.get(self._app.id, commit)
            last = self._last(commit)
            if refused_record(self._app, change, commit) == Code.UNKNOWN_CHANGE:
                return Result(None, Code.UNKNOWN_CHANGE)
            if last == Step.ROLLING_BACK:
                return self._undo(change, why)
            if last == Step.ROLLED_BACK or (last == Step.FAILED and why != Code.ASKED):
                return Result(last)
            if last not in (Step.HEALTHY, Step.FAILED):
                return Result(None, Code.NOT_RELEASED)
            if why == Code.WORSE and self._closed():
                return Result(None, Code.OUTSIDE_WINDOW)
            blocked = self._blocked(change, why)
            if blocked:
                told = why == Code.WORSE and self._tell(change, Event.ROLLBACK_BLOCKED, blocked)
                return Result(None, blocked, told)
            self._record(change, Step.ROLLING_BACK)
            return self._undo(change, why)

    def _blocked(self, change: ReadyChange, why: Code) -> Code | None:
        """Taking back must not take newer work with it."""
        if self._store.unfinished(self._app.id):
            return Code.UNFINISHED
        try:
            main = self._repository.read_main()
            if main != change.commit:
                self._repository.take(change.commit)  # to know the new main
                # A later change that was taken back left our files; an earlier try left the old ones.
                if not any(self._repository.same_tree(main, one) for one in (change.commit, change.base_commit)):
                    return Code.NEWER_CHANGES
            health = self._connector.health()
            if health.version not in (None, change.commit) and not self._is_before(health, change):
                return Code.NEWER_CHANGES
        except GitError:
            # An order of the owner does not wait for git while this version runs, or a sick one that
            # cannot say its name: the server leaves any other alone. Main then stays as it is, and
            # the owner is told so.
            if why == Code.ASKED and self._connector.health().version in (None, change.commit):
                return None
            return Code.REPOSITORY
        return None

    def _undo(self, change: ReadyChange, why: Code) -> Result:
        try:
            files = self._repository.diff(change.base_commit, change.commit)
        except GitError:
            # A sick version does not wait for git. These were compared with the diff before the merge.
            files = [ChangedFile(path) for path in change.files]
        if has_migration(change, files):
            return self._end(change, Step.FAILED, Code.MIGRATION)
        try:
            try:
                self._connector.rollback(change.commit)
            except ConnectorError:
                self._connector.rollback(change.commit)  # only the answer may have been lost
            health = self._connector.health()
            if not health.ok or not self._is_before(health, change):
                return self._end(change, Step.FAILED, Code.ROLLBACK_FAILED)
        except ConnectorError:
            return self._end(change, Step.FAILED, Code.ROLLBACK_FAILED)
        try:
            self._repository.revert(change.base_commit, change.commit, self._clock())
        except GitError:
            return self._end(change, Step.FAILED, Code.NOT_REVERTED)
        return self._end(change, Step.ROLLED_BACK, why)

    def _is_before(self, health: Health, change: ReadyChange) -> bool:
        """After a rollback main holds a new commit with the old files, so files are compared."""
        if health.version is None or health.version == change.commit:
            return False
        if health.version == change.base_commit:
            return True
        try:
            return self._repository.same_tree(health.version, change.base_commit)
        except GitError:
            return False  # a commit nobody here knows

    def _closed(self) -> bool:
        return self._window is not None and not in_window(self._clock(), self._window)

    def _last(self, commit: str) -> Step | None:
        steps = self._store.steps(self._app.id, commit)
        return steps[-1] if steps else None

    def _record(self, change: ReadyChange, step: Step) -> None:
        self._store.record_step(change.app_id, change.commit, step, self._clock())

    def _end(self, change: ReadyChange, step: Step, code: Code) -> Result:
        # The owner first: cut off between the two, the message comes twice instead of never.
        told = self._tell(change, Event.FAILED if step == Step.FAILED else Event.ROLLED_BACK, code)
        self._record(change, step)
        return Result(step, code, told)

    def _tell(self, change: ReadyChange, event: Event, code: Code | None) -> bool:
        log.warning("release_event app=%s event=%s code=%s", change.app_id, event, code)
        try:
            return self._owner.tell(change.app_id, change.subject, event, code)
        except Exception as error:  # a message must not stop a rollback
            log.warning("owner_not_told code=%s", type(error).__name__)
            return False
