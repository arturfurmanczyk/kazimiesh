"""Exports of an invented application, day by day, for the demo and the tests of the whole loop."""

import json
from collections.abc import Callable, Iterable
from datetime import date, timedelta

from kazimiesh.core.export import SCHEMA, SCHEMA_2


def export(
    today: date,
    days: int,
    rows_of: Callable[[date], Iterable[dict]],
    *,
    version: str = "1.4.0",
    service: str = "demo-shop",
    observes: bool = False,
) -> str:
    """Return the export of the `days` full days before today. `rows_of` gives the rows of a day.

    `observes`: version 2 of the format, which also counts what visitors did."""
    first = today - timedelta(days=days)
    lines = [
        {
            "schema": SCHEMA_2 if observes else SCHEMA,
            "service.name": service,
            "service.version": version,
            "deployment.environment.name": "production",
            "generated_at": f"{today.isoformat()}T02:00:00Z",
            "first_day": first.isoformat(),
            "last_day": (today - timedelta(days=1)).isoformat(),
        }
    ]
    for index in range(days):
        lines += rows_of(first + timedelta(days=index))
    return "".join(json.dumps(line) + "\n" for line in lines)


def calls(day: date, operation: str, count: int, error_type: str | None = None,
          *, channel: str = "web", distinct_items: int | None = None) -> list[dict]:
    """One row of calls, or none when there were no calls."""
    if not count:
        return []
    row = {
        "kind": "daily_count",
        "day": day.isoformat(),
        "operation": operation,
        "channel": channel,
        "error.type": error_type,
        "count": count,
    }
    if distinct_items is not None:
        row["distinct_items"] = distinct_items
    return [row]


def logged(day: date, error_type: str, location: str, count: int) -> list[dict]:
    """One row of logged errors, or none."""
    if not count:
        return []
    return [{
        "kind": "error_count",
        "day": day.isoformat(),
        "level": "error",
        "error.type": error_type,
        "module": "shop",
        "code.location": location,
        "count": count,
    }]


def stepped(day: date, path: str, step: str, count: int, device: str = "phone") -> list[dict]:
    """How often a step of a path was reached, or nothing when it never was."""
    if not count:
        return []
    return [{"kind": "step_count", "day": day.isoformat(), "path": path, "step": step, "device": device,
             "count": count}]


def pressed(day: date, action: str, count: int, succeeded: int, device: str = "phone") -> list[dict]:
    """How often a button was pressed and how often that worked."""
    return [{"kind": "action_count", "day": day.isoformat(), "action": action, "device": device, "count": count,
             "succeeded": succeeded}]


def measured(day: date, metric: str, value: float, area: str, device: str = "phone") -> list[dict]:
    """One value of a measure, such as the seconds a page took to load."""
    return [{"kind": "metric", "day": day.isoformat(), "metric": metric, "area": area, "device": device,
             "value": value}]
