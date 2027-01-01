"""One broken application next to a healthy one, and cards of an application that is gone."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from loop_helpers import Calendar, copy_code

from kazimiesh.core.db import connect
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.profiles import PathOf, Profile
from kazimiesh.core.settings import AppSettings, Settings, Source
from kazimiesh.core.types import CardStatus, Decision, RejectReason
from kazimiesh.nightly import night, week
from kazimiesh.signals.collect import FetchError
from kazimiesh.signals.store import SqliteSignals
from kazimiesh.source import CopyError


def two_apps(tmp_path, broken_code=False):
    code = str(copy_code(tmp_path / "app"))
    other = str(tmp_path / "nothing") if broken_code else code
    return (
        AppSettings("broken-app", "Broken", Source("h", "u"), other),
        AppSettings("demo-shop", "Demo shop", Source("h", "u"), code),
    )


@pytest.mark.parametrize(
    "broken",
    [
        lambda: "not an export",
        lambda: (_ for _ in ()).throw(FetchError("exit_255")),
        lambda: (_ for _ in ()).throw(RuntimeError("secret text")),
    ],
    ids=["format", "connection", "unexpected"],
)
def test_a_broken_export_does_not_stop_the_healthy_application(tmp_path, caplog, broken):
    calendar = Calendar(tmp_path, apps=two_apps(tmp_path, broken_code=True))
    healthy = calendar.fetch_of(None)
    calendar.fetch_of = lambda app: broken if app.id == "broken-app" else healthy
    report = night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2))
    assert report.failed == ("broken-app",)
    done = week(calendar.settings, calendar.conn, calendar.model, calendar.at(5))
    assert (done.made, done.failed) == (1, ("broken-app",))
    assert [card.app_id for card in calendar.cards.list(CardStatus.OPEN)] == ["demo-shop"]
    assert "secret text" not in caplog.text


def test_rejecting_a_card_of_a_removed_application_still_works(tmp_path):
    calendar = Calendar(tmp_path)
    calendar.pass_days(1)
    (card,) = calendar.waiting()
    removed = Calendar(tmp_path, apps=two_apps(tmp_path)[:1])
    removed.cards.decide(card.id, Decision.NO, calendar.at(9), RejectReason.NOT_WORTH_IT)
    assert removed.cards.get(card.id).status == CardStatus.REJECTED


def test_the_code_follows_the_version_and_a_failure_shows(tmp_path, caplog):
    calendar = Calendar(tmp_path)
    app = replace(calendar.settings.apps[0], code_remote="git@git.invalid:me/shop.git")
    settings = replace(calendar.settings, apps=(app,))
    seen = []

    def run(update):
        return night(settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30), update_code=update)

    assert run(lambda app, version: seen.append((app.id, version))).failed == ()
    assert seen == [("demo-shop", SqliteSignals(calendar.conn).latest_version("demo-shop"))] and seen[0][1]

    def fail(app, version):
        raise CopyError("git_failed")

    assert run(fail).failed == ("demo-shop",)
    assert "code not updated: app demo-shop, git_failed" in caplog.text


def test_a_paused_application_is_still_collected_but_not_diagnosed(tmp_path):
    calendar = Calendar(tmp_path)
    app = calendar.settings.apps[0].id
    set_pause(calendar.conn, app, True, "owner", calendar.at(1))
    assert night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2)).failed == ()
    assert calendar.conn.execute("SELECT count(*) FROM fetches WHERE error IS NULL").fetchone()[0] == 1
    done = week(calendar.settings, calendar.conn, calendar.model, calendar.at(5))
    assert (done.made, done.failed, done.failure) == (0, (), None)
    assert calendar.conn.execute("SELECT count(*) FROM week_apps").fetchone()[0] == 0
    set_pause(calendar.conn, app, False, "owner", calendar.at(6))
    assert week(calendar.settings, calendar.conn, calendar.model, calendar.at(7)).made == 1


def approved(tmp_path, **changes):
    """An application whose code is fetched, with one approved card."""
    calendar = Calendar(tmp_path)
    app = replace(calendar.settings.apps[0], code_remote="git@git.invalid:me/shop.git", **changes)
    calendar.settings = replace(calendar.settings, apps=(app,))
    calendar.pass_days(1)
    (card,) = calendar.waiting()
    calendar.cards.decide(card.id, Decision.YES, calendar.at(9))
    return calendar, card


def a_night(calendar, marks, update=lambda app, version: None):
    def marks_of(app, version):
        assert version == SqliteSignals(calendar.conn).latest_version(app.id)
        return marks

    return night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30), update_code=update, marks_of=marks_of)


def test_a_release_is_recorded_from_the_mark_in_the_code(tmp_path):
    calendar, card = approved(tmp_path)
    calendar.shop.changes[calendar.today] = (300, 0, "1.5.0")
    calendar.today += timedelta(days=1)
    assert a_night(calendar, {card.id: calendar.at(1), 999: calendar.at(1)}).failed == ()
    found = calendar.cards.get(card.id)
    assert (found.release_version, found.status, found.release_day) == ("1.5.0", CardStatus.MEASURING, calendar.today)


def test_an_application_measured_by_date_gets_the_day(tmp_path):
    calendar, card = approved(tmp_path, release_by="date")
    a_night(calendar, {card.id: calendar.at(1)})
    found = calendar.cards.get(card.id)
    assert (found.release_version, found.release_day) == (None, calendar.today)


def test_on_a_branch_only_a_commit_is_recorded_as_the_version(tmp_path):
    """A version that never changes was first seen long before this release."""
    calendar, card = approved(tmp_path, code_branch="live")
    calendar.pass_days(5)
    a_night(calendar, {card.id: calendar.at(1)})
    assert (calendar.cards.get(card.id).release_version, calendar.cards.get(card.id).release_day) == (None, calendar.today)


def test_on_a_branch_a_commit_is_recorded(tmp_path):
    calendar, card = approved(tmp_path, code_branch="live")
    calendar.shop.changes[calendar.today] = (300, 0, "a" * 40)
    calendar.today += timedelta(days=1)
    a_night(calendar, {card.id: calendar.at(1)})
    assert calendar.cards.get(card.id).release_version == "a" * 40


def test_a_mark_changes_nothing_that_it_should_not(tmp_path, caplog):
    calendar, card = approved(tmp_path)
    a_night(calendar, {card.id: card.created_at - timedelta(seconds=1)})  # from before this card: another database
    assert calendar.cards.get(card.id).release_version is None

    def fail(app, version):
        raise CopyError("git_failed")

    a_night(calendar, {card.id: calendar.at(1)}, update=fail)  # the old copy says nothing about today
    assert calendar.cards.get(card.id).release_version is None
    calendar.cards.set_release(card.id, version="7.0")  # what the owner wrote stays
    a_night(calendar, {card.id: calendar.at(1)})
    assert calendar.cards.get(card.id).release_version == "7.0"


def test_marks_that_cannot_be_read_do_not_stop_the_night(tmp_path, caplog):
    calendar, card = approved(tmp_path)

    def fail(app, version):
        raise CopyError("marks_unread")

    report = night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30),
                   update_code=lambda app, version: None, marks_of=fail)
    assert report.failed == () and "releases not recognised: app demo-shop, marks_unread" in caplog.text


def site_only():
    return Settings(apps=(AppSettings("demo-site", "Demo site", None, "", project="demo"),))


def never_called(*_):
    raise AssertionError("a part without a source was asked")


class NeverAsked:
    def ask(self, *_):
        raise AssertionError("a model was asked")


def test_a_part_without_a_source_is_no_failure_at_night(tmp_path):
    conn = connect(tmp_path / "p.db")
    report = night(site_only(), conn, never_called, datetime(2026, 1, 5, 2, 30, tzinfo=UTC))
    assert report.failed == ()
    assert conn.execute("SELECT count(*) FROM fetches").fetchone()[0] == 0


def test_the_week_skips_a_part_without_a_source(tmp_path):
    conn = connect(tmp_path / "p.db")
    done = week(site_only(), conn, NeverAsked(), datetime(2026, 1, 5, 5, tzinfo=UTC))
    assert (done.failed, done.failure) == ((), None)


def test_the_code_of_a_part_without_a_source_is_still_kept(tmp_path):
    app = AppSettings("demo-site", "Demo site", None, str(tmp_path / "code"), code_remote="git@git.invalid:demo/s.git",
                      code_branch="main")
    seen = []
    report = night(Settings(apps=(app,)), connect(tmp_path / "p.db"), never_called,
                   datetime(2026, 1, 5, 2, 30, tzinfo=UTC), update_code=lambda app, version: seen.append(version))
    assert (report.failed, seen) == ((), [None])


def test_the_night_checks_observations_against_the_profile_of_the_application(tmp_path):
    calendar = Calendar(tmp_path)
    app = calendar.settings.apps[0]
    profile = Profile(app.id, "Demo shop", "goal", None, None, paths=(PathOf("buy", app.id, ("product", "cart")),),
                      actions=(), metrics=(), feedback=(), sensitive_paths={})
    head, *rows = calendar.fetch_of(app)().splitlines()
    head = json.loads(head) | {"schema": "kazimiesh.signals/2"}
    step = {"kind": "step_count", "day": head["last_day"], "path": "buy", "step": "cart", "device": "phone",
            "count": 3}
    text = "\n".join([json.dumps(head), *rows, json.dumps(step)])
    settings = replace(calendar.settings, profiles={app.project_id: profile})
    assert night(settings, calendar.conn, lambda _: lambda: text, calendar.at(2)).failed == ()
    assert calendar.conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 1
