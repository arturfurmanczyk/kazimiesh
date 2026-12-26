"""One broken application next to a healthy one, and cards of an application that is gone."""

from dataclasses import replace

import pytest
from loop_helpers import Calendar, copy_code

from kazimiesh.core.pauses import set_pause
from kazimiesh.core.settings import AppSettings, Source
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
