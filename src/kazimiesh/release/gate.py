"""Whether a change may go out, decided from the real diff and never by a model."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from kazimiesh.core.changes import ReadyChange, is_migration
from kazimiesh.core.settings import AppSettings, is_closed, is_sensitive
from kazimiesh.diagnosis.code import Hiding, is_secret_name
from kazimiesh.diagnosis.risk import is_test


class Code(StrEnum):
    """Why something was refused, failed or was taken back."""

    # Nothing was changed.
    BUSY = "busy"  # another release of this application is under way
    UNKNOWN_CHANGE = "unknown_change"
    OWN_CODE = "own_code"  # Kazimiesh does not release itself
    NOT_RELEASABLE = "not_releasable"
    FILES_DIFFER = "files_differ"  # the diff is not the recorded one
    CLOSED_PATH = "closed_path"  # the settings let no change to one of the files out
    NOT_APPROVED = "not_approved"
    UNFINISHED = "unfinished"  # an earlier release was cut off; finish it first
    OUTSIDE_WINDOW = "outside_window"
    PAUSED = "paused"  # the owner paused the application
    STALE = "stale"  # main is no longer where the fix was written
    REPOSITORY = "repository"
    PRODUCTION_UNHEALTHY = "production_unhealthy"
    PRODUCTION_DIFFERS = "production_differs"  # not the version the fix was written on
    TRY_LATER = "try_later"  # the server put the deploy off
    NOT_RELEASED = "not_released"
    NEWER_CHANGES = "newer_changes"  # taking this one back would take them back too
    ROLLBACK_PROPOSED = "rollback_proposed"
    # Why a version was taken back.
    DEPLOY_FAILED = "deploy_failed"
    HEALTH_FAILED = "health_failed"
    INTERRUPTED = "interrupted"
    WORSE = "worse"
    ASKED = "asked"
    SWITCHED_OFF = "switched_off"  # releases were, before this one was deployed
    # Why the owner is needed.
    MIGRATION = "migration"
    ROLLBACK_FAILED = "rollback_failed"
    NOT_REVERTED = "not_reverted"  # production is as before, but main still has the change
    MAIN_MOVED = "main_moved"


@dataclass(frozen=True)
class ChangedFile:
    path: str
    added: bool = False
    # A link, a module, or a file that was removed or got other rights: its path does not say all.
    special: bool = False


def refusal(
    app: AppSettings, change: ReadyChange | None, commit: str, files: Sequence[ChangedFile], *, approved: bool
) -> Code | None:
    """`files` come from the diff between the two commits of the change.

    Without the owner's yes only `Automatic` in `flow.py` may still let it go."""
    reason = refused_record(app, change, commit)
    if reason:
        return reason
    if len(change.files) != len(files) or set(change.files) != {file.path for file in files}:
        return Code.FILES_DIFFER
    if any(is_closed(file.path, app) for file in files):
        return Code.CLOSED_PATH
    return None if approved else Code.NOT_APPROVED


def refused_record(app: AppSettings, change: ReadyChange | None, commit: str) -> Code | None:
    if change is None or change.app_id != app.id or change.commit != commit:
        return Code.UNKNOWN_CHANGE
    if app.own:
        return Code.OWN_CODE
    return None if change.releasable else Code.NOT_RELEASABLE


def has_migration(change: ReadyChange, files: Sequence[ChangedFile]) -> bool:
    """The record of the workshop can only add a migration, never hide one."""
    return change.has_migration or any(is_migration(file.path) for file in files)


def needs_owner(app: AppSettings, file: ChangedFile) -> bool:
    return (file.special or file.path == ".gitmodules"
            or not file.path.isascii()  # such a letter may look like one of a sensitive name
            or is_sensitive(file.path, app) or is_secret_name(file.path)
            or Hiding.of(app).hides(file.path.split("/"))
            or (is_test(file.path) and not file.added))
