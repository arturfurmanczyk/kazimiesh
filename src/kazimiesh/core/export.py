"""The export format, versions 1 and 2: JSON Lines, one header line and then one line per row.

The data comes from outside, so no message and no result ever repeats refused content.
"""

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timezone

from kazimiesh.core.observations import DEVICES, FIELDS, NAME_FIELD, Observation, ObservationKind

SCHEMA = "kazimiesh.signals/1"
SCHEMA_2 = "kazimiesh.signals/2"  # all of version 1, and observations
MAX_ROWS = 200_000
MAX_DAYS = 92
MAX_LINE = 8192  # characters; the longest row of allowed values is far shorter

_MAX_COUNT = 2**63 - 1  # the largest integer SQLite can store
_TEXT = re.compile(r"[A-Za-z0-9_.:/\\\-]+")
_VERSION = re.compile(r"[A-Za-z0-9_.+\-]{1,64}")
_LONG_NUMBER = re.compile(r"[0-9]{7}")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UTC_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)")
_LINE_SUFFIX = re.compile(r":[0-9]+\Z")
_LEVELS = ("critical", "error", "warning")

_HEADER_REQUIRED = ("service.name", "deployment.environment.name", "generated_at", "first_day", "last_day")
_HEADER_FIELDS = {"schema", "service.version", *_HEADER_REQUIRED}
_ROW_FIELDS = {
    "daily_count": {"kind", "day", "hour", "operation", "channel", "error.type", "count",
                    "avg_duration_ms", "distinct_items"},
    "error_count": {"kind", "day", "hour", "level", "error.type", "module", "code.location",
                    "channel", "count"},
}


class ExportError(ValueError):
    """The whole export is refused; str() is a reason code."""


@dataclass(frozen=True)
class ExportHeader:
    service_name: str
    service_version: str | None
    environment: str
    generated_at: datetime  # aware, UTC
    first_day: date
    last_day: date


@dataclass(frozen=True)
class DailyCount:
    day: date
    hour: int | None
    operation: str
    channel: str | None
    error_type: str | None  # None: the calls succeeded
    count: int
    avg_duration_ms: float | None
    distinct_items: int | None


@dataclass(frozen=True)
class ErrorCount:
    day: date
    hour: int | None
    level: str | None  # critical | error | warning
    error_type: str | None
    module: str | None
    code_location: str | None
    channel: str | None
    count: int


@dataclass(frozen=True)
class Rejected:
    line: int  # 1 is the header
    reason: str
    observation: bool = False  # a row of a kind that only version 2 has


@dataclass(frozen=True)
class Export:
    header: ExportHeader
    rows: tuple[DailyCount | ErrorCount, ...]
    rejected: tuple[Rejected, ...]
    observations: tuple[Observation, ...] = ()
    observes: bool = False  # version 2: without it, no observation says that there was no use


class _Refused(ValueError):
    """A row is refused; str() is a reason code."""


def parse_export(text: str) -> Export:
    numbered = _lines(text)
    header_number, header_line = next(numbered, (None, ""))
    if header_number is None:
        raise ExportError("empty")
    if header_number != 1:
        raise ExportError("bad_header")
    header, observes = _header(header_line)

    rows: list[DailyCount | ErrorCount] = []
    observations: list[Observation] = []
    rejected: list[Rejected] = []
    hours_by_key: dict[tuple, set[int | None]] = {}
    observed: set[tuple] = set()
    row_lines = observation_lines = 0
    # One line at a time, so that a huge export is given up before it fills the memory.
    for number, line in numbered:
        values, refusal = None, None
        try:
            values = _read(line)
        except _Refused as refused:
            refusal = str(refused)
        kind = None if values is None else values.get("kind")
        observation = observes and isinstance(kind, str) and kind in FIELDS
        if observation:
            # Counted apart, so that observations never cost the rows of the errors. What is
            # beyond the bound is not read: so many are not kept anyway.
            observation_lines += 1
            if observation_lines > MAX_ROWS:
                if observation_lines == MAX_ROWS + 1:
                    # Noted once: days saved without the rest would read as days without use.
                    rejected.append(Rejected(number, "not_read", True))
                continue
        else:
            row_lines += 1
            if row_lines > MAX_ROWS:
                raise ExportError("too_many_rows")
        try:
            if refusal:
                raise _Refused(refusal)
            if observation:
                found = _observation(values, header)
                key = (found.kind, found.day, found.hour, found.name, found.step, found.area, found.device,
                       found.outcome)
                if key in observed:
                    raise _Refused("duplicate")
                observed.add(key)
                observations.append(found)
                continue
            row = _row(values, header)
            key = _key(row)
            hours = hours_by_key.setdefault(key, set())
            if row.hour in hours:
                raise _Refused("duplicate")
            if hours and (row.hour is None) != (None in hours):
                raise _Refused("mixed_hours")
        except _Refused as refused:
            rejected.append(Rejected(number, str(refused), observation))
        else:
            hours.add(row.hour)
            rows.append(row)
    return Export(header, tuple(rows), tuple(rejected), tuple(observations), observes)


def _lines(text: str) -> Iterator[tuple[int, str]]:
    """Give the lines that are not blank, with their numbers."""
    # Only "\n" ends a line: str.splitlines() would also split inside a JSON string.
    start, number = 0, 1
    while start < len(text):
        end = text.find("\n", start)
        end = len(text) if end < 0 else end
        line = text[start:end]
        if line.strip():
            yield number, line
        start, number = end + 1, number + 1


def _object(line: str) -> dict | None:
    # Returns None instead of raising, so no exception that holds the line is kept.
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _header(line: str) -> tuple[ExportHeader, bool]:
    values = None if len(line) > MAX_LINE else _object(line)
    if values is None:
        raise ExportError("bad_header")
    if values.get("schema") not in (SCHEMA, SCHEMA_2):
        raise ExportError("wrong_schema")
    if not values.keys() <= _HEADER_FIELDS or any(values.get(name) is None for name in _HEADER_REQUIRED):
        raise ExportError("bad_header")
    try:
        service_name = _text(values["service.name"])
        service_version = _version(values.get("service.version"))
        environment = _text(values["deployment.environment.name"])
        first_day = _day(values["first_day"])
        last_day = _day(values["last_day"])
        generated_at = _utc_time(values["generated_at"])
    except _Refused:
        generated_at = None
    if generated_at is None:
        raise ExportError("bad_header")
    if not 0 <= (last_day - first_day).days < MAX_DAYS or last_day >= generated_at.date():
        raise ExportError("bad_period")
    header = ExportHeader(service_name, service_version, environment, generated_at, first_day, last_day)
    return header, values["schema"] == SCHEMA_2


def _read(line: str) -> dict:
    if len(line) > MAX_LINE:
        raise _Refused("line_too_long")
    values = _object(line)
    if values is None:
        raise _Refused("not_json")
    return values


def _row(values: dict, header: ExportHeader) -> DailyCount | ErrorCount:
    """The checks run in the order of the reason codes; the first failure wins."""
    kind = values.get("kind")
    if not isinstance(kind, str) or kind not in _ROW_FIELDS:
        raise _Refused("unknown_kind")
    if not values.keys() <= _ROW_FIELDS[kind]:
        raise _Refused("unknown_field")

    if kind == "daily_count":
        complete = "error.type" in values and all(
            values.get(name) is not None for name in ("day", "operation", "count"))
    else:
        complete = all(values.get(name) is not None for name in ("day", "count")) and any(
            values.get(name) is not None for name in ("error.type", "module", "code.location", "level"))
    if not complete:
        raise _Refused("missing_field")

    day = _day(values["day"])
    hour = values.get("hour")
    if hour is not None:
        hour = _integer(hour, 0, 23)
    count = _integer(values["count"], 1, _MAX_COUNT)
    channel = _optional_text(values.get("channel"))
    error_type = _optional_text(values.get("error.type"), 200)

    if kind == "daily_count":
        distinct_items = values.get("distinct_items")
        if distinct_items is not None:
            if hour is not None:
                raise _Refused("bad_value")
            distinct_items = _integer(distinct_items, 1, count)
        row = DailyCount(day, hour, _text(values["operation"]), channel, error_type, count,
                         _number(values.get("avg_duration_ms")), distinct_items)
    else:
        level = values.get("level")
        if level is not None and level not in _LEVELS:
            raise _Refused("bad_value")
        row = ErrorCount(day, hour, level, error_type, _optional_text(values.get("module"), 200),
                         _code_location(values.get("code.location")), channel, count)

    if not header.first_day <= day <= header.last_day:
        raise _Refused("outside_period")
    return row


def _observation(values: dict, header: ExportHeader) -> Observation:
    """As _row, for the kinds of version 2."""
    kind = ObservationKind(values["kind"])
    required, optional = FIELDS[kind]
    required = ("day", NAME_FIELD[kind], *required)
    if not values.keys() <= {"kind", *required, *optional}:
        raise _Refused("unknown_field")
    if any(values.get(name) is None for name in required):
        raise _Refused("missing_field")

    day = _day(values["day"])
    hour = None if values.get("hour") is None else _integer(values["hour"], 0, 23)
    count = None if values.get("count") is None else _integer(values["count"], 1, _MAX_COUNT)
    succeeded = None if values.get("succeeded") is None else _integer(values["succeeded"], 0, count)
    device = values.get("device")
    if device is not None and device not in DEVICES:
        raise _Refused("bad_value")
    found = Observation(
        kind, day, _text(values[NAME_FIELD[kind]]), hour, _optional_text(values.get("step")),
        _optional_text(values.get("area")), device, _optional_text(values.get("outcome")), count, succeeded,
        _number(values.get("value")), _number(values.get("duration_ms")),
    )
    if not header.first_day <= day <= header.last_day:
        raise _Refused("outside_period")
    return found


def _key(row: DailyCount | ErrorCount) -> tuple:
    """Every field except hour and the measured values."""
    if isinstance(row, DailyCount):
        return ("daily_count", row.day, row.operation, row.channel, row.error_type)
    return ("error_count", row.day, row.level, row.error_type, row.module, row.code_location, row.channel)


def _version(value: object) -> str | None:
    """A version may be a date or a build number, so long numbers are allowed here."""
    if value is None:
        return None
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise _Refused("bad_value")
    return value


def _text(value: object, limit: int = 64) -> str:
    if (not isinstance(value, str) or len(value) > limit
            or not _TEXT.fullmatch(value) or _LONG_NUMBER.search(value)):
        raise _Refused("bad_value")
    return value


def _optional_text(value: object, limit: int = 64) -> str | None:
    return None if value is None else _text(value, limit)


def _code_location(value: object) -> str | None:
    """A relative path with an optional ":line"."""
    if value is None:
        return None
    text = _text(value, 200)
    path = _LINE_SUFFIX.sub("", text)
    # Any other colon would be a drive letter or a URL scheme.
    if not path or path.startswith(("/", "\\")) or ":" in path or ".." in re.split(r"[/\\]", path):
        raise _Refused("bad_value")
    return text


def _integer(value: object, lowest: int, highest: int) -> int:
    if type(value) is not int or not lowest <= value <= highest:
        raise _Refused("bad_value")
    return value


def _number(value: object) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        raise _Refused("bad_value")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or number < 0:
        raise _Refused("bad_value")
    return number


def _day(value: object) -> date:
    # The pattern first: date.fromisoformat also accepts "20260110" and week dates.
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise _Refused("bad_value")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise _Refused("bad_value") from None


def _utc_time(value: object) -> datetime:
    if not isinstance(value, str) or not _UTC_TIME.fullmatch(value):
        raise _Refused("bad_value")
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except ValueError:
        raise _Refused("bad_value") from None
