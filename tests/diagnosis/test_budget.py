from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from platnerz.core.db import connect
from platnerz.diagnosis.budget import Budget, BudgetReached
from platnerz.diagnosis.model import ModelError, Reply, Request, Usage

NOW = datetime(2026, 1, 31, 2, tzinfo=UTC)
REQUEST = Request("s", (), [], 100)  # at most 1000 for output; 1000 prompt tokens cost at most 2500


class Fake:
    name = "claude-sonnet-5-6"

    def __init__(self, result):
        self.result = result
        self.calls = 0

    def turn(self, request):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def reply(**usage):
    return Reply([], (), "end_turn", Usage(**(dict(input_tokens=1000, output_tokens=100) | usage)))


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "platnerz.db")
    yield connection
    connection.close()


def call(budget, model, now=NOW):
    return budget.call(model, REQUEST, prompt_tokens=1000, app_id="demo-shop", problem_id=7, now=now)


def rows(conn):
    return [tuple(row)[1:] for row in conn.execute("SELECT * FROM model_calls ORDER BY id")]


def test_every_call_is_written(conn):
    model = Fake(reply(cache_write_tokens=10, cache_read_tokens=10))
    assert call(Budget(conn, Decimal(1)), model) is model.result
    assert rows(conn) == [
        ("demo-shop", 7, "claude-sonnet-5-6", 1020, 100, 3026, "2026-01-31T02:00:00Z")]


def test_refuses_when_the_next_call_could_pass_the_limit(conn):
    model = Fake(reply())
    call(Budget(conn, Decimal("0.0035")), model)  # exactly the highest cost is allowed
    with pytest.raises(BudgetReached):
        call(Budget(conn, Decimal("0.006499")), model)
    assert model.calls == 1
    call(Budget(conn, Decimal("0.0065")), model)
    assert model.calls == 2


def test_a_limit_of_zero_stops_everything(conn):
    model = Fake(reply())
    with pytest.raises(BudgetReached):
        call(Budget(conn, Decimal(0)), model)
    assert model.calls == 0


def test_the_month_is_counted_in_utc(conn):
    budget = Budget(conn, Decimal(1))
    call(budget, Fake(reply()), NOW)
    assert budget.spent(NOW) == 3000
    assert budget.spent(datetime(2026, 2, 1, tzinfo=UTC)) == 0
    assert budget.spent(datetime(2025, 1, 31, tzinfo=UTC)) == 0
    # Already February in Warsaw, still January in UTC.
    assert budget.spent(datetime(2026, 2, 1, 0, 30, tzinfo=timezone(timedelta(hours=1)))) == 3000


def test_a_failed_call_without_cost_is_not_written(conn):
    with pytest.raises(ModelError):
        call(Budget(conn, Decimal(1)), Fake(ModelError("status_529")))
    assert rows(conn) == []


def test_a_lost_answer_counts_at_its_highest_cost(conn):
    budget = Budget(conn, Decimal(1))
    with pytest.raises(ModelError):
        call(budget, Fake(ModelError("connection", maybe_billed=True)))
    assert budget.spent(NOW) == 3500


@pytest.mark.parametrize("error", [KeyboardInterrupt(), AttributeError("x")])
def test_an_unexpected_end_counts_at_the_highest_cost(conn, error):
    class Broken(Fake):
        def turn(self, request):
            raise error

    budget = Budget(conn, Decimal(1))
    with pytest.raises(type(error)):
        call(budget, Broken(None))
    assert budget.spent(NOW) == 3500


def test_a_cost_that_cannot_be_written_stops_the_work(conn):
    conn.execute("CREATE TRIGGER full BEFORE INSERT ON model_calls BEGIN SELECT RAISE (ABORT, 'x'); END")
    with pytest.raises(BudgetReached, match="cost_not_written"):
        call(Budget(conn, Decimal(1)), Fake(reply()))


def test_the_limit_must_be_a_real_amount(conn):
    for wrong in (Decimal("NaN"), Decimal(-1), Decimal("Infinity")):
        with pytest.raises(ValueError):
            Budget(conn, wrong)
