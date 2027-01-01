import json
from datetime import date

import pytest

from kazimiesh.core import export as export_module
from kazimiesh.core.export import SCHEMA, SCHEMA_2, ExportError, parse_export
from kazimiesh.core.observations import Observation, ObservationKind

DAY = "2026-01-10"
CALLS = {"kind": "daily_count", "day": DAY, "operation": "search.query", "error.type": None, "count": 10}
STEP = {"kind": "step_count", "day": DAY, "path": "buy", "step": "cart", "device": "phone", "count": 5}
ACTION = {"kind": "action_count", "day": DAY, "action": "add-to-cart", "device": "computer",
          "count": 4, "succeeded": 3}
CHECK = {"kind": "check_result", "day": DAY, "hour": 6, "check": "buy", "step": "cart", "outcome": "ok",
         "duration_ms": 120}
METRIC = {"kind": "metric", "day": DAY, "metric": "load-time", "device": "other", "value": 1.5, "area": "home"}
FEEDBACK = {"kind": "feedback_count", "day": DAY, "feedback": "idea", "count": 2}


def _export(schema, rows):
    head = {"schema": schema, "service.name": "demo-shop", "deployment.environment.name": "production",
            "generated_at": "2026-01-31T02:00:00Z", "first_day": "2026-01-01", "last_day": "2026-01-30"}
    return "\n".join(row if isinstance(row, str) else json.dumps(row) for row in (head, *rows))


def export_1(*rows):
    return _export(SCHEMA, rows)


def export_2(*rows):
    return _export(SCHEMA_2, rows)


def test_version_1_still_refuses_the_new_kinds():
    export = parse_export(export_1(STEP, ACTION, CHECK, METRIC, FEEDBACK))
    assert [rejected.reason for rejected in export.rejected] == ["unknown_kind"] * 5
    assert export.observations == () and not export.observes
    assert not any(rejected.observation for rejected in export.rejected)


def test_version_2_gives_rows_and_observations_apart():
    export = parse_export(export_2(CALLS, STEP))
    assert len(export.rows) == 1 and export.observations[0].name == "buy" and export.observes
    assert export.rejected == ()


def test_every_kind_is_read():
    day = date(2026, 1, 10)
    K = ObservationKind
    assert parse_export(export_2(STEP, ACTION, CHECK, METRIC, FEEDBACK)).observations == (
        Observation(K.STEP_COUNT, day, "buy", step="cart", device="phone", count=5),
        Observation(K.ACTION_COUNT, day, "add-to-cart", device="computer", count=4, succeeded=3),
        Observation(K.CHECK_RESULT, day, "buy", hour=6, step="cart", outcome="ok", duration_ms=120.0),
        Observation(K.METRIC, day, "load-time", area="home", device="other", value=1.5),
        Observation(K.FEEDBACK_COUNT, day, "idea", count=2),
    )


def test_version_2_may_leave_out_what_is_optional():
    check = {k: v for k, v in CHECK.items() if k != "duration_ms"}
    metric = {k: v for k, v in METRIC.items() if k != "area"}
    observations = parse_export(export_2(check, metric)).observations
    assert (observations[0].duration_ms, observations[1].area) == (None, None)


@pytest.mark.parametrize("row, reason", [
    ({**STEP, "device": "iphone-of-anna"}, "bad_value"),
    ({**STEP, "visitor": "1"}, "unknown_field"),
    ({**STEP, "count": 0}, "bad_value"),
    ({**STEP, "step": "anna smith"}, "bad_value"),
    ({**STEP, "path": "order-1234567"}, "bad_value"),
    ({**STEP, "day": "2025-12-31"}, "outside_period"),
    ({k: v for k, v in STEP.items() if k != "device"}, "missing_field"),
    ({**ACTION, "succeeded": 5}, "bad_value"),
    ({**ACTION, "succeeded": -1}, "bad_value"),
    ({**CHECK, "hour": 24}, "bad_value"),
    ({k: v for k, v in CHECK.items() if k != "hour"}, "missing_field"),
    ({**CHECK, "outcome": "it broke for anna"}, "bad_value"),
    ({**METRIC, "value": -1}, "bad_value"),
    ({**METRIC, "value": "1"}, "bad_value"),
    ({**FEEDBACK, "text": "hello"}, "unknown_field"),
])
def test_an_observation_says_nothing_about_a_person(row, reason):
    export = parse_export(export_2(row))
    assert export.observations == ()
    assert [(r.reason, r.observation) for r in export.rejected] == [(reason, True)]


def test_a_repeated_observation_is_refused_whatever_it_counts():
    export = parse_export(export_2(STEP, {**STEP, "count": 9}, {**STEP, "device": "computer"}))
    assert len(export.observations) == 2 and [r.reason for r in export.rejected] == ["duplicate"]


def test_observations_do_not_take_room_from_the_rows(monkeypatch):
    monkeypatch.setattr(export_module, "MAX_ROWS", 2)
    steps = [{**STEP, "step": f"s{n}"} for n in range(5)]
    export = parse_export(export_2(*steps, CALLS, {**CALLS, "operation": "other.call"}))
    # Beyond the bound they are not even read: so many are refused as a whole anyway.
    assert len(export.rows) == 2 and len(export.observations) == 2
    with pytest.raises(ExportError, match="too_many_rows"):
        parse_export(export_2(CALLS, CALLS, CALLS))
