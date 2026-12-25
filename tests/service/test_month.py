"""Weeks with an application that is broken and a model that fails: nothing is paid without end."""

from collections import Counter
from datetime import UTC, date, datetime, time, timedelta

import pytest
from loop_helpers import search_fix
from service_helpers import SETTINGS, environment

from kazimiesh import nightly, service
from kazimiesh.core.db import connect
from kazimiesh.demo.model import ScriptedModel
from kazimiesh.demo.world import calls, export
from kazimiesh.diagnosis.model import ModelError
from kazimiesh.signals.collect import FetchError

FIRST = date(2026, 3, 2)  # a Monday
TWO_APPS = SETTINGS + """\
  - id: broken-shop
    name: Broken shop
    source: {host: broken-shop.invalid, user: kazimiesh}
    code_path: broken
max_open_cards: 40
problems_per_diagnosis: 5
monthly_limit_usd: 100
"""


class Flaky(ScriptedModel):
    """Every `every`-th turn the service is down; `doomed` operations never get an answer."""

    def __init__(self, operations, *, every=0, doomed=(), billed=True):
        super().__init__({name: search_fix() for name in operations})
        self.every, self.doomed, self.billed, self.turns = every, doomed, billed, 0

    def turn(self, request):
        self.turns += 1
        message = request.messages[0]["content"]
        if (self.every and self.turns % self.every == 0) or any(f'"{n}"' in message for n in self.doomed):
            raise ModelError("timeout", maybe_billed=self.billed, service_down=True)
        return super().turn(request)


class Messages:
    """Sending fails the first time."""

    def __init__(self):
        self.asked, self.sent = 0, []

    def cards_waiting(self, count, panel_url):
        self.asked += 1
        if self.asked == 1:
            return False
        self.sent.append(count)
        return True

    def releases_waiting(self, count, panel_url):
        return True


class World:
    def __init__(self, folder, monkeypatch, operations, **flaky):
        self.operations = [f"op{n:02}" for n in range(operations)]
        self.env = environment(folder)
        (folder / "settings.yaml").write_text(TWO_APPS, encoding="utf-8")
        self.config = service.load_config(self.env)
        self.conn = connect(folder / "kazimiesh.db")
        self.model = Flaky(self.operations, **flaky)
        self.messages = Messages()
        self.now = datetime.combine(FIRST, time(5, 30), UTC)  # just after the weekly time
        monkeypatch.setattr(service.anthropic, "Anthropic", lambda **options: None)
        monkeypatch.setattr(service, "ClaudeModel", lambda *args, **options: self.model)
        monkeypatch.setattr(service, "notifier", lambda env: self.messages)

    def rows(self, day):
        rows = []
        for name in self.operations:
            rows += calls(day, name, 270) + calls(day, name, 30, "internal_error")
        return rows

    def fetch_of(self, app):
        def fetch():
            if app.id != "demo-shop":
                raise FetchError("exit_255")
            return export(self.now.date(), 35, self.rows)

        return fetch

    def night(self):
        nightly.night(self.config.settings, self.conn, self.fetch_of, self.now, notifier=self.messages)

    def pass_hours(self, hours):
        for _ in range(hours):
            if self.now.hour == 2 or not self.count("fetches"):
                self.night()
            if service.is_due(self.conn, "week", self.config.settings, self.now):
                service.run_job("week", self.env, lambda: self.now)
            self.now += timedelta(hours=1)

    def count(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def most_paid_tries(self):
        row = self.conn.execute(
            "SELECT max(n) FROM (SELECT count(*) AS n FROM diagnoses WHERE calls > 0"
            " GROUP BY problem_id, slot)"
        ).fetchone()
        return row[0]

    def cards_per_week(self):
        dates = self.conn.execute("SELECT created_at FROM cards").fetchall()
        return Counter((date.fromisoformat(row[0][:10]) - FIRST).days // 7 for row in dates)


@pytest.fixture
def world(tmp_path, monkeypatch):
    made = []

    def start(operations, **flaky):
        made.append(World(tmp_path, monkeypatch, operations, **flaky))
        return made[-1]

    yield start
    for each in made:
        each.conn.close()


def test_a_broken_application_does_not_make_the_others_diagnose_again(world):
    shop = world(12)
    shop.pass_hours(30)
    assert shop.count("cards") == 5  # problems_per_diagnosis holds for the week
    assert shop.count("model_calls") == 10
    tries = shop.conn.execute("SELECT count(*) FROM runs WHERE job = 'week'").fetchone()[0]
    assert tries == 24  # the broken one is still tried


def test_a_model_that_never_answers_is_paid_three_times_for_a_problem(world):
    shop = world(1, doomed=("op00",))
    shop.pass_hours(30)
    assert (shop.count("model_calls"), shop.count("cards"), shop.most_paid_tries()) == (3, 0, 3)
    shop.pass_hours(7 * 24)  # it rests in the next week, like a failed one
    assert shop.count("model_calls") == 3


def test_a_try_that_cost_nothing_is_repeated(world):
    shop = world(1, doomed=("op00",), billed=False)
    shop.pass_hours(30)
    assert shop.count("model_calls") == 0 and shop.model.turns == 24


def test_a_month(world):
    shop = world(12, every=7, doomed=("op03",))
    shop.pass_hours(31 * 24)
    # The one that never gets an answer takes one of the 5 places of week 0, and gets no card.
    assert shop.cards_per_week() == {0: 4, 1: 5, 2: 2}
    assert shop.most_paid_tries() == 3
    # Two calls for a card; the rest were broken off: by the model that fails now and then, and
    # three times a week for the problem that never gets an answer, in the weeks it does not rest.
    doomed = shop.conn.execute(
        "SELECT count(*) FROM diagnoses WHERE calls > 0 AND ended_at IS NULL AND problem_id NOT IN"
        " (SELECT problem_id FROM cards)"
    ).fetchone()[0]
    assert doomed == 9  # weeks 0, 2 and 4
    # 22 for the 11 cards, 9 for the problem without an answer, 4 broken off now and then.
    assert shop.count("model_calls") == 22 + 9 + 4 == shop.model.turns
    # The first message failed and went with the next night. One for each try that made cards.
    assert shop.messages.sent == [4, 7, 9, 11]
