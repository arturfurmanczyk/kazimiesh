"""A weekly run that did nothing is not done: it is tried again, within limits."""

import logging
from datetime import UTC, datetime, timedelta

import pytest
from loop_helpers import Shop, search_fix
from service_helpers import environment

from kazimiesh import service
from kazimiesh.core.db import connect
from kazimiesh.core.export import parse_export
from kazimiesh.demo.model import ScriptedModel
from kazimiesh.diagnosis.model import ModelError
from kazimiesh.signals.store import SqliteSignals

MONDAY = datetime(2026, 3, 2, 5, 0, 5, tzinfo=UTC)


class Down(ScriptedModel):
    def turn(self, request):
        raise ModelError("status_529", service_down=True)


@pytest.fixture
def week(tmp_path, monkeypatch):
    env = environment(tmp_path)
    conn = connect(tmp_path / "kazimiesh.db")
    model = [ScriptedModel({"search.query": search_fix()})]
    monkeypatch.setattr(service.anthropic, "Anthropic", lambda **options: None)
    monkeypatch.setattr(service, "ClaudeModel", lambda *args, **options: model[0])

    class Week:
        now = MONDAY

        def __init__(self):
            self.conn = conn

        def use(self, other):
            model[0] = other

        def collect(self):
            SqliteSignals(conn).save("demo-shop", parse_export(Shop().fetch(self.now.date())), self.now)

        def run(self):
            return service.run_job("week", env, lambda: self.now)

        def due(self, after=timedelta()):
            config = service.load_config(env)
            return service.is_due(conn, "week", config.settings, self.now + after)

        def cards(self):
            return conn.execute("SELECT count(*) FROM cards").fetchone()[0]

    yield Week()
    conn.close()


def not_done(week, reason, caplog):
    with caplog.at_level(logging.WARNING, "kazimiesh"):
        assert week.run() == service.FAILED
    assert reason in caplog.text
    assert not week.due(timedelta(minutes=59))  # at most once an hour
    assert week.due(timedelta(hours=1))


def test_a_run_before_the_first_data_is_not_done(week, caplog):
    not_done(week, "no_data", caplog)
    week.now += timedelta(hours=1)
    week.collect()
    assert week.run() == service.OK and week.cards() == 1
    assert not week.due(timedelta(days=6))


def test_a_run_stopped_by_an_unavailable_model_is_not_done(week, caplog):
    week.collect()
    week.use(Down({}))
    not_done(week, "model_unavailable", caplog)


def test_a_run_in_which_an_application_failed_is_not_done(week, caplog, monkeypatch):
    week.collect()
    monkeypatch.setattr("kazimiesh.nightly.CodeReader", None)  # any failure outside one problem
    not_done(week, "diagnosis_failed", caplog)


def test_after_24_tries_it_waits_for_the_next_week(week, caplog):
    for number in range(24):
        assert week.due(), number
        with caplog.at_level(logging.ERROR, "kazimiesh"):
            assert week.run() == service.FAILED
        week.now += timedelta(hours=1)
    assert "given up" in caplog.text
    assert not week.due() and not week.due(timedelta(days=5))
    assert week.due(timedelta(days=6, hours=1))  # the next Monday


def test_a_run_that_was_killed_is_tried_again(week):
    service._start(week.conn, "week", week.now)  # a row without an end is what a kill leaves
    assert not week.due(timedelta(minutes=59))
    assert week.due(timedelta(hours=1))


def test_a_week_stopped_by_the_budget_waits_for_a_run_by_hand(week, tmp_path, caplog):
    settings = tmp_path / "settings.yaml"
    plain = settings.read_text(encoding="utf-8")
    settings.write_text(plain + "monthly_limit_usd: 0\n", encoding="utf-8")
    week.collect()
    with caplog.at_level(logging.WARNING, "kazimiesh"):
        assert week.run() == service.FAILED
    assert "budget_reached" in caplog.text and "python -m kazimiesh week" in caplog.text
    assert week.cards() == 0
    assert not week.due(timedelta(hours=1)) and not week.due(timedelta(days=5))  # no retry on its own
    assert week.due(timedelta(days=7))
    settings.write_text(plain, encoding="utf-8")  # the limit is raised
    week.now += timedelta(minutes=10)
    assert week.run() == service.OK and week.cards() == 1
