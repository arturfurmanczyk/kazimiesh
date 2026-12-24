"""Whether a change may go out, decided from the real diff and never by a model."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase

from platnerz.core.changes import ReadyChange
from platnerz.core.settings import AppSettings, is_sensitive
from platnerz.core.types import Risk
from platnerz.diagnosis.risk import is_test

# In doubt a file is a migration: then the owner decides, and nothing is rolled back over it.
_MIGRATIONS = ("*migration*", "*migrate*", "alembic/*", "*/alembic/*", "*.sql", "*db_schema*", "*setup/patch/*",
               "*installschema*", "*upgradeschema*", "*installdata*", "*upgradedata*")


class Code(StrEnum):
    """Why something was refused, failed or was taken back."""

    # Nothing was changed.
    BUSY = "busy"  # another release of this application is under way
    UNKNOWN_CHANGE = "unknown_change"
    NOT_RELEASABLE = "not_releasable"
    FILES_DIFFER = "files_differ"  # the diff is not the recorded one
    NOT_APPROVED = "not_approved"
    UNFINISHED = "unfinished"  # an earlier release was cut off; finish it first
    OUTSIDE_WINDOW = "outside_window"
    STALE = "stale"  # main is no longer where the fix was written
    REPOSITORY = "repository"
    PRODUCTION_UNHEALTHY = "production_unhealthy"
    PRODUCTION_DIFFERS = "production_differs"  # not the version the fix was written on
    NOT_RELEASED = "not_released"
    NEWER_CHANGES = "newer_changes"  # taking this one back would take them back too
    ROLLBACK_PROPOSED = "rollback_proposed"
    # Why a version was taken back.
    DEPLOY_FAILED = "deploy_failed"
    HEALTH_FAILED = "health_failed"
    INTERRUPTED = "interrupted"
    WORSE = "worse"
    ASKED = "asked"
    # Why the owner is needed.
    MIGRATION = "migration"
    ROLLBACK_FAILED = "rollback_failed"
    NOT_REVERTED = "not_reverted"  # production is as before, but main still has the change
    MAIN_MOVED = "main_moved"


@dataclass(frozen=True)
class ChangedFile:
    path: str
    added: bool = False
    special: bool = False  # a link or a module: its path does not say what it changes


def refusal(
    app: AppSettings, change: ReadyChange | None, commit: str, files: Sequence[ChangedFile], *, approved: bool
) -> Code | None:
    """`files` come from the diff between the two commits of the change."""
    reason = refused_record(app, change, commit)
    if reason:
        return reason
    if len(change.files) != len(files) or set(change.files) != {file.path for file in files}:
        return Code.FILES_DIFFER
    if approved or (app.autonomy == 3 and change.risk == Risk.LOW and not has_migration(change, files)
                    and not any(_needs_owner(app, file) for file in files)):
        return None
    return Code.NOT_APPROVED


def refused_record(app: AppSettings, change: ReadyChange | None, commit: str) -> Code | None:
    if change is None or change.app_id != app.id or change.commit != commit:
        return Code.UNKNOWN_CHANGE
    return None if change.releasable else Code.NOT_RELEASABLE


def has_migration(change: ReadyChange, files: Sequence[ChangedFile]) -> bool:
    """The record of the workshop can only add a migration, never hide one."""
    return change.has_migration or any(
        fnmatchcase(file.path.lower(), pattern) for file in files for pattern in _MIGRATIONS)


def _needs_owner(app: AppSettings, file: ChangedFile) -> bool:
    return (file.special or file.path == ".gitmodules"
            or not file.path.isascii()  # such a letter may look like one of a sensitive name
            or is_sensitive(file.path, app)
            or (is_test(file.path) and not file.added))
