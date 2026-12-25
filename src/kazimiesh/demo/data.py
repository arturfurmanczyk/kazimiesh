"""The export of the invented shop. Nothing is random: the same input gives the same text."""

import json
from datetime import date, timedelta
from pathlib import Path

from kazimiesh.core.export import SCHEMA

_CART = Path(__file__).parent / "app" / "shop" / "cart.py"


def demo_export(today: date, *, days: int = 35, version: str = "1.4.0") -> str:
    """Return the export of demo-shop for the full days before today."""
    first = today - timedelta(days=days)
    lines = [
        {
            "schema": SCHEMA,
            "service.name": "demo-shop",
            "service.version": version,
            "deployment.environment.name": "production",
            "generated_at": f"{today.isoformat()}T02:00:00Z",
            "first_day": first.isoformat(),
            "last_day": (today - timedelta(days=1)).isoformat(),
        }
    ]
    location = f"shop/cart.py:{_failing_line()}"
    for index in range(days):
        day = (first + timedelta(days=index)).isoformat()
        search_errors = 20 if index >= days - 14 else 10
        lines += [
            _calls(day, "search.query", "web", 230),
            _calls(day, "search.query", "web", search_errors, "internal_error"),
            _calls(day, "account.open", "web", 90),
            _calls(day, "account.open", "web", 10, "forbidden"),
            _calls(day, "thumbnail.make", "job", 360, distinct_items=12),
            _calls(day, "cart.add", "web", 400),
        ]
        if index not in (9, 19):  # the 10th and 20th day have no errors in the cart
            lines.append(
                {
                    "kind": "error_count",
                    "day": day,
                    "level": "error",
                    "error.type": "KeyError",
                    "module": "shop",
                    "code.location": location,
                    "count": 3,
                }
            )
    return "".join(json.dumps(line) + "\n" for line in lines)


def _calls(day, operation, channel, count, error_type=None, distinct_items=None):
    row = {
        "kind": "daily_count",
        "day": day,
        "operation": operation,
        "channel": channel,
        "error.type": error_type,
        "count": count,
    }
    if distinct_items is not None:
        row["distinct_items"] = distinct_items
    return row


def _failing_line() -> int:
    """The number of the line in cart.py that reads the discount, so it is never out of date."""
    source = _CART.read_text(encoding="utf-8").splitlines()
    return next(number for number, line in enumerate(source, 1) if 'line["discount"]' in line)
