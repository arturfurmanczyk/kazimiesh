import json
from datetime import UTC, date, datetime, timedelta

import pytest

from kazimiesh.core.contracts import ProblemQueue
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.export import SCHEMA, parse_export
from kazimiesh.core.settings import AppSettings, Settings, Source
from kazimiesh.core.types import ProblemKind, ProblemState
from kazimiesh.demo.data import demo_export
from kazimiesh.signals.queue import SqliteQueue, volume_measure
from kazimiesh.signals.store import SqliteSignals

TODAY = date(2026, 1, 31)
NOW = datetime(2026, 1, 31, 3, tzinfo=UTC)
APP = AppSettings("demo-shop", "Demo shop", Source("shop.invalid", "reader"), "app", expected_codes=("forbidden",))


def ago(n):
    return TODAY - timedelta(days=n)


def calls(n, count, operation="op", error=None, distinct=None, channel="web"):
    row = {"kind": "daily_count", "day": str(ago(n)), "operation": operation, "channel": channel,
           "error.type": error, "count": count}
    if distinct is not None:
        row["distinct_items"] = distinct
    return row


def logged(n, count, error="KeyError"):
    return {"kind": "error_count", "day": str(ago(n)), "error.type": error, "module": "shop", "count": count}


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "db")
    yield connection
    connection.close()


@pytest.fixture
def queue(conn):
    return SqliteQueue(conn, Settings(apps=(APP,)))


def save(conn, rows, first=28, last=1):
    header = {"schema": SCHEMA, "service.name": "demo-shop", "deployment.environment.name": "production",
              "generated_at": f"{ago(last - 1)}T02:00:00Z", "first_day": str(ago(first)), "last_day": str(ago(last))}
    export = parse_export("\n".join(json.dumps(x) for x in [header, *rows]))
    assert export.rejected == ()
    SqliteSignals(conn).save("demo-shop", export, NOW)


def names(problems):
    return [p.key.operation or p.key.error_type for p in problems]


def found(conn, queue, rows, **period):
    save(conn, rows, **period)
    queue.refresh("demo-shop", TODAY)
    return names(queue.top("demo-shop", 100))


def test_is_a_problem_queue(queue):
    assert isinstance(queue, ProblemQueue)


def test_demo_data_give_exactly_the_planted_problems(conn, queue):
    SqliteSignals(conn).save("demo-shop", parse_export(demo_export(TODAY)), NOW)
    queue.refresh("demo-shop", TODAY)
    top = queue.top("demo-shop", 100)
    assert [(p.key.kind, p.key.operation, p.key.error_type) for p in top] == [
        (ProblemKind.REPEATED_WORK, "thumbnail.make", None),
        (ProblemKind.ERROR_RATE, "search.query", "internal_error"),
        (ProblemKind.ERROR_VOLUME, None, "KeyError"),
    ]
    assert all(p.state == ProblemState.QUEUED and p.failed_fixes == 0 for p in top)
    assert queue.top("demo-shop", 1) == top[:1]


def test_refresh_twice_changes_nothing(conn, queue):
    found(conn, queue, [logged(1, 5)])
    first = queue.top("demo-shop", 10)
    queue.refresh("demo-shop", TODAY)
    assert queue.top("demo-shop", 10) == first


@pytest.mark.parametrize("ok, errors, expected", [(25, 5, ["op"]), (24, 5, []), (100, 4, [])])
def test_error_rate_needs_30_calls_and_5_errors(conn, queue, ok, errors, expected):
    assert found(conn, queue, [calls(1, ok), calls(1, errors, error="boom")]) == expected


def test_error_rate_without_successful_calls_is_not_computed(conn, queue):
    assert found(conn, queue, [calls(1, 50, error="boom")]) == []


@pytest.mark.parametrize("count, expected", [(5, ["KeyError"]), (4, [])])
def test_error_volume_needs_5_errors(conn, queue, count, expected):
    assert found(conn, queue, [logged(1, count)]) == expected


@pytest.mark.parametrize("last_error, expected", [(14, 2), (15, 0)])
def test_errors_that_stopped_14_days_ago_are_no_problem(conn, queue, last_error, expected):
    rows = [calls(n, 100) for n in range(1, 29)]
    for n in (last_error, 20):
        rows += [calls(n, 9, error="boom"), logged(n, 9)]
    assert len(found(conn, queue, rows)) == expected


def test_a_queued_problem_waits_while_it_is_quiet_and_returns_with_a_new_error(conn, queue):
    assert found(conn, queue, [logged(20, 9), logged(14, 1)]) == ["KeyError"]
    save(conn, [logged(20, 9)])
    assert queue.top("demo-shop", 10) == []
    save(conn, [logged(20, 9), logged(1, 1)])
    assert names(queue.top("demo-shop", 10)) == ["KeyError"]


def test_a_rejected_problem_that_went_quiet_stays_rejected(conn, queue):
    found(conn, queue, [logged(n, 1) for n in range(1, 29)])
    queue.set_state(queue.top("demo-shop", 1)[0].id, ProblemState.REJECTED)
    assert found(conn, queue, [logged(n, 9) for n in range(15, 29)]) == []


def test_only_the_28_full_days_count(conn, queue):
    rows = [logged(29, 50), logged(0, 50, error="TypeError")]
    assert found(conn, queue, rows, first=29, last=0) == []


def expected_rows(recent_per_day, before_per_day):
    rows = []
    for n in range(1, 29):
        errors = recent_per_day if n <= 7 else before_per_day
        rows.append(calls(n, 100))
        if errors:
            rows.append(calls(n, errors, error="forbidden"))
            rows.append(logged(n, errors, error="forbidden"))
    return rows


@pytest.mark.parametrize("recent, before, expected", [(10, 10, 0), (19, 10, 0), (25, 10, 2), (1, 0, 2), (0, 9, 0)])
def test_an_expected_code_counts_only_after_a_clear_rise(conn, queue, recent, before, expected):
    assert len(found(conn, queue, expected_rows(recent, before))) == expected


def test_an_expected_code_needs_5_recent_errors(conn, queue):
    rows = [calls(n, 100) for n in range(1, 29)] + [calls(1, 4, error="forbidden")]
    assert found(conn, queue, rows) == []


def test_an_expected_code_cannot_rise_without_earlier_days(conn, queue):
    assert found(conn, queue, [calls(1, 100), calls(1, 40, error="forbidden")], first=7) == []


def work(*days, calls_per_day=50, distinct=10):
    return [calls(n, calls_per_day, "resize", distinct=distinct) for n in days]


@pytest.mark.parametrize("rows, expected", [
    (work(3, 2, 1), ["resize"]),
    (work(9, 8, 7), ["resize"]),
    (work(10, 9, 8), []),                   # the last of them too long ago
    (work(5, 4, 2, 1), []),                 # a missing day breaks the row of days
    (work(3, 2, 1, calls_per_day=49), []),
    ([calls(n, 50, "resize") for n in (3, 2, 1)], []),  # no distinct_items
])
def test_repeated_work(conn, queue, rows, expected):
    assert found(conn, queue, rows) == expected


def test_repeated_work_sums_channels_and_codes(conn, queue):
    rows = [row for n in (1, 2, 3) for row in (
        calls(n, 30, "resize", distinct=1), calls(n, 30, "resize", distinct=11, channel="job"))]
    assert found(conn, queue, rows) == ["resize"]
    rows = [row for n in (1, 2, 3) for row in (
        calls(n, 30, "other", distinct=1), calls(n, 30, "other", distinct=12, channel="job"))]
    assert "other" not in found(conn, queue, rows)


def test_missing_days_are_not_days_without_errors(conn, queue):
    """Two covered days with 10 errors are a higher volume than 28 days with 20."""
    save(conn, [logged(1, 5), logged(2, 5)], first=2)
    queue.refresh("demo-shop", TODAY)
    (problem,) = queue.top("demo-shop", 10)
    queue.set_state(problem.id, ProblemState.REJECTED)
    assert conn.execute("SELECT rejected_measure FROM problems").fetchone()[0] == 5


@pytest.mark.parametrize("errors, expected", [
    ([3, 3, 500], 3),
    ([2, 4], 3),
    ([0, 0, 9], 3),       # the median is 0: the mean
    ([0, 0], 0),
])
def test_volume_measure(errors, expected):
    assert volume_measure(errors) == expected


def test_a_flood_on_one_day_does_not_change_the_volume(conn, queue):
    """The same median is used to reject, to return and to compare with before_value."""
    def flooded(per_day):
        save(conn, [logged(1, 900)] + [logged(n, per_day) for n in range(2, 29)])
        queue.refresh("demo-shop", TODAY)
        return conn.execute("SELECT state FROM problems").fetchone()[0]

    flooded(3)
    (problem,) = queue.top("demo-shop", 10)
    queue.set_state(problem.id, ProblemState.REJECTED)
    assert conn.execute("SELECT rejected_measure FROM problems").fetchone()[0] == 3
    assert flooded(5) == "rejected"
    assert flooded(6) == "queued"
    verdict(conn, problem.id, "helped", 4.0)
    queue.set_state(problem.id, ProblemState.SOLVED)
    assert flooded(3) == "solved"
    assert flooded(4) == "queued"


def test_most_affected_calls_first_then_the_lower_id(conn, queue):
    rows = [logged(1, 5, "A"), logged(1, 9, "B"), logged(1, 5, "C")]
    assert found(conn, queue, rows)[0] == "B"
    tied = queue.top("demo-shop", 10)[1:]
    assert [p.id for p in tied] == sorted(p.id for p in tied) and set(names(tied)) == {"A", "C"}


def test_a_problem_that_is_gone_is_not_offered(conn, queue):
    assert found(conn, queue, [logged(1, 5)]) == ["KeyError"]
    assert found(conn, queue, []) == []


def one(conn, queue, count):
    """Save a day with this many logged errors, refresh, and give the only problem."""
    save(conn, [logged(1, count)])
    queue.refresh("demo-shop", TODAY)
    row = conn.execute("SELECT * FROM problems").fetchone()
    return row["id"], row["state"]


def test_a_rejected_problem_returns_at_twice_the_measure(conn, queue):
    problem, _ = one(conn, queue, 10)
    queue.set_state(problem, ProblemState.REJECTED)
    assert queue.top("demo-shop", 10) == []
    assert one(conn, queue, 19)[1] == "rejected"
    assert one(conn, queue, 20)[1] == "queued"


def verdict(conn, problem, kind, before_value, last_day="2026-01-14"):
    with transaction(conn):
        card = conn.execute(
            "INSERT INTO cards (app_id, problem_id, kind, evidence, fix, risk, status, created_at)"
            " VALUES ('demo-shop', ?, 'fix', 'e', 'f', 'low', 'closed', '2026-01-01T00:00:00Z')", (problem,),
        ).lastrowid
        conn.execute(
            "INSERT INTO verdicts (card_id, verdict, before_value, first_day, last_day, final, decided_at)"
            " VALUES (?, ?, ?, '2026-01-01', ?, 1, '2026-01-15T00:00:00Z')", (card, kind, before_value, str(last_day)))


def test_a_solved_problem_returns_at_the_value_before_the_fix(conn, queue):
    problem, _ = one(conn, queue, 10)
    verdict(conn, problem, "helped", 100.0)
    verdict(conn, problem, "helped", 1.0)     # the last one counts: 16 errors in the 16 days after it
    verdict(conn, problem, "no_change", 0.0)
    queue.set_state(problem, ProblemState.SOLVED)
    assert one(conn, queue, 15)[1] == "solved"
    assert one(conn, queue, 16)[1] == "queued"


def test_a_solved_problem_without_a_verdict_stays_solved(conn, queue):
    problem, _ = one(conn, queue, 10)
    queue.set_state(problem, ProblemState.SOLVED)
    assert one(conn, queue, 1000)[1] == "solved"


def rate_days(bad):
    return [calls(n, 90) for n in range(1, 29)] + [calls(n, 10 if n in bad else 0, error="boom") for n in bad]


def volume_days(bad):
    return [logged(n, 10) for n in bad]


def work_days(bad):
    return work(*bad)


def solve(conn, queue, rows, before_value):
    """A problem found in these rows, fixed, and judged up to the fourth day ago."""
    save(conn, rows)
    queue.refresh("demo-shop", TODAY)
    (problem,) = queue.top("demo-shop", 10)
    verdict(conn, problem.id, "helped", before_value, last_day=ago(4))
    queue.set_state(problem.id, ProblemState.SOLVED)


def state_after(conn, queue, rows):
    save(conn, rows)
    queue.refresh("demo-shop", TODAY)
    return conn.execute("SELECT state FROM problems").fetchone()[0]


KINDS = [
    # rows with the bug on given days, and the value of a bug that ran `length` days of 28
    pytest.param(rate_days, lambda length: length * 10 / (90 * 28 + 10 * length), id="error_rate"),
    pytest.param(volume_days, lambda length: length * 10 / 28, id="error_volume"),
    pytest.param(work_days, lambda length: 5.0, id="repeated_work"),
]


@pytest.mark.parametrize("length", [5, 10, 13])
@pytest.mark.parametrize("rows, value", KINDS)
def test_a_solved_problem_ignores_the_days_up_to_the_verdict(conn, queue, rows, value, length):
    old = list(range(length + 3, 3, -1))  # ends on the last judged day
    solve(conn, queue, rows(old), value(length))
    assert state_after(conn, queue, rows(old)) == "solved"
    assert state_after(conn, queue, rows(old + [3, 2, 1])) == "queued"


@pytest.mark.parametrize("rows, too_little", [
    (rate_days, [calls(n, 90) for n in (1, 2, 3)] + [calls(1, 4, error="boom")]),
    (volume_days, [logged(1, 4)]),
    (work_days, work(2, 1)),
])
def test_a_solved_problem_must_meet_the_entry_threshold_again(conn, queue, rows, too_little):
    solve(conn, queue, rows([9, 8, 7]), 0.001)
    assert state_after(conn, queue, too_little) == "solved"


def test_a_solved_problem_looks_back_28_days_at_most(conn, queue):
    solve(conn, queue, volume_days([10, 9, 8]), 1.0)
    save(conn, [logged(n, 10) for n in (31, 30, 29)], first=40, last=29)
    assert state_after(conn, queue, []) == "solved"


@pytest.mark.parametrize("state", [ProblemState.HAS_CARD, ProblemState.MANUAL])
def test_refresh_leaves_other_states(conn, queue, state):
    problem, _ = one(conn, queue, 10)
    queue.set_state(problem, state)
    assert one(conn, queue, 1000)[1] == state


def test_the_second_failed_fix_makes_it_manual(conn, queue):
    problem, _ = one(conn, queue, 10)
    queue.set_state(problem, ProblemState.QUEUED, failed_fix=True)
    assert queue.top("demo-shop", 1)[0].failed_fixes == 1
    queue.set_state(problem, ProblemState.QUEUED, failed_fix=True)
    assert tuple(conn.execute("SELECT state, failed_fixes FROM problems").fetchone()) == ("manual", 2)


def test_set_state_inside_the_transaction_of_the_caller(conn, queue):
    problem, _ = one(conn, queue, 10)
    with pytest.raises(RuntimeError):
        with transaction(conn):
            queue.set_state(problem, ProblemState.REJECTED)
            raise RuntimeError
    assert conn.execute("SELECT state FROM problems").fetchone()[0] == "queued"


def test_unknown_problem_and_application(queue):
    with pytest.raises(LookupError):
        queue.set_state(99, ProblemState.SOLVED)
    with pytest.raises(LookupError):
        queue.refresh("other-app", TODAY)


def test_the_write_lock_is_not_held_while_the_queue_computes(conn, queue, tmp_path, monkeypatch):
    from kazimiesh.signals import queue as module

    save(conn, [calls(1, 100), calls(1, 30, error="internal_error")])
    panel = connect(tmp_path / "db")
    panel.execute("PRAGMA busy_timeout = 0")
    computed = module._find

    def find(*arguments):
        with transaction(panel):  # raises while somebody else holds the lock
            pass
        return computed(*arguments)

    monkeypatch.setattr(module, "_find", find)
    queue.refresh("demo-shop", TODAY)
    (problem,) = queue.top("demo-shop", 5)
    queue.set_state(problem.id, ProblemState.REJECTED)
    queue.refresh("demo-shop", TODAY)
    panel.close()


def test_a_rejection_is_ranked_before_the_write_lock(conn, queue, tmp_path, monkeypatch):
    from kazimiesh.cards.store import SqliteCards
    from kazimiesh.core.types import CardDraft, CardKind, Decision, RejectReason, Risk
    from kazimiesh.signals import queue as module

    save(conn, [calls(1, 100), calls(1, 30, error="internal_error")])
    queue.refresh("demo-shop", TODAY)
    (problem,) = queue.top("demo-shop", 5)
    cards = SqliteCards(conn, queue, Settings(apps=(APP,)))
    card = cards.create("demo-shop", CardDraft(problem.id, CardKind.NEEDS_DATA, "e", None, None, None, "f",
                                               Risk.LOW, None), NOW)
    panel = connect(tmp_path / "db")
    panel.execute("PRAGMA busy_timeout = 0")
    computed = module._find

    def find(*arguments):
        with transaction(panel):  # raises while somebody else holds the lock
            pass
        return computed(*arguments)

    monkeypatch.setattr(module, "_find", find)
    cards.decide(card.id, Decision.NO, NOW, reason=RejectReason.NOT_WORTH_IT)
    row = conn.execute("SELECT state, rejected_measure FROM problems WHERE id = ?", (problem.id,)).fetchone()
    assert row[0] == ProblemState.REJECTED and row[1] > 0
    panel.close()


def recorded_more(conn, released, kind="needs_data", status="closed"):
    """The only problem has a card whose release is recorded."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO cards (app_id, problem_id, kind, evidence, fix, risk, status, created_at, release_day)"
            " VALUES ('demo-shop', 1, ?, 'e', 'f', 'low', ?, '2026-01-20T05:00:00Z', ?)",
            (kind, status, None if released is None else str(released)))


@pytest.mark.parametrize("last, wanted", [(6, []), (5, []), (4, ["op"])])
def test_after_a_card_that_asked_for_data_only_a_new_error_counts(conn, queue, last, wanted):
    rows = [calls(9, 100), calls(9, 10, error="internal_error")]
    assert found(conn, queue, rows) == ["op"]
    recorded_more(conn, ago(5))
    assert found(conn, queue, [*rows, calls(last, 1, error="internal_error")]) == wanted
    assert queue.without_new_data("demo-shop") == (frozenset() if wanted else {1})


def test_repeated_work_counts_as_new_only_when_it_repeats_again(conn, queue):
    old = [calls(n, 50, distinct=5) for n in (6, 5, 4)]
    assert found(conn, queue, old) == ["op"]
    recorded_more(conn, ago(4))
    assert found(conn, queue, [*old, calls(2, 5, distinct=5)]) == []
    assert found(conn, queue, [*old, calls(2, 9, distinct=5)]) == ["op"]


@pytest.mark.parametrize("changes", [
    {"released": None}, {"released": ago(5), "kind": "fix"}, {"released": ago(5), "status": "rejected"}])
def test_other_cards_do_not_make_the_queue_wait_for_data(conn, queue, changes):
    rows = [calls(9, 100), calls(9, 10, error="internal_error")]
    assert found(conn, queue, rows) == ["op"]
    recorded_more(conn, **changes)
    assert found(conn, queue, rows) == ["op"]


def test_a_newer_card_ends_the_waiting_for_data(conn, queue):
    rows = [calls(9, 100), calls(9, 10, error="internal_error")]
    assert found(conn, queue, rows) == ["op"]
    recorded_more(conn, ago(5))
    recorded_more(conn, None, kind="fix", status="rejected")
    assert found(conn, queue, rows) == ["op"]
