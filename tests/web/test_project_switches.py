"""The owner pauses an application and switches the automation, on the page of the project."""

import re
from dataclasses import replace

import pytest
from projects_helpers import Screen, settings, when

from kazimiesh.core.db import utc_text
from kazimiesh.core.pauses import read_pause, set_pause
from kazimiesh.core.settings import AutomaticSettings, ReleaseSettings, WorkshopSettings

HOME = "/projects/demo-shop"
SETTINGS = f"{HOME}/settings"


def automatic():
    """The demo shop with everything that the automation needs."""
    given = settings()
    shop, *others = given.apps
    shop = replace(shop, autonomy=3, workshop=WorkshopSettings(enabled=True),
                   release=ReleaseSettings(enabled=True, remote="shared"), automatic=AutomaticSettings(True, 3))
    return replace(given, apps=(shop, *others))


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


@pytest.fixture
def auto(tmp_path):
    screen = Screen(tmp_path, automatic()).sign_in()
    yield screen
    screen.conn.close()


def send(screen, path, **fields):
    csrf = re.search(r'name="csrf" value="([^"]+)"', screen.page(HOME)).group(1)
    return screen.client.post(path, data={"csrf": csrf, **fields})


def seen(screen):
    return re.search(r'name="seen" value="([^"]+)"', screen.page(SETTINGS)).group(1)


def switches(screen, app_id="demo-shop"):
    return [tuple(row) for row in screen.conn.execute(
        "SELECT switched_on, switched_by FROM automation_switches WHERE app_id = ? ORDER BY id", (app_id,))]


def test_the_owner_pauses_an_application_and_lets_it_go_on(screen):
    answer = send(screen, f"{HOME}/pause", paused="yes")
    assert answer.status_code == 303 and answer.headers["location"] == HOME
    pause = read_pause(screen.conn, "demo-shop")
    assert pause.paused and pause.changed_by == "owner" and pause.changed_at == screen.clock().replace(microsecond=0)
    page = screen.page(HOME)
    assert "Saved. The application is paused." in page and "Paused since" in page and 'value="no"' in page
    assert "Paused since" in screen.part(screen.page(), "demo-shop")
    assert "Paused since" not in screen.part(screen.page(), "my-app") and read_pause(screen.conn, "my-app") is None
    send(screen, f"{HOME}/pause", paused="no")
    assert not read_pause(screen.conn, "demo-shop").paused
    page = screen.page(HOME)
    assert "goes on" in page and "Paused since" not in page


@pytest.mark.parametrize("path", [f"{HOME}/pause", f"{HOME}/automation"])
def test_a_switch_needs_a_session_and_a_token(tmp_path, path):
    screen = Screen(tmp_path, automatic())
    answer = screen.client.post(path, data={"paused": "yes", "on": "yes"})
    assert answer.status_code == 303 and answer.headers["location"] == f"/login?next={HOME}&lost=1"
    screen.sign_in()
    assert screen.client.post(path, data={"paused": "yes", "on": "yes", "csrf": "x"}).status_code == 403
    assert read_pause(screen.conn, "demo-shop") is None and switches(screen) == []


@pytest.mark.parametrize("name", ["pause", "automation"])
def test_a_switch_of_an_unknown_application_or_with_another_value(auto, name):
    assert send(auto, f"/projects/other/{name}", paused="yes", on="yes").status_code == 404
    send(auto, f"{HOME}/{name}", paused="maybe", on="maybe")
    assert "Nothing was changed" in auto.page(HOME)
    assert read_pause(auto.conn, "demo-shop") is None and switches(auto) == []


def test_a_paused_application_says_so_at_its_problems_and_cards(screen):
    screen.fetched()
    screen.problem()
    card = screen.card(operation="cart.add")
    screen.approve(card)
    set_pause(screen.conn, "demo-shop", True, "owner", when("2026-03-10T08:00:00Z"))
    assert "You paused this application" in screen.page(f"{HOME}/problems").split('id="queue"')[1].split("</section>")[0]
    assert "This application is paused" in screen.page(f"/cards/{card.id}")


def test_the_automation_is_not_offered_where_the_settings_do_not_allow_it(screen):
    assert f"{HOME}/automation" not in screen.page(SETTINGS)
    send(screen, f"{HOME}/automation", on="yes")
    assert switches(screen) == [] and "settings do not allow" in screen.page(SETTINGS)


def test_the_owner_switches_the_automation(auto):
    auto.conn.execute("INSERT INTO automation_switches (app_id, switched_on, switched_by, after_step, after_verdict,"
                      " switched_at) VALUES ('demo-shop', 1, 'settings', 0, 0, ?)", (utc_text(auto.clock()),))
    page = auto.page(SETTINGS)
    assert "0 of 3" in page and 'name="on" value="no"' in page
    old = seen(auto)
    send(auto, f"{HOME}/automation", on="no", seen=old)
    page = auto.page(SETTINGS)
    assert switches(auto)[-1] == (0, "owner") and "You switched it off" in page and 'name="on" value="yes"' in page
    # An old page may not forgive what the owner has not seen.
    for stale in (old, "", "x"):
        send(auto, f"{HOME}/automation", on="yes", seen=stale)
        assert len(switches(auto)) == 2 and "The state has changed" in auto.page(SETTINGS)
    send(auto, f"{HOME}/automation", on="yes", seen=seen(auto))
    assert switches(auto)[-1] == (1, "owner")


def test_a_yes_of_the_rules_does_not_look_like_the_owners(auto):
    card = auto.card()
    auto.approve(card)
    assert "Approved by the rules" not in auto.page(f"/cards/{card.id}")
    auto.conn.execute("INSERT INTO automatic_decisions (app_id, card_id, result, rules, engine_version, decided_at)"
                      " VALUES ('demo-shop', ?, 'passed', '{}', 'v', ?)", (card.id, utc_text(auto.clock())))
    assert "Approved by the rules" in auto.page(f"/cards/{card.id}")


@pytest.mark.parametrize("language", ["en", "pl"])
def test_every_state_has_its_words_in_both_languages(auto, language):
    for row in ((1, "settings"), (0, "settings"), (0, "owner")):
        auto.conn.execute("INSERT INTO automation_switches (app_id, switched_on, switched_by, after_step,"
                          " after_verdict, switched_at) VALUES ('demo-shop', ?, ?, 0, 0, ?)",
                          (*row, utc_text(auto.clock())))
        for paused in (True, False):
            set_pause(auto.conn, "demo-shop", paused, "owner", auto.clock())
            assert 'id="switches"' in auto.page(SETTINGS, language)
