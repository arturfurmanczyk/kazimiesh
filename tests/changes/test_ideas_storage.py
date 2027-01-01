"""Rows of the workshop and of releases that belong to an idea instead of a card."""

import sqlite3

import pytest
from change_helpers import MATERIAL, NOW, SETTINGS, add_card, change, commit, database

from kazimiesh.changes.automation import Automation
from kazimiesh.changes.messages import Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReleaseStep as Step, Subject
from kazimiesh.core.db import transaction
from kazimiesh.core.types import NotAllowed


@pytest.fixture
def conn(tmp_path):
    conn = database(tmp_path)
    yield conn
    conn.close()


@pytest.fixture
def store(conn):
    return SqliteChanges(conn)


def add_idea(conn, status="building"):
    with transaction(conn):
        return conn.execute(
            "INSERT INTO ideas (project, app_id, words, status, created_at)"
            " VALUES ('demo', 'demo-shop', 'More examples.', ?, '2026-01-01T00:00:00Z')", (status,)).lastrowid


def idea_change(number, letter="c", **values):
    return change(letter, card_id=None, idea_id=number, **values)


def test_a_change_has_exactly_one_subject():
    assert change().subject == Subject("card", 1)
    assert idea_change(3).subject == Subject("idea", 3)
    for values in ({"idea_id": 2}, {"card_id": None}):
        with pytest.raises(ValueError):
            change(**values)


@pytest.mark.parametrize("table, columns, values", [
    ("changes", "app_id, commit_id, base_commit, files, tests_passed, review_passed, author_model, reviewer_model,"
     " has_migration, risk, path, diff, review, saved_at",
     f"'demo-shop', '{'d' * 40}', '{'a' * 40}', '[]', 1, 1, 'a', 'b', 0, 'low', 'p', 'd', '', '2026-01-01T00:00:00Z'"),
    ("orders", "kind, ordered_at", "'again', '2026-01-01T00:00:00Z'"),
    ("repairs", "order_id, started_at", "0, '2026-01-01T00:00:00Z'"),
    ("messages", "topic, event, written_at", "'t', 'failed', '2026-01-01T00:00:00Z'"),
    ("automatic_decisions", "app_id, result, rules, engine_version, decided_at",
     "'demo-shop', 'asked', '{}', 'v', '2026-01-01T00:00:00Z'"),
])
def test_a_row_with_both_or_neither_subject_is_refused(conn, table, columns, values):
    number = add_idea(conn)
    for subject in (f"1, {number}", "NULL, NULL"):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            conn.execute(f"INSERT INTO {table} (card_id, idea_id, {columns}) VALUES ({subject}, {values})")


def test_a_change_of_an_idea_is_kept_apart_from_those_of_cards(conn, store):
    number = add_idea(conn)
    store.save(idea_change(number), NOW, MATERIAL)
    subject = Subject("idea", number)
    assert store.get("demo-shop", commit("c")) == idea_change(number)
    assert [view.change.subject for view in store.of_subject(subject)] == [subject]
    assert [view.change.subject for view in store.newest_of_ideas("demo-shop")] == [subject]
    assert store.newest_of_cards("demo-shop") == [] and store.of_card(1) == []
    assert store.of_subject(subject)[0].newest
    store.approve("demo-shop", commit("c"), NOW)
    assert store.approved("demo-shop", commit("c"))
    store.record_step("demo-shop", commit("c"), Step.MERGING, NOW)
    assert store.unfinished("demo-shop") == [commit("c")]


def test_the_history_of_cards_and_of_ideas_does_not_mix(conn, store):
    number = add_idea(conn)
    store.save(change(), NOW, MATERIAL)
    store.save(idea_change(number), NOW, MATERIAL)
    assert [view.change.card_id for view in store.newest_of_cards("demo-shop")] == [1]
    assert all(view.newest for view in (*store.of_card(1), *store.of_subject(Subject("idea", number))))


@pytest.mark.parametrize("status", ["open", "rejected", "measuring"])
def test_only_an_idea_that_is_built_takes_a_decision(conn, store, status):
    number = add_idea(conn)
    store.save(idea_change(number), NOW, MATERIAL)
    with transaction(conn):
        conn.execute("UPDATE ideas SET status = ? WHERE id = ?", (status, number))
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", commit("c"), NOW)


def test_an_idea_released_by_hand_takes_no_decision(conn, store):
    number = add_idea(conn)
    store.save(idea_change(number), NOW, MATERIAL)
    with transaction(conn):
        conn.execute("UPDATE ideas SET release_version = 'v2' WHERE id = ?", (number,))
    with pytest.raises(NotAllowed):
        store.approve("demo-shop", commit("c"), NOW)


def test_a_change_of_an_idea_of_another_application_is_refused(conn, store):
    with pytest.raises(ValueError):
        store.save(idea_change(add_idea(conn), app_id="another-app"), NOW, MATERIAL)


def test_another_build_of_an_idea_is_asked_for_after_a_failed_one(conn, store):
    number = add_idea(conn)
    subject = Subject("idea", number)
    with pytest.raises(NotAllowed):
        store.ask_again(subject, NOW)
    with transaction(conn):
        conn.execute("INSERT INTO repairs (idea_id, order_id, started_at, finished_at, reason)"
                     " VALUES (?, 0, '2026-01-01T00:00:00Z', '2026-01-01T00:01:00Z', 'tests_fail')", (number,))
    assert store.last_repair(subject)["reason"] == "tests_fail" and store.last_repair(1) is None
    store.ask_again(subject, NOW)
    assert store.last_again(subject) > 0 and store.last_again(1) == 0


def test_releases_of_ideas_count_nowhere_among_those_of_cards(conn, store):
    number = add_idea(conn)
    automation = Automation(conn, SETTINGS.apps[0], lambda: NOW)
    good, newest = automation._good_releases(), automation._newest()
    with transaction(conn):
        automation._write_switch(True, "owner", 0, 0)
    store.save(idea_change(number), NOW, MATERIAL)
    for step in (Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY):
        store.record_step("demo-shop", commit("c"), step, NOW)
    assert (automation._good_releases(), automation._newest()) == (good, newest)
    store.record_step("demo-shop", commit("c"), Step.FAILED, NOW)
    assert automation._went_wrong(automation._switch()) is None


class Phone:
    def __init__(self):
        self.got = []

    def event(self, event, url):
        self.got.append(url)
        return True


def test_a_message_about_an_idea_links_to_the_idea(conn):
    number = add_idea(conn)
    messages = Messages(conn, lambda: NOW)
    messages.write("change 1", Subject("idea", number), "failed")
    messages.write("change 2", Subject("card", 1), "failed")
    phone = Phone()
    assert messages.send(phone, "https://panel.demo-shop.invalid")
    assert phone.got == [f"https://panel.demo-shop.invalid/ideas/{number}", "https://panel.demo-shop.invalid/cards/1"]
