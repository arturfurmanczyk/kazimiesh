"""Which card the workshop takes, and when it takes one again."""

from dataclasses import replace
from datetime import timedelta

import pytest
from change_helpers import APP, MATERIAL, NOW, add_card, cards_of, change, commit

from kazimiesh import repairs
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.db import connect
from kazimiesh.core.own import code_folder
from kazimiesh.core.settings import Settings, WorkshopSettings
from kazimiesh.core.types import CardKind, Decision
from kazimiesh.core.version import engine_version
from kazimiesh.workshop import talk
from kazimiesh.workshop.repair import Outcome

ON = Settings(apps=(replace(APP, workshop=WorkshopSettings(enabled=True)),))
OFF = Settings(apps=(APP,))


class World:
    def __init__(self, tmp_path, monkeypatch):
        self.conn = connect(tmp_path / "kazimiesh.db")
        self.work = tmp_path / "work"
        self.now = NOW
        self.outcomes = []
        self.head = commit("a")
        self.asked = 0
        self.tried = None
        monkeypatch.setattr(repairs, "head", lambda path: self.head)
        world = self

        class Workshop:
            def __init__(self, budget, author, reviewer, runner, store, root, progress):
                self.store, self.progress = store, progress

            def repair(self, card, app, source, base, now, rules):
                world.asked += 1
                outcome = world.outcomes.pop(0)
                if world.tried:
                    self.progress(*world.tried)
                if isinstance(outcome, BaseException):
                    raise outcome
                if outcome[0] != "ready":
                    return Outcome(outcome[0], 1, None, None)
                made = change(outcome[1], card_id=card.id, base_commit=base)
                self.store.save(made, now, MATERIAL)
                return Outcome("ready", 1, made, MATERIAL.path)

        monkeypatch.setattr(repairs, "Workshop", Workshop)

    def run(self, settings=ON, **passed):
        self.now += timedelta(**passed)
        done = repairs.repair_next(settings, self.conn, None, None, lambda app: None, self.work, lambda: self.now)
        return done and done.reason

    def told(self):
        return [row[0] for row in self.conn.execute("SELECT event FROM messages ORDER BY id")]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_a_workshop_that_is_off_takes_nothing(world):
    add_card(world.conn)
    assert repairs.next_card(world.conn, OFF, NOW) is None and world.run(OFF) is None and world.asked == 0


def test_only_approved_cards_are_taken_and_each_once(world):
    add_card(world.conn, decision=None)
    add_card(world.conn, name="later", decision=Decision.LATER)
    assert world.run() is None
    card = add_card(world.conn, name="yes")
    world.outcomes = [("ready", "b")]
    assert world.run() == "ready"
    assert world.run() is None and world.run(days=40) is None and world.asked == 1
    assert SqliteChanges(world.conn).of_card(card.id)[0].decidable and world.told() == ["change_ready"]


def test_a_card_that_asks_for_data_is_taken_too(world):
    card = add_card(world.conn, kind=CardKind.NEEDS_DATA)
    assert ChangeDesk(world.conn, ON).workshop_takes(card) and not ChangeDesk(world.conn, OFF).workshop_takes(card)
    world.outcomes = [("ready", "b")]
    assert world.run() == "ready" and world.told() == ["change_ready"]


def test_a_card_released_by_hand_is_left_alone(world):
    card = add_card(world.conn)
    cards_of(world.conn).set_release(card.id, version="1.5.0")
    assert world.run() is None


def test_a_run_that_was_cut_off_is_made_up_and_the_card_is_not_lost(world):
    add_card(world.conn)
    world.outcomes = [SystemExit(0), ("ready", "b")]
    with pytest.raises(SystemExit):
        world.run()
    assert world.told() == []
    assert world.run() == "ready"


def test_what_passes_is_tried_again_later_but_not_for_ever(world):
    add_card(world.conn)
    world.outcomes = [("tester_unavailable",), RuntimeError("secret"), *[("model_status_500",)] * 10]
    assert world.run() == "tester_unavailable"
    assert world.run(minutes=59) is None
    assert world.run(minutes=1) == "workshop_failed" and world.told() == []
    for _ in range(10):
        world.run(hours=1)
    assert world.asked == repairs.MOST_RUNS and world.told() == ["not_repaired"]


def test_a_reached_limit_waits_a_day_and_never_counts(world):
    add_card(world.conn)
    world.outcomes = [("budget_reached",)] * 8 + [("ready", "b")]
    assert world.run() == "budget_reached" and world.run(hours=23) is None
    for _ in range(7):
        assert world.run(days=1) == "budget_reached"
    assert world.run(days=1) == "ready"


def test_a_bad_fix_waits_for_the_owner_who_may_ask_for_another(world):
    card = add_card(world.conn)
    world.outcomes = [("review_rejected",), ("ready", "b")]
    assert world.run() == "review_rejected" and world.told() == ["not_repaired"]
    assert world.run(days=30) is None
    SqliteChanges(world.conn).ask_again(card.id, world.now)
    assert world.run() == "ready" and world.run() is None


def test_an_outdated_change_is_written_again_only_on_newer_code(world):
    card = add_card(world.conn)
    world.outcomes = [("ready", "b"), ("ready", "c")]
    world.run()
    store = SqliteChanges(world.conn)
    store.record_try(store.of_card(card.id)[0], "stale", world.now)
    assert world.run(days=1) is None  # it would be outdated again
    world.head = commit("d")
    assert world.run() == "ready"
    assert [view.change.base_commit for view in store.of_card(card.id)] == [commit("d"), commit("a")]


def test_clones_go_when_nobody_needs_them(world):
    card = add_card(world.conn)
    app = world.work / "demo-shop"
    for name in ("card-1-dead", "card-1-kept"):
        (app / name / "code").mkdir(parents=True)
    store = SqliteChanges(world.conn)
    store.save(change(card_id=card.id), NOW, replace(MATERIAL, path=app / "card-1-kept" / "code"))
    repairs.clean(world.conn, world.work, NOW + timedelta(days=60))
    assert [folder.name for folder in app.iterdir()] == ["card-1-kept"]  # it still waits for the owner
    store.reject("demo-shop", commit("b"), NOW)
    repairs.clean(world.conn, world.work, NOW + timedelta(days=6))
    assert len(list(app.iterdir())) == 1
    repairs.clean(world.conn, world.work, NOW + timedelta(days=7))
    assert list(app.iterdir()) == []


def runs(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM repairs ORDER BY id")]


def test_a_run_says_which_engine_and_prompts_made_it(world):
    add_card(world.conn)
    world.outcomes = [("review_rejected",)]
    world.run()
    (run,) = runs(world.conn)
    assert run["engine_version"] == engine_version() and run["prompt_version"] == talk.prompt_version()
    assert run["review_rejections"] == 0 and run["finished_at"]


def test_a_run_that_was_cut_off_shows_as_interrupted(world):
    add_card(world.conn)
    world.outcomes = [SystemExit(0)]
    with pytest.raises(SystemExit):
        world.run()
    (run,) = runs(world.conn)
    assert (run["reason"], run["finished_at"]) == ("interrupted", None)


def test_attempts_made_before_a_run_was_cut_off_stay(world):
    add_card(world.conn)
    world.outcomes = [SystemExit(0)]
    world.tried = (2, 1)
    with pytest.raises(SystemExit):
        world.run()
    (run,) = runs(world.conn)
    assert (run["attempts"], run["review_rejections"]) == (2, 1)


def test_the_workshop_never_takes_kazimiesh_itself(world):
    own = Settings(apps=(replace(ON.apps[0], own=True),))  # no settings file can say this
    add_card(world.conn)
    assert world.run(own) is None and world.asked == 0
    assert not ChangeDesk(world.conn, own).workshop_takes(cards_of(world.conn).get(1))


def test_the_workshop_knows_its_own_code_under_another_name(world):
    disguised = Settings(apps=(replace(ON.apps[0], code_path=str(code_folder())),))
    add_card(world.conn)
    assert world.run(disguised) == "own_code" and world.asked == 0
    assert world.told() == ["not_repaired"]
    assert world.run(disguised, days=3) is None
