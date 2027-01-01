"""The rows that version 2 of the export adds: what visitors did and what was checked, as sums only.

No row says who did something: each has at most one split, the kind of device.
"""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class ObservationKind(StrEnum):
    STEP_COUNT = "step_count"
    ACTION_COUNT = "action_count"
    CHECK_RESULT = "check_result"
    METRIC = "metric"
    FEEDBACK_COUNT = "feedback_count"


DEVICES = ("phone", "computer", "other")


@dataclass(frozen=True)
class Observation:
    """One row; a field that its kind does not have is None."""

    kind: ObservationKind
    day: date
    name: str  # a path, an action, a check, a metric or a kind of feedback
    hour: int | None = None
    step: str | None = None
    area: str | None = None
    device: str | None = None
    outcome: str | None = None  # "ok" or a code
    count: int | None = None
    succeeded: int | None = None
    value: float | None = None
    duration_ms: float | None = None


# The field of each kind that carries the name.
NAME_FIELD = {
    ObservationKind.STEP_COUNT: "path",
    ObservationKind.ACTION_COUNT: "action",
    ObservationKind.CHECK_RESULT: "check",
    ObservationKind.METRIC: "metric",
    ObservationKind.FEEDBACK_COUNT: "feedback",
}
# What else each kind has: what must be there, and what may.
FIELDS = {
    ObservationKind.STEP_COUNT: (("step", "device", "count"), ()),
    ObservationKind.ACTION_COUNT: (("device", "count", "succeeded"), ()),
    ObservationKind.CHECK_RESULT: (("hour", "step", "outcome"), ("duration_ms",)),
    ObservationKind.METRIC: (("device", "value"), ("area",)),
    ObservationKind.FEEDBACK_COUNT: (("count",), ()),
}
