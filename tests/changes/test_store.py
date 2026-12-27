import sqlite3
from dataclasses import replace

import pytest
from change_helpers import MATERIAL, NOW, add_card, cards_of, change, commit, database

from kazimiesh.changes.store import Order, SqliteChanges
from kazimiesh.core.changes import UNFINISHED, ChangeStore, ReleaseStep as Step
from kazimiesh.core.db import connect
from kazimiesh.core.types import NotAllowed, Risk

B, C = commit("b"), commit("c")


@pytest.fixture
def conn(tmp_path):
    conn = database(tmp_path)
    yield conn
    conn.close()


@pytest.fixture
def store(conn):
    return SqliteChanges(conn)


def save(store, letter="b", **values):
    store.save(change(letter, **values), NOW, MATERIAL)


def go(store, *steps, letter="b"):
    for step in steps:
        store.record_step("demo-shop", commit(letter), step, NOW)


def test_a_change_survives_a_restart(store, conn, tmp_path):
    assert isinstance(store, ChangeStore)
    save(store, risk=Risk.MEDIUM, has_migration=True)
    store.approve("demo-shop", B, NOW)
    go(store, Step.MERGING, Step.MERGED)
    other = SqliteChanges(connect(tmp_path / "kazimiesh.db"))
    assert other.get("demo-shop", B) == change(risk=Risk.MEDIUM, has_migration=True)
    view = other.view("demo-shop", B)
    assert view.material == MATERIAL and view.saved_at == NOW and view.answer == Order.APPROVE
    assert other.steps("demo-shop", B) == (Step.MERGING, Step.MERGED)
    assert other.unfinished("demo-shop") == [B] and other.unfinished("another-app") == []


def test_only_the_exact_commit_of_the_application_is_known(store):
    save(store)
    assert store.get("demo-shop", C) is None and store.get("another-app", B) is None
    assert not store.approved("demo-shop", C) and store.steps("demo-shop", C) == ()
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", C, NOW)
    with pytest.raises(ValueError):
        go(store, Step.MERGING, letter="c")
    with pytest.raises(ValueError):
        store.save(change("c", app_id="another-app"), NOW, MATERIAL)


def test_a_newer_change_takes_the_yes_away(store):
    save(store)
    store.approve("demo-shop", B, NOW)
    assert store.approved("demo-shop", B)
    save(store, "c")
    assert not store.approved("demo-shop", B) and not store.approved("demo-shop", C)
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", B, NOW)
    with pytest.raises(NotAllowed):
        go(store, Step.MERGING)


def test_a_recorded_change_is_never_replaced(store, conn):
    save(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.save(replace(change(), tests_passed=False), NOW, MATERIAL)
    for table, column in (("changes", "diff"), ("orders", "kind"), ("release_steps", "step")):
        store.approve("demo-shop", B, NOW) if table == "orders" else None
        go(store, Step.MERGING) if table == "release_steps" else None
        for sql in (f"UPDATE {table} SET {column} = {column}", f"DELETE FROM {table}"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                conn.execute(sql)


def test_no_other_change_is_saved_while_one_goes_out(store):
    save(store)
    go(store, Step.MERGING)
    with pytest.raises(NotAllowed):
        save(store, "c")


@pytest.mark.parametrize("wrong", [{"tests_passed": False}, {"review_passed": False}])
def test_an_unfinished_change_takes_no_yes(store, wrong):
    save(store, **wrong)
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", B, NOW)
    assert store.view("demo-shop", B).over


def test_a_no_holds_and_stops_a_release_that_has_not_begun(store):
    save(store)
    store.approve("demo-shop", B, NOW)
    store.reject("demo-shop", B, NOW)
    assert not store.approved("demo-shop", B)
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", B, NOW)
    with pytest.raises(NotAllowed):
        go(store, Step.MERGING)


def test_after_the_deploy_was_ordered_there_is_no_decision(store):
    save(store)
    store.approve("demo-shop", B, NOW)
    go(store, Step.MERGING, Step.MERGED, Step.DEPLOYED)
    for decide in (store.approve, store.reject):
        with pytest.raises(NotAllowed):
            decide("demo-shop", B, NOW)
    assert store.approved("demo-shop", B)


def test_until_the_deploy_the_owner_can_stop_it(store):
    save(store)
    store.approve("demo-shop", B, NOW)
    go(store, Step.MERGING)
    store.reject("demo-shop", B, NOW)
    assert store.rejected("demo-shop", B) and not store.approved("demo-shop", B)
    with pytest.raises(NotAllowed):
        go(store, Step.DEPLOYED)
    go(store, Step.ROLLED_BACK)


def test_a_card_released_by_hand_takes_no_decision(store, conn):
    save(store)
    cards_of(conn).set_release(1, day=NOW.date())
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", B, NOW)


def test_the_steps_that_are_unfinished(store):
    save(store)
    for step in Step:
        go(store, step)
        assert bool(store.unfinished("demo-shop")) == (step in UNFINISHED), step


def test_a_rollback_is_asked_for_once_until_it_is_tried(store):
    save(store)
    with pytest.raises(NotAllowed):
        store.ask_rollback("demo-shop", B, NOW)
    go(store, Step.HEALTHY)
    before = store.newest_order()
    store.ask_rollback("demo-shop", B, NOW)
    view = store.view("demo-shop", B)
    assert view.rollback_asked and not view.can_roll_back
    # A try that began before the order does not count as its answer.
    store.record_try(view, "busy", NOW, before)
    assert store.view("demo-shop", B).rollback_asked
    store.record_try(view, "newer_changes", NOW, store.newest_order())
    view = store.view("demo-shop", B)
    assert not view.rollback_asked and view.can_roll_back and view.code == "newer_changes"


def run(conn, reason, order=0):
    conn.execute("INSERT INTO repairs (card_id, order_id, started_at, finished_at, reason) VALUES (1, ?, ?, ?, ?)",
                 (order, "2026-01-05T12:00:00Z", "2026-01-05T12:01:00Z", reason))


def test_another_fix_is_asked_for_only_when_nothing_is_open(store, conn):
    with pytest.raises(NotAllowed):
        store.ask_again(1, NOW)  # the workshop has not begun
    run(conn, "ready")
    save(store)
    with pytest.raises(NotAllowed):
        store.ask_again(1, NOW)
    store.reject("demo-shop", B, NOW)
    store.ask_again(1, NOW)
    assert store.last_again(1) > 0
    with pytest.raises(NotAllowed):
        store.ask_again(1, NOW)  # once is enough until the workshop has answered
    with pytest.raises(NotAllowed):
        store.ask_again(add_card(conn, name="other", decision=None).id, NOW)


@pytest.mark.parametrize("steps", [(Step.MERGING,), (Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY)])
def test_a_mark_in_the_code_does_not_cross_a_release_of_the_service_itself(store, conn, steps):
    save(store)
    go(store, *steps)
    cards = cards_of(conn)
    assert cards.recognise_releases("demo-shop", {1: NOW}, "1.5.0", NOW.date()) == []
    assert cards.get(1).release_version is None


def test_a_mark_records_a_change_that_the_owner_released(store, conn):
    save(store)
    cards = cards_of(conn)
    assert cards.recognise_releases("other-app", {1: NOW}, "1.5.0", NOW.date()) == []
    assert cards.recognise_releases("demo-shop", {1: NOW}, "not a version", NOW.date()) == [1]
    assert (cards.get(1).release_version, cards.get(1).release_day) == (None, NOW.date())


def test_after_a_release_that_came_to_nothing_the_owner_can_release_by_hand(store, conn):
    save(store)
    go(store, Step.MERGING, Step.FAILED)
    assert cards_of(conn).recognise_releases("demo-shop", {1: NOW}, "1.5.0", NOW.date()) == [1]
