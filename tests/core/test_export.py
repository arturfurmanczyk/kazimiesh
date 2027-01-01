import json
from datetime import date, datetime, timedelta, timezone

import pytest

from kazimiesh.core.export import (
    MAX_DAYS,
    MAX_ROWS,
    SCHEMA,
    DailyCount,
    ErrorCount,
    ExportError,
    ExportHeader,
    Rejected,
    parse_export,
)


def header(**changes):
    values = {
        "schema": SCHEMA,
        "service.name": "demo-shop",
        "service.version": "1.4.0",
        "deployment.environment.name": "production",
        "generated_at": "2026-01-31T02:00:00Z",
        "first_day": "2026-01-01",
        "last_day": "2026-01-30",
    }
    values.update(changes)
    return values


def daily(**changes):
    values = {"kind": "daily_count", "day": "2026-01-10", "operation": "search.query",
              "error.type": None, "count": 10}
    values.update(changes)
    return values


def error(**changes):
    values = {"kind": "error_count", "day": "2026-01-10", "error.type": "KeyError", "count": 3}
    values.update(changes)
    return values


def lines(*rows, head=None):
    parts = [header() if head is None else head, *rows]
    return "\n".join(p if isinstance(p, str) else json.dumps(p) for p in parts) + "\n"


def reasons(*rows):
    return [r.reason for r in parse_export(lines(*rows)).rejected]


def test_ac1_reads_header_and_both_kinds():
    export = parse_export(lines(
        daily(hour=5, channel="web", avg_duration_ms=12, **{"error.type": "internal_error"}),
        error(hour=0, level="error", channel="job", module="shop",
              **{"code.location": "shop/cart.py:12"}),
        daily(operation="thumbnail.make", distinct_items=4),
    ))

    assert export.header == ExportHeader(
        service_name="demo-shop",
        service_version="1.4.0",
        environment="production",
        generated_at=datetime(2026, 1, 31, 2, tzinfo=timezone.utc),
        first_day=date(2026, 1, 1),
        last_day=date(2026, 1, 30),
    )
    day = date(2026, 1, 10)
    assert export.rows == (
        DailyCount(day, 5, "search.query", "web", "internal_error", 10, 12.0, None),
        ErrorCount(day, 0, "error", "KeyError", "shop", "shop/cart.py:12", "job", 3),
        DailyCount(day, None, "thumbnail.make", None, None, 10, None, 4),
    )
    assert export.rejected == ()


def test_ac1_optional_fields_may_be_null():
    head = header(**{"service.version": None})
    row = daily(hour=None, channel=None, avg_duration_ms=None, distinct_items=None)
    export = parse_export(lines(row, head=head))
    assert export.header.service_version is None
    assert export.rows == (DailyCount(date(2026, 1, 10), None, "search.query", None, None, 10, None, None),)


def test_ac1_period_without_rows_is_valid():
    export = parse_export(lines())
    assert export.rows == ()
    assert export.rejected == ()
    assert (export.header.first_day, export.header.last_day) == (date(2026, 1, 1), date(2026, 1, 30))


def test_blank_lines_are_ignored_and_line_numbers_are_kept():
    export = parse_export(lines("", daily(), "  ", "nonsense") + "\n\n")
    assert len(export.rows) == 1
    assert export.rejected == (Rejected(5, "not_json"),)


def test_windows_line_ends():
    export = parse_export(lines(daily()).replace("\n", "\r\n"))
    assert len(export.rows) == 1
    assert export.rejected == ()


@pytest.mark.parametrize("text", ["jan@example.com", "order 5", "000012345"])
def test_ac2_refuses_personal_data_without_repeating_it(text):
    export = parse_export(lines(daily(**{"error.type": text})))
    assert export.rejected == (Rejected(2, "bad_value"),)
    assert export.rows == ()
    assert text not in repr(export)


def test_ac2_unknown_field_is_refused():
    export = parse_export(lines(daily(message="x")))
    assert export.rejected == (Rejected(2, "unknown_field"),)
    assert export.rows == ()


@pytest.mark.parametrize("row", [
    daily(module="shop"), daily(level="error"), error(operation="search.query"),
    error(distinct_items=1), error(avg_duration_ms=1),
])
def test_field_of_the_other_kind_is_unknown(row):
    assert reasons(row) == ["unknown_field"]


def test_ac3_hour_and_day_rows_are_not_counted_twice():
    export = parse_export(lines(daily(count=240), daily(hour=3, count=10)))
    assert [row.count for row in export.rows] == [240]
    assert export.rejected == (Rejected(3, "mixed_hours"),)


def test_day_row_after_hour_rows_is_mixed():
    export = parse_export(lines(daily(hour=3), daily(hour=4), daily()))
    assert [row.hour for row in export.rows] == [3, 4]
    assert export.rejected == (Rejected(4, "mixed_hours"),)


@pytest.mark.parametrize("first, second", [
    (daily(), daily(count=99)),
    (daily(hour=3), daily(hour=3, avg_duration_ms=5)),
    (daily(), daily(channel=None, distinct_items=1)),
    (error(), error(count=1)),
])
def test_same_key_and_hour_is_duplicate(first, second):
    export = parse_export(lines(first, second))
    assert len(export.rows) == 1
    assert export.rejected == (Rejected(3, "duplicate"),)


@pytest.mark.parametrize("change", [
    {"day": "2026-01-11"}, {"operation": "cart.add"}, {"channel": "web"}, {"error.type": "forbidden"},
])
def test_every_other_field_is_part_of_the_key(change):
    export = parse_export(lines(daily(), daily(**change)))
    assert len(export.rows) == 2


def test_accepts_long_php_class_name():
    name = "Vendor\\Module\\Exception\\NotFound"
    export = parse_export(lines(error(**{"error.type": name})))
    assert export.rows[0].error_type == name


@pytest.mark.parametrize("field, row, limit", [
    ("operation", daily, 64), ("channel", daily, 64), ("error.type", error, 200),
    ("module", error, 200), ("code.location", error, 200),
])
def test_text_length_limits(field, row, limit):
    assert reasons(row(**{field: "a" * limit})) == []
    assert reasons(row(**{field: "a" * (limit + 1)})) == ["bad_value"]
    assert reasons(row(**{field: ""})) == ["bad_value"]


@pytest.mark.parametrize("field, row", [
    ("operation", daily), ("channel", daily), ("error.type", daily), ("error.type", error),
    ("module", error), ("code.location", error),
])
@pytest.mark.parametrize("value", [
    "jan@example.com", "two words", "a1234567", "zażółć", "a\n", "a?id=1", 5, True, ["a"], {"a": 1},
])
def test_bad_text(field, row, value):
    assert reasons(row(**{field: value})) == ["bad_value"]


def test_six_digits_are_allowed():
    assert reasons(daily(operation="a123456")) == []


@pytest.mark.parametrize("value", ["critical", "error", "warning"])
def test_levels(value):
    assert reasons(error(level=value)) == []


@pytest.mark.parametrize("value", ["info", "ERROR", 1, ["error"]])
def test_bad_level(value):
    assert reasons(error(level=value)) == ["bad_value"]


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, 1.5, "1", float("nan"), 2**63])
def test_bad_count(value):
    assert reasons(daily(count=value)) == ["bad_value"]


@pytest.mark.parametrize("value", [0, 23])
def test_good_hour(value):
    assert reasons(daily(hour=value)) == []


@pytest.mark.parametrize("value", [24, -1, True, 1.0, "1", float("nan")])
def test_bad_hour(value):
    assert reasons(daily(hour=value)) == ["bad_value"]


@pytest.mark.parametrize("value", [0, 0.0, 12.5])
def test_good_duration(value):
    assert reasons(daily(avg_duration_ms=value)) == []


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True, "1", 10**400])
def test_bad_duration(value):
    assert reasons(daily(avg_duration_ms=value)) == ["bad_value"]


@pytest.mark.parametrize("value", [1, 10])
def test_good_distinct_items(value):
    assert reasons(daily(distinct_items=value)) == []


@pytest.mark.parametrize("changes", [
    {"distinct_items": 0}, {"distinct_items": 11}, {"distinct_items": True},
    {"distinct_items": 1.0}, {"distinct_items": 1, "hour": 0},
])
def test_bad_distinct_items(changes):
    assert reasons(daily(**changes)) == ["bad_value"]


@pytest.mark.parametrize("value", ["shop/cart.py", "shop/cart.py:12", "shop\\cart.py:1", "a..b/c.py"])
def test_good_code_location(value):
    assert reasons(error(**{"code.location": value})) == []


@pytest.mark.parametrize("value", [
    "../a.py:1", "/a.py:1", "C:/a.py:1", "c:a.py", "\\a.py:1", "a/../b.py", "a\\..\\b.py",
    "a/..", "..:1", "a.py:", "a.py:x", "a.py:1:2", "file:a.py", ":1",
])
def test_bad_code_location(value):
    assert reasons(error(**{"code.location": value})) == ["bad_value"]


@pytest.mark.parametrize("value", [
    "2026-1-10", "20260110", "2026-02-30", "2026-W02-1", "2026-01-10T00:00:00", 20260110, "",
])
def test_bad_day(value):
    assert reasons(daily(day=value)) == ["bad_value"]


@pytest.mark.parametrize("value", ["2025-12-31", "2026-01-31"])
def test_day_outside_period(value):
    assert reasons(daily(day=value)) == ["outside_period"]


@pytest.mark.parametrize("line", ["nonsense", "{", "[1]", '"a"', "5", "null", "[" * 5000, "1" * 5000])
def test_not_json(line):
    assert reasons(line) == ["not_json"]


@pytest.mark.parametrize("row", [{}, daily(kind="other"), daily(kind=None), daily(kind=["a"])])
def test_unknown_kind(row):
    assert reasons(row) == ["unknown_kind"]


def without(row, name):
    return {key: value for key, value in row.items() if key != name}


@pytest.mark.parametrize("row", [
    without(daily(), "day"), without(daily(), "operation"), without(daily(), "error.type"),
    without(daily(), "count"), daily(day=None), daily(operation=None), daily(count=None),
    without(error(), "day"), without(error(), "count"), without(error(), "error.type"),
    error(**{"error.type": None, "channel": "web"}),
])
def test_missing_field(row):
    assert reasons(row) == ["missing_field"]


@pytest.mark.parametrize("field", ["error.type", "module", "code.location", "level"])
def test_one_of_four_fields_is_enough_for_an_error(field):
    row = without(error(), "error.type")
    row[field] = "error"
    assert reasons(row) == []


@pytest.mark.parametrize("row, reason", [
    (without(daily(message="x"), "count"), "unknown_field"),
    (without(daily(operation="a b"), "count"), "missing_field"),
    (daily(day="2025-01-01", count=0), "bad_value"),
])
def test_first_matching_reason(row, reason):
    assert reasons(row) == [reason]


def test_rejected_row_does_not_claim_its_key():
    export = parse_export(lines(daily(count=0), daily(hour=1)))
    assert len(export.rows) == 1


@pytest.mark.parametrize("text, reason", [
    ("", "empty"),
    ("\n  \n", "empty"),
    ("nonsense\n", "bad_header"),
    ("[]\n", "bad_header"),
    ("\n" + json.dumps(header()), "bad_header"),
    (lines(head=without(header(), "schema")), "wrong_schema"),
    (lines(head=header(schema="kazimiesh.signals/3")), "wrong_schema"),
    (lines(head=header(extra="x")), "bad_header"),
    *[(lines(head=without(header(), name)), "bad_header") for name in (
        "service.name", "deployment.environment.name", "generated_at", "first_day", "last_day")],
    (lines(head=header(**{"service.name": "jan@example.com"})), "bad_header"),
    (lines(head=header(**{"service.version": "1 0"})), "bad_header"),
    (lines(head=header(**{"deployment.environment.name": None})), "bad_header"),
    (lines(head=header(generated_at="2026-01-31T02:00:00")), "bad_header"),
    (lines(head=header(generated_at="2026-01-31T02:00:00+01:00")), "bad_header"),
    (lines(head=header(generated_at="2026-01-31")), "bad_header"),
    (lines(head=header(generated_at="2026-01-31T25:00:00Z")), "bad_header"),
    (lines(head=header(generated_at=1)), "bad_header"),
    (lines(head=header(first_day="20260101")), "bad_header"),
    (lines(head=header(last_day="2026-02-30")), "bad_header"),
    (lines(head=header(first_day="2026-01-30", last_day="2026-01-29")), "bad_period"),
    (lines(head=header(last_day="2026-01-31")), "bad_period"),
    (lines(head=header(first_day="2025-10-30")), "bad_period"),
])
def test_header_errors(text, reason):
    with pytest.raises(ExportError) as caught:
        parse_export(text)
    assert str(caught.value) == reason
    # The original text must not travel with the exception, for example into a log.
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("days", [1, MAX_DAYS])
def test_period_limits(days):
    first = date(2026, 1, 30) - timedelta(days=days - 1)
    export = parse_export(lines(head=header(first_day=first.isoformat())))
    assert export.header.first_day == first


def test_utc_offset_zero_is_accepted():
    export = parse_export(lines(head=header(generated_at="2026-01-31T02:00:00.5+00:00")))
    assert export.header.generated_at == datetime(2026, 1, 31, 2, 0, 0, 500000, tzinfo=timezone.utc)


def test_row_limit():
    export = parse_export(lines(*["x"] * MAX_ROWS, ""))
    assert len(export.rejected) == MAX_ROWS
    with pytest.raises(ExportError) as caught:
        parse_export(lines(*["x"] * (MAX_ROWS + 1)))
    assert str(caught.value) == "too_many_rows"


@pytest.mark.parametrize("version", ["20261224", "1.4.0+build5", "v2"])
def test_version_may_be_a_date_or_a_build(version):
    export = parse_export(lines(head=header(**{"service.version": version})))
    assert export.header.service_version == version


def test_a_very_long_line_is_refused_before_it_is_read():
    from kazimiesh.core.export import MAX_LINE, ExportError, parse_export
    from kazimiesh.demo.data import demo_export

    header = demo_export(date(2026, 1, 31), days=1).split("\n")[0]
    nested = "[" * MAX_LINE + "]" * MAX_LINE
    export = parse_export(header + "\n" + nested + "\n")
    assert [(r.line, r.reason) for r in export.rejected] == [(2, "line_too_long")]
    with pytest.raises(ExportError, match="bad_header"):
        parse_export(header[:-1] + " " * MAX_LINE + "}")


def test_reading_stops_at_the_row_limit(monkeypatch):
    import tracemalloc

    from kazimiesh.core import export as module
    from kazimiesh.demo.data import demo_export

    monkeypatch.setattr(module, "MAX_ROWS", 100)
    # Kept as they are read, 200 000 lines would take over 10 MB.
    text = demo_export(date(2026, 1, 31), days=1).split("\n")[0] + "\n" + "x\n" * 200_000
    tracemalloc.start()
    try:
        with pytest.raises(module.ExportError, match="too_many_rows"):
            module.parse_export(text)
        assert tracemalloc.get_traced_memory()[1] < 2_000_000
    finally:
        tracemalloc.stop()
