"""Exports of an invented application, day by day, for the demo and the tests of the whole loop."""

import json
from collections.abc import Callable, Iterable
from datetime import date, timedelta

from kazimiesh.core.export import SCHEMA


def export(
    today: date,
    days: int,
    rows_of: Callable[[date], Iterable[dict]],
    *,
    version: str = "1.4.0",
    service: str = "demo-shop",
) -> str:
    """Return the export of the `days` full days before today. `rows_of` gives the rows of a day."""
    first = today - timedelta(days=days)
    lines = [
        {
            "schema": SCHEMA,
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
