"""Stand-in: `core.changes.ReleaseStep` with the two steps that it still needs."""

from __future__ import annotations

from enum import StrEnum


class Step(StrEnum):
    """MERGING, DEPLOYED and ROLLING_BACK are written BEFORE the effect, so that a process that
    dies leaves a trace of it. The others are written when they are so."""

    MERGING = "merging"  # new: main may already have moved
    MERGED = "merged"
    DEPLOYED = "deployed"  # the deploy was ordered; it is never ordered twice
    HEALTHY = "healthy"
    ROLLING_BACK = "rolling_back"  # new: a released change is being taken back
    ROLLED_BACK = "rolled_back"
    FAILED = "failed"


UNFINISHED = frozenset({Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.ROLLING_BACK})
