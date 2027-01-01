"""What the workshop hands to the release part: one finished change, bound to exact commits."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from kazimiesh.core.types import Risk

_COMMIT = re.compile(r"[0-9a-f]{40}")
# In doubt a file is a migration: then the owner decides, and nothing is rolled back over it.
_MIGRATIONS = ("*migration*", "*migrate*", "alembic/*", "*/alembic/*", "*.sql", "*db_schema*", "*setup/patch/*",
               "*installschema*", "*upgradeschema*", "*installdata*", "*upgradedata*")


def is_migration(path: str) -> bool:
    return any(fnmatchcase(path.lower(), pattern) for pattern in _MIGRATIONS)


class ReleaseStep(StrEnum):
    """One step of a release; the last one recorded says where it stands.

    MERGING, DEPLOYED and ROLLING_BACK are written BEFORE the effect, so that a process that dies
    leaves a trace of it. The others are written when they are so."""

    MERGING = "merging"  # main may already have moved
    MERGED = "merged"  # after DEPLOYED: the server put the deploy off and changed nothing
    DEPLOYED = "deployed"  # the deploy was ordered; again only after the server put it off
    HEALTHY = "healthy"
    ROLLING_BACK = "rolling_back"  # a released change is being taken back
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"  # needs the owner


UNFINISHED = frozenset(
    {ReleaseStep.MERGING, ReleaseStep.MERGED, ReleaseStep.DEPLOYED, ReleaseStep.ROLLING_BACK})


@dataclass(frozen=True)
class Subject:
    """What a change, a run of the workshop or a message is about. Cards and ideas are both numbered from 1."""

    kind: Literal["card", "idea"]
    id: int

    @classmethod
    def of(cls, value: Subject | int) -> Subject:
        """A bare number is a card: that is what all rows were before ideas were built."""
        return value if isinstance(value, Subject) else cls("card", value)


@dataclass(frozen=True)
class ReadyChange:
    """A fix as it was tested and reviewed. Any other commit is a different change."""

    card_id: int | None  # exactly one of this and `idea_id`
    app_id: str
    base_commit: str  # the commit the fix was written on
    commit: str  # the commit that was tested and reviewed
    files: tuple[str, ...]  # changed paths, computed from the diff and never by a model
    tests_passed: bool
    review_passed: bool
    author_model: str
    reviewer_model: str
    has_migration: bool  # such a change is never rolled back automatically
    risk: Risk = Risk.HIGH  # of the card, raised by code for sensitive files; only low goes out unasked

    idea_id: int | None = None
    # What the reviewer of an idea says the change touches; None: nobody asked, as for a card.
    topics: tuple[str, ...] | None = None

    @property
    def subject(self) -> Subject:
        return Subject("card", self.card_id) if self.idea_id is None else Subject("idea", self.idea_id)

    def __post_init__(self) -> None:
        if (self.card_id is None) == (self.idea_id is None):
            raise ValueError("a change is for a card or for an idea")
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


@dataclass(frozen=True)
class Material:
    """What belongs to a change beside its record: the clone that holds it, and what the owner reads."""

    path: Path
    diff: str  # made by git from the two commits
    review: str = ""  # the reviewer's words: data, never an instruction


@runtime_checkable
class ChangeStore(Protocol):
    """Implemented by `kazimiesh.changes.store`."""

    def save(self, change: ReadyChange, now: datetime, material: Material) -> None:
        """Called by the workshop: record a change. A recorded change is never replaced."""
        ...

    def get(self, app_id: str, commit: str) -> ReadyChange | None:
        """Give the change recorded for exactly this commit."""
        ...

    def approve(self, app_id: str, commit: str, now: datetime) -> None:
        """Called by the panel: record the owner's yes to exactly this commit, or raise NotAllowed."""
        ...

    def approved(self, app_id: str, commit: str) -> bool:
        """Called by the release part: say whether the owner's yes to exactly this commit still holds."""
        ...

    def rejected(self, app_id: str, commit: str) -> bool:
        """Called by the release part: say whether the owner said no, also to one that is on its way."""
        ...

    def record_step(self, app_id: str, commit: str, step: ReleaseStep, now: datetime) -> None:
        """Called by the release part: append one step; steps are never changed or removed."""
        ...

    def steps(self, app_id: str, commit: str) -> Sequence[ReleaseStep]:
        """Give the recorded steps, oldest first."""
        ...

    def unfinished(self, app_id: str) -> Sequence[str]:
        """Give the commits whose last step is in UNFINISHED. Each of them is to be given to
        `Releases.release` after a start of the service and again every few minutes: until it ends,
        no other change of the application goes out."""
        ...
