import json
import sys
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.profiles import PathOf, Profile
from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.demo.data import demo_export
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.signals.collect import CollectResult, FetchError, collect, fetch, ssh_command
from kazimiesh.signals.store import SqliteSignals

NOW = datetime(2026, 1, 31, 3, tzinfo=UTC)
APP = AppSettings("demo-shop", "Demo shop", Source("shop.invalid", "reader", 2222), "app")


def python(code):
    return [sys.executable, "-c", code]


def test_ssh_command():
    command = ssh_command(APP.source, Path("/keys/id"), Path("/keys/known_hosts"))
    assert command == [
        "ssh", "-T",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", 'UserKnownHostsFile="/keys/known_hosts"',
        "-o", "ConnectTimeout=20",
        "-i", "/keys/id",
        "-p", "2222",
        "--", "reader@shop.invalid",
    ]


def test_ssh_paths_are_not_expanded():
    command = ssh_command(APP.source, Path("/a b/100%/id"), Path("/a b/100%/hosts"))
    assert 'UserKnownHostsFile="/a b/100%%/hosts"' in command
    assert "/a b/100%%/id" in command


@pytest.mark.parametrize("path", ['/a"b', "/a/${HOME}"])
def test_ssh_refuses_a_path_it_would_change(path):
    with pytest.raises(ValueError):
        ssh_command(APP.source, Path("/key"), Path(path))


@pytest.mark.parametrize("source", [Source("-oProxyCommand=x", "reader"), Source("host", "-x")])
def test_ssh_refuses_a_name_that_is_an_option(source):
    with pytest.raises(ValueError):
        ssh_command(source, Path("/key"), Path("/hosts"))


def test_fetch_returns_the_output():
    code = "import sys; sys.stdout.buffer.write(b'za\\xc5\\xbc')"
    assert fetch(python(code)) == "za\u017c"


def code_of(command, **limits):
    with pytest.raises(FetchError) as error:
        fetch(command, **limits)
    assert str(error.value) == error.value.code
    return error.value.code


def test_fetch_reports_the_exit_code_and_not_standard_error():
    assert code_of(python("import sys; sys.stderr.write('secret'); sys.exit(3)")) == "exit_3"


def test_fetch_stops_a_slow_program():
    started = time.monotonic()
    assert code_of(python("import time; print('x', flush=True); time.sleep(60)"), timeout_s=1) == "timeout"
    assert time.monotonic() - started < 10


def test_fetch_stops_a_program_that_closed_its_output():
    assert code_of(python("import os, time; os.close(1); time.sleep(60)"), timeout_s=1) == "timeout"


def test_fetch_stops_a_program_and_its_children():
    child = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"
    started = time.monotonic()
    assert code_of(python(child), timeout_s=1) == "timeout"
    assert time.monotonic() - started < 10


def test_fetch_stops_a_program_with_too_much_output():
    endless = "import sys\nwhile True: sys.stdout.write('x' * 1000)"
    started = time.monotonic()
    assert code_of(python(endless), max_bytes=10_000, timeout_s=60) == "too_large"
    assert time.monotonic() - started < 10


def test_fetch_allows_exactly_the_limit():
    assert fetch(python("import sys; sys.stdout.write('x' * 100)"), max_bytes=100) == "x" * 100
    assert code_of(python("import sys; sys.stdout.write('x' * 101)"), max_bytes=100) == "too_large"


def test_fetch_refuses_other_encodings():
    assert code_of(python("import sys; sys.stdout.buffer.write(b'\\xff\\xfe')")) == "not_utf8"


def test_fetch_of_a_missing_program():
    assert code_of(["/no/such/program"]) == "not_started"


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db")
    yield connection
    connection.close()


def run(conn, download):
    return collect(conn, APP, SqliteSignals(conn), download, NOW)


def rows_of_fetches(conn):
    return [(r["app_id"], r["row_count"], r["error"]) for r in conn.execute("SELECT * FROM fetches")]


def covered(conn):
    return conn.execute("SELECT count(*) FROM covered_days").fetchone()[0]


def test_collect_saves_the_export(conn):
    result = run(conn, lambda: demo_export(date(2026, 1, 31)))
    assert result.error is None and result.row_count > 200 and result.rejected == 0
    assert covered(conn) == 35
    assert rows_of_fetches(conn) == [("demo-shop", result.row_count, None)]


def test_collect_counts_rejected_rows(conn):
    result = run(conn, lambda: demo_export(date(2026, 1, 31), days=1) + "secret row\n")
    assert result.rejected == 1 and result.error is None
    assert "secret" not in repr(tuple(conn.execute("SELECT * FROM fetches").fetchone()))


def test_an_export_with_only_rejected_rows_is_not_saved(conn):
    run(conn, lambda: demo_export(date(2026, 1, 31), days=2))
    header = demo_export(date(2026, 1, 31), days=2).split("\n")[0]
    broken = header + '\nsecret\nsecret\n{"kind": "secret"}\n'
    assert run(conn, lambda: broken) == CollectResult("all_rows_rejected", 0, 3)
    row = conn.execute("SELECT * FROM fetches ORDER BY id DESC").fetchone()
    assert (row["error"], row["row_count"]) == ("all_rows_rejected", 0)
    assert json.loads(row["rejected"]) == {"not_json": 2, "unknown_kind": 1}
    assert covered(conn) == 2
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] > 0


def test_an_export_without_rows_means_quiet_days(conn):
    header = demo_export(date(2026, 1, 31), days=2).split("\n")[0]
    assert run(conn, lambda: header) == CollectResult(None)
    assert covered(conn) == 2


def failing(code):
    def download():
        raise FetchError(code)
    return download


def test_a_failed_download_leaves_a_row(conn):
    assert run(conn, failing("timeout")) == CollectResult("timeout")
    assert rows_of_fetches(conn) == [("demo-shop", 0, "timeout")]
    assert covered(conn) == 0


def test_a_refused_export_leaves_a_row(conn):
    assert run(conn, lambda: "secret") == CollectResult("bad_header")
    assert rows_of_fetches(conn) == [("demo-shop", 0, "bad_header")]


def test_the_export_of_another_application_is_not_saved(conn):
    other = demo_export(date(2026, 1, 31)).replace('"demo-shop"', '"other-app"')
    assert run(conn, lambda: other) == CollectResult("wrong_application")
    assert rows_of_fetches(conn) == [("demo-shop", 0, "wrong_application")]
    assert covered(conn) == 0


@pytest.mark.parametrize("today", [date(2026, 2, 1), date(2027, 3, 1)])
def test_an_export_of_days_that_are_not_over_is_refused(conn, today):
    """A day in the future would move the window of the queue past all real days."""
    assert run(conn, lambda: demo_export(today, days=1)) == CollectResult("future_period")
    assert covered(conn) == 0


def test_a_fetch_that_ends_after_midnight_is_not_from_the_future(conn):
    started = datetime(2026, 1, 30, 23, 59, 50, tzinfo=UTC)
    printed = lambda: demo_export(date(2026, 1, 31), days=2)  # its last day is 30 January
    assert collect(conn, APP, SqliteSignals(conn), printed, started).error == "future_period"
    after = lambda: datetime(2026, 1, 31, 0, 0, 5, tzinfo=UTC)
    assert collect(conn, APP, SqliteSignals(conn), printed, started, clock=after).error is None


def test_an_export_with_too_many_rows_to_rank_is_refused(conn):
    header = demo_export(date(2026, 1, 31), days=1).split("\n")[0]

    def rows(count):
        row = '{"kind": "error_count", "day": "2026-01-30", "module": "m%d", "count": 1}'
        return "\n".join([header, *(row % n for n in range(count))])

    assert run(conn, lambda: rows(20_001)) == CollectResult("too_many_signals")
    assert rows_of_fetches(conn) == [("demo-shop", 0, "too_many_signals")] and covered(conn) == 0
    assert run(conn, lambda: rows(20_000)) == CollectResult(None, 20_000)


SHOP = Profile(
    "demo-shop", "Demo shop", "goal", None, None, paths=(PathOf("buy", "demo-shop", ("product", "cart")),),
    actions=(), metrics=(), feedback=(), sensitive_paths={},
)
D1 = date(2026, 1, 30)
CALLS = {"kind": "daily_count", "day": "2026-01-30", "operation": "search.query", "error.type": None, "count": 10}


def step(n=0, **changes):
    return {"kind": "step_count", "day": "2026-01-30", "path": "buy", "step": "cart",
            "device": "phone", "count": n + 1, **changes}


def version_2(*rows, schema="kazimiesh.signals/2"):
    head = {"schema": schema, "service.name": "demo-shop", "deployment.environment.name": "production",
            "generated_at": "2026-01-31T02:00:00Z", "first_day": "2026-01-30", "last_day": "2026-01-30"}
    return "\n".join(json.dumps(row) for row in (head, *rows))


def collect_with(conn, text, profile=SHOP):
    return collect(conn, APP, SqliteSignals(conn), lambda: text, NOW, profile=profile)


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def refused_of_newest_fetch(conn):
    text = conn.execute("SELECT observations_refused FROM fetches ORDER BY id DESC LIMIT 1").fetchone()[0]
    return None if text is None else json.loads(text)


def covered_by_observations(conn):
    return SqliteObservations(conn).covered("demo-shop", D1, D1)


def test_observations_are_saved_beside_the_rows(conn):
    assert collect_with(conn, version_2(CALLS, step())) == CollectResult(None, 1)
    assert count(conn, "signals") == 1 and count(conn, "observations") == 1
    assert covered_by_observations(conn) == [D1] and refused_of_newest_fetch(conn) is None


def test_refused_observations_are_told_with_the_fetch(conn):
    result = collect_with(conn, version_2(CALLS, step(), step(path="sell"), step(device="watch")))
    assert (result.error, result.rejected) == (None, 1)
    assert refused_of_newest_fetch(conn) == {"unknown_name": 1, "bad_value": 1}


def test_too_many_observations_do_not_cost_the_errors(conn):
    steps = [step(0, step=f"s{n}") for n in range(5_001)]
    result = collect_with(conn, version_2(CALLS, *steps))
    assert result.error is None and count(conn, "signals") == 1 and count(conn, "observations") == 0
    assert refused_of_newest_fetch(conn) == {"too_many_observations": 5_001}
    assert covered_by_observations(conn) == []


def test_exactly_the_limit_of_observations_is_taken(conn):
    profile = Profile("demo-shop", "Demo shop", "goal", None, None,
                      paths=(PathOf("buy", "demo-shop", tuple(f"s{n}" for n in range(5_000))),),
                      actions=(), metrics=(), feedback=(), sensitive_paths={})
    steps = [step(0, step=f"s{n}") for n in range(5_000)]
    assert collect_with(conn, version_2(CALLS, *steps), profile).error is None
    assert count(conn, "observations") == 5_000


def test_too_many_observations_leave_the_stored_ones(conn):
    collect_with(conn, version_2(step()))
    collect_with(conn, version_2(*[step(0, step=f"s{n}") for n in range(5_001)]))
    assert count(conn, "observations") == 1 and covered_by_observations(conn) == [D1]


def test_version_1_covers_no_day_for_observations(conn):
    collect_with(conn, version_2(CALLS, schema="kazimiesh.signals/1"))
    assert covered_by_observations(conn) == []


def test_version_1_leaves_the_observations_that_are_stored(conn):
    collect_with(conn, version_2(step()))
    collect_with(conn, version_2(CALLS, schema="kazimiesh.signals/1"))
    assert count(conn, "observations") == 1


def test_without_a_profile_no_day_counts_as_observed(conn):
    assert collect_with(conn, version_2(CALLS, step()), profile=None).error is None
    assert covered_by_observations(conn) == [] and refused_of_newest_fetch(conn) == {"no_profile": 1}


@pytest.mark.parametrize("line, reason", [
    ('{"kind": "step_count", "day":', "not_json"),
    ("x" * 9000, "line_too_long"),
    ('{"kind": "step_cuont", "day": "2026-01-30"}', "unknown_kind"),
])
def test_a_line_of_unknown_meaning_keeps_no_day_without_use(conn, line, reason):
    collect_with(conn, version_2(step()))
    result = collect_with(conn, version_2(CALLS, step(1)) + "\n" + line)
    assert result.error is None and count(conn, "signals") == 1
    assert [row[0] for row in conn.execute("SELECT count FROM observations")] == [1]  # as before this download
    assert refused_of_newest_fetch(conn) == {reason: 1}


def test_a_broken_line_of_version_1_is_refused_as_before(conn):
    text = version_2(CALLS, schema="kazimiesh.signals/1") + "\n{"
    assert collect_with(conn, text).error is None
    assert count(conn, "signals") == 1 and refused_of_newest_fetch(conn) is None


def test_observation_lines_that_are_not_read_break_the_download(conn, monkeypatch):
    monkeypatch.setattr("kazimiesh.core.export.MAX_ROWS", 3)
    collect_with(conn, version_2(step()))
    # Doubled rows lose nothing by themselves, but they push the last one over the bound.
    result = collect_with(conn, version_2(step(1), step(1), step(1), step(step="order")))
    assert result.error is None
    assert [row[0] for row in conn.execute("SELECT count FROM observations")] == [1]
    assert refused_of_newest_fetch(conn) == {"duplicate": 2, "not_read": 1}


def check(**changes):
    return {"kind": "check_result", "day": "2026-01-30", "check": "order", "hour": 3, "step": "cart",
            "outcome": "ok", **changes}


def test_checks_are_not_kept_yet_and_cost_no_day(conn):
    assert collect_with(conn, version_2(CALLS, check())).error is None
    assert refused_of_newest_fetch(conn) == {"not_kept_yet": 1}
    assert covered_by_observations(conn) == [D1] and count(conn, "observations") == 0


def test_observations_that_were_all_refused_are_not_days_without_use(conn):
    assert collect_with(conn, version_2(CALLS, step(device="watch"))).error is None
    assert covered_by_observations(conn) == []


def test_a_quiet_export_of_version_2_is_a_quiet_day(conn):
    assert collect_with(conn, version_2()) == CollectResult(None)
    assert covered_by_observations(conn) == [D1]


def test_a_part_that_only_counts_steps_is_not_failed_by_one_bad_row(conn):
    assert collect_with(conn, version_2(step(), step(device="watch"))) == CollectResult(None, 0, 1)


@pytest.mark.parametrize("rows, reasons", [
    ([step(device="watch")], {"bad_value": 1}),
    ([step(), {"kind": "secret"}], {"unknown_kind": 1}),  # the rows of the errors may be what broke
])
def test_a_broken_export_of_version_2_replaces_nothing(conn, rows, reasons):
    collect_with(conn, version_2(CALLS, step()))
    result = collect_with(conn, version_2(*rows))
    assert result == CollectResult("all_rows_rejected", 0, 1)
    assert count(conn, "signals") == 1 and count(conn, "observations") == 1


def test_rows_and_observations_are_saved_together_or_not_at_all(conn, monkeypatch):
    def broken(*args):
        raise RuntimeError("stopped")

    monkeypatch.setattr(SqliteObservations, "save", broken)
    with pytest.raises(RuntimeError):
        collect_with(conn, version_2(CALLS, step()))
    assert count(conn, "signals") == 0 and count(conn, "fetches") == 0 and count(conn, "covered_days") == 0


def test_a_broken_observation_makes_no_day_a_day_without_use(conn):
    assert collect_with(conn, version_2(CALLS, step(), step(1, step="product", device="watch"))).error is None
    assert count(conn, "signals") == 1 and count(conn, "observations") == 0
    assert covered_by_observations(conn) == [] and refused_of_newest_fetch(conn) == {"bad_value": 1}


def test_a_broken_observation_leaves_the_stored_ones(conn):
    collect_with(conn, version_2(step()))
    collect_with(conn, version_2(step(device="computer"), step(device="watch")))
    assert [row[0] for row in conn.execute("SELECT device FROM observations")] == ["phone"]


@pytest.mark.parametrize("extra", [step(), step(day="2026-01-29")], ids=["duplicate", "outside_period"])
def test_a_row_that_loses_nothing_of_the_days_does_not_stop_them(conn, extra):
    collect_with(conn, version_2(step(), extra))
    assert count(conn, "observations") == 1 and covered_by_observations(conn) == [D1]
