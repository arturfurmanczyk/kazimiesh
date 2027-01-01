from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from kazimiesh.core.db import SCHEMA_VERSION, connect, transaction
from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.settings import load_settings
from kazimiesh.diagnosis.budget import Budget, BudgetReached
from kazimiesh.diagnosis.model import ModelError, Price, Reply, Request, Usage
from kazimiesh.growth.store import SqliteIdeas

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
    connection = connect(tmp_path / "kazimiesh.db")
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
        ("demo-shop", 7, "claude-sonnet-5-6", 1020, 100, 3026, "2026-01-31T02:00:00Z", None, None, None)]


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


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(1), AttributeError("x")])
def test_an_unexpected_end_counts_at_the_highest_cost(conn, error):
    class Broken(Fake):
        def turn(self, request):
            raise error

    budget = Budget(conn, Decimal(1))
    with pytest.raises(type(error)):
        call(budget, Broken(None))
    assert budget.spent(NOW) == 3500


def refuse_rows(conn):
    conn.execute("CREATE TRIGGER full BEFORE INSERT ON model_calls BEGIN SELECT RAISE (ABORT, 'x'); END")


def test_nothing_is_paid_when_its_cost_could_not_be_written(conn, tmp_path):
    model = Fake(reply())
    conn.execute("PRAGMA busy_timeout = 10")
    other = connect(tmp_path / "kazimiesh.db")
    with transaction(other), pytest.raises(BudgetReached, match="cost_not_written"):
        call(Budget(conn, Decimal(1)), model)
    other.close()
    refuse_rows(conn)
    with pytest.raises(BudgetReached, match="cost_not_written"):
        call(Budget(conn, Decimal(1)), model)
    assert model.calls == 0


def test_the_trial_before_a_call_leaves_nothing(conn):
    with pytest.raises(ModelError):
        call(Budget(conn, Decimal(1)), Fake(ModelError("status_400")))
    assert rows(conn) == [] and conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_the_trial_keeps_the_version_of_a_newer_database(conn):
    conn.execute("PRAGMA user_version = 99")
    call(Budget(conn, Decimal(1)), Fake(reply()))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 99


def test_a_signal_while_the_cost_is_written_does_not_lose_it(conn, monkeypatch):
    budget = Budget(conn, Decimal(1))
    real = budget._insert
    calls = []

    def interrupted(*booking):
        calls.append(1)
        real(*booking)
        if len(calls) == 2:  # the first is the trial
            raise SystemExit(143)

    monkeypatch.setattr(budget, "_insert", interrupted)
    with pytest.raises(SystemExit):
        call(budget, Fake(reply()))
    assert len(rows(conn)) == 1


def test_a_database_that_breaks_during_the_call_stops_the_work(conn):
    class Breaking(Fake):
        def turn(self, request):
            refuse_rows(conn)
            return super().turn(request)

    with pytest.raises(BudgetReached, match="cost_not_written"):
        call(Budget(conn, Decimal(1)), Breaking(reply()))


def test_a_call_belongs_to_the_month_in_which_it_is_made(conn):
    seconds = [1000.0]
    budget = Budget(conn, Decimal("0.004"), clock=lambda: seconds[0])
    late = datetime(2026, 1, 31, 23, 59, tzinfo=UTC)
    call(budget, Fake(reply()), late)
    seconds[0] += 120
    call(budget, Fake(reply()), late)  # the limit of January does not count any more
    assert [row[-4] for row in rows(conn)] == ["2026-01-31T23:59:00Z", "2026-02-01T00:01:00Z"]
    assert budget.booked == 2


def test_the_limit_must_be_a_real_amount(conn):
    for wrong in (Decimal("NaN"), Decimal(-1), Decimal("Infinity")):
        with pytest.raises(ValueError):
            Budget(conn, wrong)


def test_a_process_killed_during_a_call_has_the_cost_counted(conn, tmp_path):
    """The cost is reserved and committed before the call, so that even SIGKILL cannot hide it."""
    seen = []

    class Looking(Fake):
        def turn(self, request):
            other = connect(tmp_path / "kazimiesh.db")  # what would be left if the process died now
            seen.append((Budget(other, Decimal(1)).spent(NOW), Budget(other, Decimal(1)).last_calls("demo-shop", NOW)))
            other.close()
            return super().turn(request)

    budget = Budget(conn, Decimal(1))
    call(budget, Looking(reply()))
    assert seen == [(3500, {7: NOW})]
    assert budget.spent(NOW) == 3000  # settled at the true cost
    assert conn.execute("SELECT count(*) FROM reservations").fetchone()[0] == 0


def test_a_free_failure_leaves_no_reservation(conn):
    budget = Budget(conn, Decimal(1))
    with pytest.raises(ModelError):
        call(budget, Fake(ModelError("status_529")))
    assert budget.spent(NOW) == 0


class OwnPrice(Fake):
    name = "maker/model-1.0"
    price = Price(Decimal(1), Decimal("1.25"), Decimal(1), Decimal(2))


def test_a_model_with_a_price_of_its_own_keeps_the_limit(conn):
    # At most 1000 * 1.25 + 100 * 2.
    with pytest.raises(BudgetReached):
        call(Budget(conn, Decimal("0.001449")), OwnPrice(reply()))
    budget = Budget(conn, Decimal("0.00145"))
    call(budget, OwnPrice(reply()))
    assert budget.spent(NOW) == 1200


def test_what_the_service_charged_is_booked(conn):
    budget = Budget(conn, Decimal(1))
    call(budget, OwnPrice(reply(billed_microusd=7)))
    assert budget.spent(NOW) == 7


def own_budget(conn, limit="10"):
    return Budget(conn, Decimal(limit), own_app="kazimiesh")


def spend(conn, app_id, usd, at="2026-01-05T02:00:00Z", table="model_calls"):
    names = "app_id, problem_id, cost_microusd, called_at"
    more = (", model, input_tokens, output_tokens", ", 'm', 1, 1") if table == "model_calls" else ("", "")
    conn.execute(f"INSERT INTO {table} ({names}{more[0]}) VALUES (?, 1, ?, ?{more[1]})", (app_id, int(usd * 1_000_000), at))


def own_call(budget, model):
    return budget.call(model, REQUEST, prompt_tokens=1000, app_id="kazimiesh", problem_id=1, now=NOW)


def test_kazimiesh_itself_has_two_dollars_of_the_ten(conn):
    model = Fake(reply())
    spend(conn, "kazimiesh", 1)
    spend(conn, "kazimiesh", 0.9965, table="reservations")  # a call that never came back counts
    own_call(own_budget(conn), model)  # exactly to the limit
    with pytest.raises(BudgetReached, match="^own_budget_reached$"):
        own_call(own_budget(conn), model)
    assert model.calls == 1
    call(own_budget(conn), model)  # the others go on


def test_what_the_others_and_other_months_cost_is_not_its_own(conn):
    spend(conn, "demo-shop", 7)
    spend(conn, "kazimiesh", 2, at="2025-12-31T23:00:00Z")
    own_call(own_budget(conn), Fake(reply()))


def test_its_costs_count_in_the_limit_of_all(conn):
    spend(conn, "kazimiesh", 1.9)
    for one in (call, own_call):
        with pytest.raises(BudgetReached, match="^budget_reached$"):
            one(own_budget(conn, "1.9"), Fake(reply()))


PROJECTS = with_profiles(load_settings("""\
apps:
  - id: demo-shop
    name: Demo shop
    project: demo
    source: {host: demo.example, user: kazimiesh}
    code_path: code
  - id: other-shop
    name: Other shop
    source: {host: demo.example, user: kazimiesh}
    code_path: code
"""), {"demo": "name: Demo\ngoal: Orders.\nmonthly_limit_usd: 2\n"})


def idea(conn, app_id="demo-shop"):
    return SqliteIdeas(conn, PROJECTS).create(app_id, "Words.", NOW)


def spend_on(conn, usd, *, idea_id=None, repair_id=None, table="model_calls"):
    found = conn.execute("SELECT app_id FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    values = {"app_id": found[0] if found else "demo-shop", "cost_microusd": int(Decimal(usd) * 1_000_000),
              "called_at": "2026-01-02T00:00:00Z", "idea_id": idea_id, "repair_id": repair_id}
    if table == "model_calls":
        values |= {"model": "m", "input_tokens": 1, "output_tokens": 1}
    names, marks = ", ".join(values), ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values()))


def ask(conn, idea):
    model = Fake(reply())
    Budget.of(conn, PROJECTS, idea=idea).call(
        model, REQUEST, prompt_tokens=1000, app_id=idea.app_id, problem_id=None, now=NOW)


def test_ideas_have_a_limit_of_their_own(conn):
    other = idea(conn, "other-shop")
    spend_on(conn, "2.999", idea_id=other.id)
    spend_on(conn, "4", repair_id=1)
    with pytest.raises(BudgetReached, match="growth_budget_reached"):
        ask(conn, other)
    call(Budget.of(conn, PROJECTS), Fake(reply()))  # a diagnosis still goes on


def test_all_ideas_together_stay_within_the_limit(conn):
    demo, other = idea(conn), idea(conn, "other-shop")
    spend_on(conn, "1.5", idea_id=demo.id)
    spend_on(conn, "1.499", idea_id=other.id)
    with pytest.raises(BudgetReached, match="growth_budget_reached"):
        ask(conn, other)


def test_a_profile_can_lower_the_limit_of_its_project(conn):
    demo, other = idea(conn), idea(conn, "other-shop")
    spend_on(conn, "1.999", idea_id=demo.id)
    with pytest.raises(BudgetReached, match="growth_budget_reached"):
        ask(conn, demo)
    ask(conn, other)  # the other project has its own


def test_reservations_count_against_the_limit_of_ideas(conn):
    demo = idea(conn)
    spend_on(conn, "1.999", idea_id=demo.id, table="reservations")
    with pytest.raises(BudgetReached, match="growth_budget_reached"):
        ask(conn, demo)


def test_the_shared_limit_holds_for_ideas_too(conn):
    demo = idea(conn)
    spend_on(conn, "9.999", repair_id=1)
    with pytest.raises(BudgetReached, match="^budget_reached$"):
        ask(conn, demo)


def test_the_call_of_an_idea_is_written_with_it(conn):
    demo = idea(conn)
    ask(conn, demo)
    assert conn.execute("SELECT idea_id, problem_id FROM model_calls").fetchone()[:2] == (demo.id, None)
    assert conn.execute("SELECT count(*) FROM reservations").fetchone()[0] == 0


def test_an_unanswered_call_of_an_idea_stays_counted_with_it(conn):
    demo = idea(conn)
    with pytest.raises(ModelError):
        Budget.of(conn, PROJECTS, idea=demo).call(
            Fake(ModelError("timeout", maybe_billed=True)), REQUEST, prompt_tokens=1000, app_id="demo-shop",
            problem_id=None, now=NOW)
    assert conn.execute("SELECT idea_id FROM model_calls").fetchone()[0] == demo.id


def test_the_limit_of_a_project_follows_its_parts_as_they_are_now(conn):
    alone = with_profiles(load_settings("""\
apps:
  - id: demo-shop
    name: Demo shop
    source: {host: demo.example, user: kazimiesh}
    code_path: code
"""), {})
    earlier = SqliteIdeas(conn, alone).create("demo-shop", "Words.", NOW)  # before it had a project
    spend_on(conn, "1.999", idea_id=earlier.id)
    with pytest.raises(BudgetReached, match="growth_budget_reached"):
        ask(conn, earlier)
