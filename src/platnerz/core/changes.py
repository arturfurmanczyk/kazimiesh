"""What the workshop hands to the release part: one finished change, bound to exact commits."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

_COMMIT = re.compile(r"[0-9a-f]{40}")


class ReleaseStep(StrEnum):
    """One step of a release; the last one recorded says where it stands."""

    MERGED = "merged"
    DEPLOYED = "deployed"
    HEALTHY = "healthy"
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"  # needs the owner


@dataclass(frozen=True)
class ReadyChange:
    """A fix as it was tested and reviewed. Any other commit is a different change."""

    card_id: int
    app_id: str
    base_commit: str  # the commit the fix was written on
    commit: str  # the commit that was tested and reviewed
    files: tuple[str, ...]  # changed paths, computed from the diff and never by a model
    tests_passed: bool
    review_passed: bool
    author_model: str
    reviewer_model: str
    has_migration: bool  # such a change is never rolled back automatically

    def __post_init__(self) -> None:
        for commit in (self.base_commit, self.commit):
            if not _COMMIT.fullmatch(commit):
                raise ValueError("a change needs full commit ids")
        if self.base_commit == self.commit or not self.files:
            raise ValueError("a change needs a new commit and changed files")
        if self.author_model == self.reviewer_model:
            raise ValueError("the reviewer must be another model than the author")

    @property
    def releasable(self) -> bool:
        return self.tests_passed and self.review_passed


@runtime_checkable
class ChangeStore(Protocol):
    """Written by S9; S7 and S8 use a stand-in in their tests."""

    def save(self, change: ReadyChange, now: datetime) -> None:
        """Called by S7: record a finished change, whether or not it is releasable."""
        ...

    def get(self, app_id: str, commit: str) -> ReadyChange | None:
        """Called by S8 and S9: give the change recorded for exactly this commit."""
        ...

    def approve(self, app_id: str, commit: str, now: datetime) -> None:
        """Called by S9: record the owner's yes to exactly this commit."""
        ...

    def approved(self, app_id: str, commit: str) -> bool:
        """Called by S8: say whether the owner approved exactly this commit."""
        ...

    def record_step(self, app_id: str, commit: str, step: ReleaseStep, now: datetime) -> None:
        """Called by S8: append one step; steps are never changed or removed."""
        ...

    def steps(self, app_id: str, commit: str) -> Sequence[ReleaseStep]:
        """Called by S8 and S9: give the recorded steps, oldest first."""
        ...
