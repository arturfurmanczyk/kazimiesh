"""One release from the merge to the check, and back. It may be cut off anywhere and called again.

What the recorded steps mean:
- MERGED: main is at the commit; nothing was deployed.
- DEPLOYED: the deploy was ordered. Written BEFORE the order, so it is never given twice. When this
  is the last step after a restart, nobody knows how the check went, so the version is taken back.
- HEALTHY, ROLLED_BACK, FAILED: written when it is so. Only HEALTHY can be followed by another step.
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

from platnerz.core.changes import ChangeStore, ReadyChange, ReleaseStep
from platnerz.core.settings import AppSettings
from platnerz.core.types import Verdict
from platnerz.release.connector import ConnectorError, Health
from platnerz.release.gate import ChangedFile, Code, has_migration, refusal, refused_record
from platnerz.release.repository import GitError
from platnerz.release.window import Window, in_window

log = logging.getLogger(__name__)


class ReleaseStore(ChangeStore, Protocol):
    def unfinished(self, app_id: str) -> Sequence[str]:
        """Give the commits whose last step is MERGED or DEPLOYED. After a start of the service each
        of them is to be given to `Releases.release` again."""
        ...


class Repository(Protocol):
    def take(self, commit: str) -> None: ...
    def read_main(self) -> str: ...
    def contains(self, commit: str, ancestor: str) -> bool: ...
    def same_tree(self, one: str, other: str) -> bool: ...
    def diff(self, base: str, commit: str) -> Sequence[ChangedFile]: ...
    def merge(self, base: str, commit: str) -> None: ...
    def revert(self, base: str, commit: str, now: datetime) -> None: ...


class Connector(Protocol):
    def deploy(self, commit: str) -> None: ...
    def health(self) -> Health: ...
    def rollback(self, commit: str) -> None: ...


class Event(StrEnum):
    RELEASED = "released"  # on level 3, where nobody was asked
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"
    ROLLBACK_BLOCKED = "rollback_blocked"  # worse, but it could not be taken back


class Owner(Protocol):
    def tell(self, app_id: str, card_id: int, event: Event, code: Code | None) -> bool:
        """Say whether the message was taken. It may come twice after a restart."""
        ...


@dataclass(frozen=True)
class Result:
    step: ReleaseStep | None  # where the release ended; None: this call changed nothing
    code: Code | None = None
    told: bool = False  # whether the owner got the message, if there was one

    @property
    def back_to_workshop(self) -> bool:
        return self.code in (Code.STALE, Code.FILES_DIFFER)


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
    def __init__(self, app: AppSettings, *, store: ReleaseStore, repository: Repository, connector: Connector,
                 owner: Owner, locks: Path, clock: Callable[[], datetime], window: Window | None = None) -> None:
        self._app = app
        self._store = store
        self._repository = repository
        self._connector = connector
        self._owner = owner
        self._locks = locks
        self._clock = clock
        self._window = window

    def release(self, commit: str) -> Result:
        """Release this commit, or finish what was cut off."""
        with app_lock(self._locks, self._app.id) as mine:
            return self._release(commit) if mine else Result(None, Code.BUSY)

    def judged(self, commit: str, verdict: Verdict) -> Result:
        """Act on a final verdict: only level 3 takes a worse change back without asking."""
        if verdict != Verdict.WORSE:
            return Result(self._last(commit))
        if self._app.autonomy != 3:
            return Result(None, Code.ROLLBACK_PROPOSED)
        return self._take_back(commit, Code.WORSE)

    def roll_back(self, commit: str) -> Result:
        """Take a released change back because the owner said so."""
        return self._take_back(commit, Code.ASKED)

    def _release(self, commit: str) -> Result:
        app_id = self._app.id
        change = self._store.get(app_id, commit)
        reason = refused_record(self._app, change, commit)
        if reason:
            return Result(None, reason)
        last = self._last(commit)
        if last == ReleaseStep.DEPLOYED:
            return self._undo(change, Code.INTERRUPTED)
        if last not in (None, ReleaseStep.MERGED):
            return Result(last)
        if any(other != commit for other in self._store.unfinished(app_id)):
            return Result(None, Code.UNFINISHED)
        try:
            self._repository.take(commit)
            files = self._repository.diff(change.base_commit, commit)
            reason = refusal(self._app, change, commit, files, approved=self._store.approved(app_id, commit))
            if reason:
                return Result(None, reason)
            if self._closed():
                return Result(None, Code.OUTSIDE_WINDOW)
            if not self._repository.contains(commit, change.base_commit):
                return Result(None, Code.STALE)
            main = self._repository.read_main()
            if main not in (change.base_commit, commit) or (last and main != commit):
                # The merge may have been cut off before it was recorded.
                if last or self._repository.contains(main, commit):
                    return self._end(change, ReleaseStep.FAILED, Code.MAIN_MOVED)
                return Result(None, Code.STALE)
            health = self._connector.health()
            if not health.ok:
                return Result(None, Code.PRODUCTION_UNHEALTHY)
            if not self._is_before(health, change):
                if last:
                    return self._end(change, ReleaseStep.FAILED, Code.PRODUCTION_DIFFERS)
                return Result(None, Code.PRODUCTION_DIFFERS)
            if main != commit:
                reason = self._merge(change)
                if reason:
                    return Result(None, reason)
        except GitError as error:
            log.warning("release_git_failed app=%s command=%s", app_id, error)
            return Result(None, Code.REPOSITORY)
        if last is None:
            self._record(change, ReleaseStep.MERGED)

        self._record(change, ReleaseStep.DEPLOYED)
        try:
            self._connector.deploy(commit)
        except ConnectorError:
            return self._undo(change, Code.DEPLOY_FAILED)
        if self._connector.health() != Health(True, commit):
            return self._undo(change, Code.HEALTH_FAILED)
        self._record(change, ReleaseStep.HEALTHY)
        told = self._app.autonomy == 3 and self._tell(change, Event.RELEASED, None)
        return Result(ReleaseStep.HEALTHY, None, told)

    def _merge(self, change: ReadyChange) -> Code | None:
        try:
            self._repository.merge(change.base_commit, change.commit)
        except GitError:
            # The answer may have been lost after main had moved.
            main = self._repository.read_main()
            if main != change.commit:
                return Code.REPOSITORY if main == change.base_commit else Code.STALE
        return None

    def _take_back(self, commit: str, why: Code) -> Result:
        with app_lock(self._locks, self._app.id) as mine:
            if not mine:
                return Result(None, Code.BUSY)
            change = self._store.get(self._app.id, commit)
            last = self._last(commit)
            if refused_record(self._app, change, commit) == Code.UNKNOWN_CHANGE:
                return Result(None, Code.UNKNOWN_CHANGE)
            if last in (ReleaseStep.ROLLED_BACK, ReleaseStep.FAILED):
                return Result(last)
            if last != ReleaseStep.HEALTHY:
                return Result(None, Code.NOT_RELEASED)
            if why == Code.WORSE and self._closed():
                return Result(None, Code.OUTSIDE_WINDOW)
            blocked = self._blocked(change)
            if blocked:
                told = why == Code.WORSE and self._tell(change, Event.ROLLBACK_BLOCKED, blocked)
                return Result(None, blocked, told)
            return self._undo(change, why)

    def _blocked(self, change: ReadyChange) -> Code | None:
        """Taking back must not take newer work with it."""
        if self._store.unfinished(self._app.id):
            return Code.UNFINISHED
        try:
            main = self._repository.read_main()
            # The same files as before: an earlier try was cut off after main had been put back.
            if main != change.commit and not self._repository.same_tree(main, change.base_commit):
                return Code.NEWER_CHANGES
            health = self._connector.health()
            if health.version not in (None, change.commit) and not self._is_before(health, change):
                return Code.NEWER_CHANGES
        except GitError:
            return Code.REPOSITORY
        return None

    def _undo(self, change: ReadyChange, why: Code) -> Result:
        try:
            if has_migration(change, self._repository.diff(change.base_commit, change.commit)):
                return self._end(change, ReleaseStep.FAILED, Code.MIGRATION)
        except GitError:
            return self._end(change, ReleaseStep.FAILED, Code.REPOSITORY)
        try:
            self._connector.rollback(change.commit)
            health = self._connector.health()
            if not health.ok or not self._is_before(health, change):
                return self._end(change, ReleaseStep.FAILED, Code.ROLLBACK_FAILED)
        except ConnectorError:
            return self._end(change, ReleaseStep.FAILED, Code.ROLLBACK_FAILED)
        try:
            self._repository.revert(change.base_commit, change.commit, self._clock())
        except GitError:
            return self._end(change, ReleaseStep.FAILED, Code.NOT_REVERTED)
        return self._end(change, ReleaseStep.ROLLED_BACK, why)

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

    def _last(self, commit: str) -> ReleaseStep | None:
        steps = self._store.steps(self._app.id, commit)
        return steps[-1] if steps else None

    def _record(self, change: ReadyChange, step: ReleaseStep) -> None:
        self._store.record_step(change.app_id, change.commit, step, self._clock())

    def _end(self, change: ReadyChange, step: ReleaseStep, code: Code) -> Result:
        # The owner first: cut off between the two, the message comes twice instead of never.
        told = self._tell(change, Event.FAILED if step == ReleaseStep.FAILED else Event.ROLLED_BACK, code)
        self._record(change, step)
        return Result(step, code, told)

    def _tell(self, change: ReadyChange, event: Event, code: Code | None) -> bool:
        log.warning("release_event app=%s event=%s code=%s", change.app_id, event, code)
        try:
            return self._owner.tell(change.app_id, change.card_id, event, code)
        except Exception as error:  # a message must not stop a rollback
            log.warning("owner_not_told code=%s", type(error).__name__)
            return False
