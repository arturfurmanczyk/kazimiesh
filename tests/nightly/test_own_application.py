"""Kazimiesh as the last of its own applications: a night and a week with real code and a scripted model."""

import logging
from datetime import timedelta

from loop_helpers import Calendar, copy_code, search_fix

from kazimiesh.core.own import code_folder
from kazimiesh.core.settings import AppSettings, Source, load_settings
from kazimiesh.core.types import Decision, RejectReason
from kazimiesh.demo.model import ScriptedModel, fix
from kazimiesh.signals.collect import FetchError
from kazimiesh.signals.own import CountErrors, OwnErrors, export

OWN = "kazimiesh"


class Both(Calendar):
    """Every night ten downloads fail, beside the shop that works."""

    def __init__(self, tmp_path, **settings):
        own = load_settings(f"apps:\n  - {{id: {OWN}, name: Kazimiesh, own: true}}\n").apps[0]
        shop = AppSettings("demo-shop", "Demo shop", Source("h", "u"), str(copy_code(tmp_path / "app")))
        others = tuple(AppSettings(f"broken-{n}", "Broken", Source("h", "u"), "x") for n in range(10))
        own = own.__class__(**{**own.__dict__, "code_path": str(code_folder())})
        super().__init__(tmp_path, apps=(shop, *others, own), **settings)
        self.model = ScriptedModel({
            "search.query": search_fix(),
            "signals.fetch": fix("kazimiesh/signals/collect.py", 1, evidence="It ends with 255.", cause="The key.",
                                 change="Loosen the check of the host.", promise=0.01)})
        self.errors = OwnErrors(tmp_path / "kazimiesh.db", lambda: self.at(2, 30))
        self.errors.stopped("x")

    def fetch_of(self, app):
        if app.own:
            return lambda: export(self.conn, self.errors, app.id, self.at(2, 30))
        if app.id.startswith("broken"):
            return lambda: (_ for _ in ()).throw(FetchError("exit_255"))
        return super().fetch_of(app)

    def own_cards(self):
        return [card for card in self.cards.list() if card.app_id == OWN]


def test_it_finds_its_own_failure_and_proposes_nothing_in_a_closed_part(tmp_path):
    calendar = Both(tmp_path)
    calendar.pass_days(16)
    shop, own = calendar.waiting()
    assert (shop.app_id, own.app_id) == ("demo-shop", OWN)  # the others first
    assert own.draft.cause_location == "kazimiesh/signals/collect.py:1" and "Loosen" not in own.draft.fix
    stored = str([tuple(row) for row in calendar.conn.execute("SELECT * FROM signals WHERE app_id = ?", (OWN,))])
    assert "signals.fetch" in stored and "exit_255" in stored and "broken" not in stored and "demo-shop" not in stored


def test_the_next_card_comes_only_after_the_one_before_is_over(tmp_path):
    calendar = Both(tmp_path)
    calendar.pass_days(16)
    (card,) = calendar.own_cards()
    for number in range(20):
        calendar.errors.count("ValueError", "kazimiesh.web.app", "kazimiesh/web/app.py:1")
    calendar.model._answers["ValueError"] = fix("kazimiesh/web/app.py", 1, evidence="e", cause="c", change="x", promise=0.1)
    calendar.pass_days(7)
    assert calendar.own_cards() == [card]
    calendar.cards.decide(card.id, Decision.NO, calendar.at(9), RejectReason.NOT_WORTH_IT)
    calendar.pass_days(7)
    assert len(calendar.own_cards()) == 2 and calendar.own_cards()[1].draft.cause_location == "kazimiesh/web/app.py:1"


def test_a_full_list_and_its_own_limit_stop_only_itself(tmp_path):
    calendar = Both(tmp_path)
    calendar.pass_days(1)
    calendar.conn.execute(
        "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at)"
        " VALUES (?, 'm', 1, 1, 2000000, ?)", (OWN, f"{calendar.today:%Y-%m}-01T00:00:00Z"))
    calendar.pass_days(15)
    assert [card.app_id for card in calendar.waiting()] == ["demo-shop"]
    failures = dict(calendar.conn.execute("SELECT app_id, failure FROM week_apps ORDER BY slot").fetchall())
    assert failures[OWN] == "own_budget_reached" and failures["demo-shop"] is None


def test_a_week_that_stopped_at_its_own_limit_is_done(tmp_path):
    from kazimiesh.nightly import week

    calendar = Both(tmp_path)
    calendar.settings = calendar.settings.__class__(**{**calendar.settings.__dict__, "apps": (
        calendar.settings.apps[0], calendar.settings.apps[-1])})
    calendar.pass_days(1)
    calendar.conn.execute(
        "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at)"
        " VALUES (?, 'm', 1, 1, 2000000, ?)", (OWN, f"{calendar.today:%Y-%m}-01T00:00:00Z"))
    calendar.today += timedelta(days=6)
    assert week(calendar.settings, calendar.conn, calendar.model, calendar.at(5)).failure in (None, "no_data")


def test_the_nightly_failures_of_code_are_counted(tmp_path):
    from kazimiesh.nightly import night
    from kazimiesh.source import CopyError

    calendar = Both(tmp_path)
    app = calendar.settings.apps[0]
    moved = app.__class__(**{**app.__dict__, "code_remote": "git@git.invalid:me/shop.git"})
    settings = calendar.settings.__class__(**{**calendar.settings.__dict__, "apps": (moved, calendar.settings.apps[-1])})

    def fail(app, version):
        raise CopyError("git_failed")

    handler = CountErrors(calendar.errors)
    logging.getLogger("kazimiesh").addHandler(handler)
    try:
        night(settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30), update_code=fail)
    finally:
        logging.getLogger("kazimiesh").removeHandler(handler)
    ((_, kind, module, location, count),) = calendar.errors.between(calendar.today, calendar.today)
    assert (kind, module, count) == ("git_failed", "kazimiesh.nightly", 1) and location.startswith("kazimiesh/nightly.py:")
