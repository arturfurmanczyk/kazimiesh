import json
from datetime import UTC, datetime, timedelta

import pytest

from kazimiesh.analytics.report import Filters, report
from kazimiesh.core.db import connect, utc_text

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


class Store:
    """Writes the rows a report reads, straight into a real database."""

    def __init__(self, conn):
        self.conn = conn
        self.problems = 0

    def add(self, table, **values):
        names = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        return self.conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", tuple(values.values())).lastrowid

    def card(self, *, app="shop", kind="fix", confidence="high", days=1, version="v1", rating=None, decision=None,
             reason="wrong_cause", verdict=None, cost=None):
        self.problems += 1
        at = utc_text(NOW - timedelta(days=days))
        problem = self.add("problems", app_id=app, fingerprint=str(self.problems), kind="error_volume",
                           first_seen=at[:10])
        card = self.add("cards", app_id=app, problem_id=problem, kind=kind, evidence="SECRET-CARD", fix="SECRET-CARD",
                        cause="c" if kind == "fix" else None, confidence=confidence if kind == "fix" else None,
                        risk="low", created_at=at)
        if version:
            diagnosis = self.diagnosis(app=app, days=days, version=version, card=card, reason=f"card_{kind}")
            if cost is not None:
                self.call(cost, app=app, days=days, diagnosis=diagnosis)
        for value in [rating] if isinstance(rating, str) else rating or ():
            self.add("cause_ratings", card_id=card, rating=value, rated_at=at, note="SECRET-NOTE")
        if decision:
            self.add("decisions", card_id=card, decision=decision, reason=reason if decision == "no" else None,
                     decided_at=utc_text(NOW - timedelta(days=days - 0.5)))
        if verdict:
            self.add("verdicts", card_id=card, verdict=verdict, first_day=at[:10], last_day=at[:10], final=1,
                     decided_at=at)
        return card

    def diagnosis(self, *, app="shop", days=1, version="v1", card=None, reason=None, ended=True, problem=1):
        at = utc_text(NOW - timedelta(days=days))
        return self.add("diagnoses", app_id=app, problem_id=problem, slot=at, started_at=at, ended_at=at if ended else None,
                        engine_version=version, reason=reason, card_id=card, calls=1)

    def call(self, microusd, *, app="shop", days=1, diagnosis=None, repair=None):
        self.add("model_calls", app_id=app, model="m", input_tokens=1, output_tokens=1, cost_microusd=microusd,
                 called_at=utc_text(NOW - timedelta(days=days)), diagnosis_id=diagnosis, repair_id=repair)

    def repair(self, card, *, days=1, version="v1", reason="ready", attempts=1, rejections=0, finished=True):
        at = utc_text(NOW - timedelta(days=days))
        return self.add("repairs", card_id=card, order_id=0, started_at=at, finished_at=at if finished else None,
                        reason=reason, attempts=attempts, engine_version=version, review_rejections=rejections)


@pytest.fixture
def store(tmp_path):
    conn = connect(tmp_path / "p.db")
    yield Store(conn)
    conn.close()


def of(store, **filters):
    return report(store.conn, Filters(**filters), NOW)


def test_an_empty_database_has_no_data_not_zeros(store):
    found = of(store)
    for part in ("accuracy", "decisions", "verdicts", "costs", "workshop"):
        assert found[part] is None, part
    assert found["stops"]["without_card"] is None
    assert found["stops"]["days_to_decision"] is None
    assert found["progress"] == {"of": 10, "needed": 6, "cards": 0, "rated": 0, "right": 0, "state": "pending"}


def test_nothing_rejected_is_a_zero_once_there_are_cards(store):
    store.card()
    found = of(store)
    assert found["decisions"]["no"] == 0 and found["decisions"]["waiting"] == 1
    assert found["accuracy"]["all"] == {"right": 0, "rated": 0, "share": None}
    assert found["verdicts"] is None  # nothing was measured


def test_under_ten_ratings_there_is_no_percentage(store):
    for rating in ["yes"] * 8 + ["no"]:
        store.card(rating=rating)
    assert of(store)["accuracy"]["all"] == {"right": 8, "rated": 9, "share": None}
    store.card(rating="yes")
    assert of(store)["accuracy"]["all"] == {"right": 9, "rated": 10, "share": 90}


def test_the_last_rating_counts_and_unknown_is_not_a_rating(store):
    store.card(rating=["no", "yes"])
    store.card(rating=["yes", "unknown"])
    found = of(store)["accuracy"]
    assert found["all"] == {"right": 1, "rated": 1, "share": None}
    assert found["unknown"] == 1


def test_cards_that_ask_for_data_and_demo_cards_are_not_judged(store):
    store.card(kind="needs_data", rating="yes")
    store.card(app="demo-shop", rating="yes")
    store.card(rating="no")
    assert of(store)["accuracy"]["all"] == {"right": 0, "rated": 1, "share": None}
    assert of(store)["progress"]["cards"] == 1
    in_demo = report(store.conn, Filters(), NOW, count_demo=True)
    assert in_demo["accuracy"]["all"]["rated"] == 2


def test_accuracy_by_confidence_and_application(store):
    store.card(confidence="low", rating="no")
    store.card(confidence="high", app="blog", rating="yes")
    found = of(store)["accuracy"]
    assert found["by_confidence"]["low"] == {"right": 0, "rated": 1, "share": None}
    assert found["by_confidence"]["medium"] == {"right": 0, "rated": 0, "share": None}
    assert set(found["by_app"]) == {"shop", "blog"}


@pytest.mark.parametrize("ratings,state", [
    (["yes"] * 6, "reached"), (["no"] * 4 + ["yes"] * 5, "pending"), (["no"] * 5, "missed"),
    (["no"] * 5 + ["yes"] * 5 + ["yes"] * 3, "missed"),  # only the first ten count
])
def test_progress_to_six_of_the_first_ten(store, ratings, state):
    for number, rating in enumerate(ratings):
        store.card(rating=rating, days=100 - number)
    found = of(store)["progress"]
    assert found["state"] == state and found["cards"] == min(len(ratings), 10)


def test_progress_does_not_change_with_the_filters(store):
    store.card(rating="yes", days=200)
    assert of(store, days=30)["progress"]["right"] == 1
    assert of(store, app="other")["progress"]["right"] == 1


def test_decisions_reasons_and_verdicts(store):
    store.card(decision="yes", verdict="helped")
    store.card(decision="no", reason="not_worth_it")
    store.card(decision="later")
    store.card()
    found = of(store)
    assert {k: found["decisions"][k] for k in ("cards", "yes", "no", "later", "waiting")} == \
        {"cards": 4, "yes": 1, "no": 1, "later": 1, "waiting": 1}
    assert found["decisions"]["reasons"]["not_worth_it"] == 1
    assert found["verdicts"]["helped"] == 1 and found["verdicts"]["worse"] == 0
    assert found["stops"]["days_to_decision"] == 0.5


def test_a_yes_of_the_rules_is_not_counted_as_the_owners(store):
    card = store.card(decision="yes")
    store.add("automatic_decisions", app_id="shop", card_id=card, change_id=None, result="passed", rules="{}",
              engine_version="v", decided_at=utc_text(NOW))
    found = of(store)
    assert (found["decisions"]["yes"], found["decisions"]["by_rules"], found["decisions"]["waiting"]) == (0, 1, 0)
    assert found["stops"]["days_to_decision"] is None


def test_the_filters_of_period_application_and_version(store):
    store.card(days=1, version="v2")
    store.card(days=100, app="blog", version="v1")
    store.card(days=1, version=None)  # from before the version was written
    assert of(store)["decisions"]["cards"] == 3
    assert of(store, days=30)["decisions"]["cards"] == 2
    assert of(store, app="blog")["decisions"]["cards"] == 1
    assert of(store, version="v2")["decisions"]["cards"] == 1
    assert of(store, version="unknown")["decisions"]["cards"] == 1
    assert [v["version"] for v in of(store)["versions"]] == ["v1", "v2"]
    assert of(store)["apps"] == ["blog", "shop"]


def test_costs_of_a_diagnosis_a_card_and_a_fix_that_helped(store):
    card = store.card(cost=200_000, verdict="helped")
    store.card(cost=100_000)
    idle = store.diagnosis(reason="refusal")
    store.call(300_000, diagnosis=idle)
    store.call(400_000, repair=store.repair(card))
    found = of(store)["costs"]
    assert found == {"total_usd": 1.0, "ideas_usd": None, "diagnosis_usd": 0.2, "card_usd": 0.3, "helped_usd": 1.0}


def test_no_helpful_fix_gives_no_cost_of_one(store):
    store.card(cost=200_000)
    assert of(store)["costs"]["helped_usd"] is None


def test_where_it_stops(store):
    store.diagnosis(reason="too_small")
    store.diagnosis(reason="too_small", problem=2)
    store.diagnosis(reason="budget_reached", ended=False, problem=3)
    store.diagnosis(reason="interrupted", ended=False)
    store.diagnosis(days=1, ended=False)  # the process died: nothing was written
    store.diagnosis(days=0, ended=False)  # under way now
    store.add("runs", job="week", started_at=utc_text(NOW), finished_at=utc_text(NOW), failure="no_data")
    found = of(store)["stops"]
    assert found["without_card"] == {"budget_reached": 1, "too_small": 2}
    assert found["interrupted"] == 2
    assert found["failed_runs"] == {"week: no_data": 1}
    assert of(store, app="shop")["stops"]["failed_runs"] is None  # runs are not of one application


def test_the_workshop(store):
    card = store.card()
    store.repair(card, reason="review_rejected", attempts=3, rejections=3)
    store.repair(card, reason="ready", attempts=1)
    store.repair(card, days=2, reason=None, finished=False)
    found = of(store)["workshop"]
    assert (found["runs"], found["attempts"], found["review_rejections"], found["interrupted"]) == (3, 5, 3, 1)
    assert found["outcomes"] == {"ready": 1, "review_rejected": 1}
    assert found["rollbacks"] == 0


def test_no_text_of_a_card_or_note_is_in_the_report(store):
    store.card(rating="no", decision="no")
    written = json.dumps(report(store.conn, Filters(), NOW, count_demo=True))
    assert "SECRET" not in written


def test_diagnoses_from_before_the_update_are_not_counted_as_without_a_card(store):
    store.diagnosis(version=None)  # ended, no reason, no card: nothing was written down then
    assert of(store)["stops"]["without_card"] == {}


def test_tries_at_one_problem_in_one_week_count_once_and_not_after_a_card(store):
    store.diagnosis(reason="model_status_529", ended=False)
    store.diagnosis(reason="model_status_529", ended=False)
    assert of(store)["stops"]["without_card"] == {"model_status_529": 1}
    store.card()  # the same problem number in the same week gave its card in the end
    assert of(store)["stops"]["without_card"] == {}


def test_the_cost_of_a_diagnosis_leaves_out_those_whose_calls_are_not_linked(store):
    for _ in range(20):
        store.diagnosis(version=None, reason=None)
        store.call(10_000)
    store.call(300_000, diagnosis=store.diagnosis(reason="refusal"))
    assert of(store)["costs"]["diagnosis_usd"] == 0.3


def test_the_workshop_costs_go_with_the_version_that_made_the_card(store):
    card = store.card(version="v1", cost=100_000, verdict="helped")
    store.call(400_000, repair=store.repair(card, version="v2"))
    assert of(store, version="v1")["costs"]["helped_usd"] == 0.5
    assert of(store, version="v2")["costs"] is None


def test_a_rollback_counts_in_the_period_in_which_it_happened(store):
    card = store.card(days=100)
    store.repair(card, days=10)
    change = store.add("changes", app_id="shop", commit_id="a" * 40, base_commit="b" * 40, card_id=card, files="[]",
                       tests_passed=1, review_passed=1, author_model="m", reviewer_model="n", has_migration=0,
                       risk="low", path="p", diff="d", review="r", saved_at=utc_text(NOW - timedelta(days=10)))
    store.add("release_steps", change_id=change, step="rolled_back", recorded_at=utc_text(NOW - timedelta(days=10)))
    assert of(store, days=30)["workshop"]["rollbacks"] == 1


def test_days_to_release_end_with_the_deployment_that_was_not_put_off(store):
    card = store.card(days=20)
    change = store.add("changes", app_id="shop", commit_id="a" * 40, base_commit="b" * 40, card_id=card, files="[]",
                       tests_passed=1, review_passed=1, author_model="m", reviewer_model="n", has_migration=0,
                       risk="low", path="p", diff="d", review="r", saved_at=utc_text(NOW - timedelta(days=19)))
    for step, days in (("merging", 18), ("merged", 18), ("deployed", 18), ("merged", 18), ("deployed", 15), ("healthy", 15)):
        store.add("release_steps", change_id=change, step=step, recorded_at=utc_text(NOW - timedelta(days=days)))
    assert "'days_to_release': 5" in str(of(store, days=30))


def test_the_report_counts_ideas_apart_from_diagnoses(store):
    store.card(cost=200_000, verdict="helped")
    store.add("model_calls", app_id="shop", model="m", input_tokens=1, output_tokens=1, cost_microusd=300_000,
              called_at=utc_text(NOW), idea_id=1)
    store.add("reservations", app_id="shop", cost_microusd=100_000, called_at=utc_text(NOW), idea_id=1)
    assert of(store)["costs"] == {"total_usd": 0.6, "ideas_usd": 0.4, "diagnosis_usd": 0.2, "card_usd": 0.2,
                                  "helped_usd": 0.2}


def test_ideas_alone_are_costs_and_no_cost_of_a_fix(store):
    store.add("model_calls", app_id="shop", model="m", input_tokens=1, output_tokens=1, cost_microusd=300_000,
              called_at=utc_text(NOW), idea_id=1)
    assert of(store)["costs"] == {"total_usd": 0.3, "ideas_usd": 0.3, "diagnosis_usd": None, "card_usd": None,
                                  "helped_usd": None}
