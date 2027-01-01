import html
import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from projects_helpers import Screen, app_settings, settings
from web_helpers import BASE, HASH, PASSWORD

from kazimiesh.analytics.report import report
from kazimiesh.core.db import utc_text
from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.settings import AppSettings
from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.web.app import WebConfig, create_app

SITE = AppSettings("demo-site", "Demo site", None, "", project="demo", connection="connector")


def shop(tmp_path, **more):
    """A project of two parts, an application and a site without an export or code, beside one of one part."""
    apps = (app_settings("demo-shop", "Demo shop", project="demo"), app_settings("my-app", "My app"), SITE)
    profile = """\
name: Demo store
goal: More visitors finish an order.
target: {app: demo-shop, path: buy, from: product, to: order, value: 0.05}
paths:
  buy: {app: demo-shop, steps: [product, cart, order]}
actions: {demo-shop: [add-to-cart]}
metrics:
  load-time: {app: demo-shop, better: lower, areas: [home]}
"""
    return Screen(tmp_path, with_profiles(settings(apps=apps, **more), {"demo": profile}), ideas=True).sign_in()


def text_of(screen, path, language="en"):
    return html.unescape(screen.page(path, language))


def refused(screen, value):
    screen.fetched()
    screen.conn.execute("UPDATE fetches SET observations_refused = ?", (value,))


def test_parts_of_one_project_stand_together_under_its_name(tmp_path):
    page = shop(tmp_path).page("/")
    group = page.index('class="group"')
    assert "Demo store" in page[group:page.index("</li>", group)]
    # Both parts of the project follow the name, before the next project begins.
    assert group < page.index('id="app-demo-shop"') < page.index('id="app-demo-site"') < page.index('id="app-my-app"')
    assert page.count('class="group"') == 1
    # The next project is not taken for a part of it.
    assert 'class="after-group"' in page[page.rindex("<li", 0, page.index('id="app-my-app"')):page.index('id="app-my-app"') + 60]


def test_the_menu_keeps_parts_together(tmp_path):
    page = shop(tmp_path).page("/")
    menu = page[page.index('aria-labelledby="nav-projects-side"'):page.index("</aside>")]
    assert menu.index("/projects/demo-shop") < menu.index("/projects/demo-site") < menu.index("/projects/my-app")


def test_a_project_of_one_part_looks_as_before(tmp_path):
    screen = Screen(tmp_path).sign_in()
    assert 'class="group"' not in screen.page("/")


def test_a_part_without_an_export_is_not_called_waiting_for_data(tmp_path):
    screen = shop(tmp_path)
    row = html.unescape(screen.part(screen.page("/"), "demo-site"))
    assert "every night" not in row and "No data yet" not in row and "No export" in row
    page = text_of(screen, "/projects/demo-site")
    assert "every night" not in page


def test_the_settings_tab_shows_goal_path_and_level(tmp_path):
    screen = shop(tmp_path)
    page = text_of(screen, "/projects/demo-shop/settings")
    for part in ("Demo store", "More visitors finish an order.", "product → cart → order", "add-to-cart",
                 "load-time", "5%", "Module"):
        assert part in page, part
    assert "Connector" in text_of(screen, "/projects/demo-site/settings")
    assert "product → cart" not in text_of(screen, "/projects/my-app/settings")


def test_it_says_what_is_not_seen(tmp_path):
    screen = shop(tmp_path)
    page = text_of(screen, "/projects/demo-site/settings", "pl")
    for line in ("Nie widać błędów", "Nie widać kodu", "Nie widać ścieżek"):
        assert line in page, line
    assert "kopia położona na tym serwerze" not in page


def test_what_is_seen_is_not_called_unseen(tmp_path):
    screen = shop(tmp_path)
    day = screen.clock().date() - timedelta(days=28)
    SqliteObservations(screen.conn).save("demo-shop", "app", day, day, [step(day)])
    page = text_of(screen, "/projects/demo-shop/settings")
    for line in ("Errors are not seen", "Code is not seen", "Paths are not seen"):
        assert line not in page, line


@pytest.mark.parametrize("rows", [[], ["load time"]])
def test_a_download_without_steps_or_buttons_shows_no_paths(tmp_path, rows):
    screen = shop(tmp_path)
    day = screen.clock().date() - timedelta(days=2)
    found = [Observation(ObservationKind.METRIC, day, "load-time", device="phone", value=2.0)] if rows else []
    SqliteObservations(screen.conn).save("demo-shop", "app", day, day, found)
    assert "Paths are not seen" in text_of(screen, "/projects/demo-shop/settings")


def step(day):
    return Observation(ObservationKind.STEP_COUNT, day, "buy", step="cart", device="phone", count=1)


def test_observations_older_than_four_weeks_are_not_seen(tmp_path):
    screen = shop(tmp_path)
    day = screen.clock().date() - timedelta(days=29)
    SqliteObservations(screen.conn).save("demo-shop", "app", day, day, [step(day)])
    assert "Paths are not seen" in text_of(screen, "/projects/demo-shop/settings")


@pytest.mark.parametrize("value, words", [
    ('{"unknown_name": 2}', ["2", "profile does not know", "renamed"]),
    ('{"no_profile": 5}', ["5", "no profile"]),
    ('{"too_many_observations": 6000}', ["6000", "Too many"]),
    ('{"bad_value": 1, "duplicate": 2}', ["broken (1, bad_value)", "skipped (2)"]),
    ('{"a_code_of_tomorrow": 4}', ["4", "a_code_of_tomorrow"]),
    ('{"not_kept_yet": 3}', ["3", "does not keep them yet"]),
])
def test_refused_observations_are_told_with_their_reason(tmp_path, value, words):
    screen = shop(tmp_path)
    refused(screen, value)
    page = text_of(screen, "/projects/demo-shop")
    for word in words:
        assert word in page, word


def test_skipped_rows_are_not_called_a_lost_download(tmp_path):
    screen = shop(tmp_path)
    refused(screen, '{"duplicate": 1, "outside_period": 2}')
    page = text_of(screen, "/projects/demo-shop")
    assert "skipped (3)" in page and "broken" not in page and "no counts of this download" not in page


@pytest.mark.parametrize("value", [None, "not json", "[]", '{"unknown_name": "x"}', "{}"])
def test_a_strange_note_about_observations_breaks_no_page(tmp_path, value):
    screen = shop(tmp_path)
    refused(screen, value)
    for path in ("/projects/demo-shop", "/projects/demo-shop/history"):
        screen.page(path)


def cost(screen, usd, idea_id=None):
    screen.conn.execute(
        "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at, idea_id)"
        " VALUES ('demo-shop', 'm', 1, 1, ?, ?, ?)", (int(usd * 1_000_000), utc_text(screen.clock()), idea_id))


def test_costs_name_ideas_apart(tmp_path):
    screen = shop(tmp_path)
    cost(screen, 1.0)
    assert "Ideas" not in screen.page("/projects/demo-shop/costs").split("<table")[1]
    cost(screen, 0.25, idea_id=1)
    page = screen.page("/projects/demo-shop/costs")
    table = page[page.index("<table"):]
    assert "Ideas" in table and "0.25 USD" in table and "1.25 USD" in table
    assert "1 USD" in table  # the diagnosis no longer holds the money of ideas


def test_the_score_names_the_cost_of_ideas(tmp_path):
    screen = shop(tmp_path)
    app = create_app(screen.cards, WebConfig(password_hash=HASH, public_url=BASE), screen.clock,
                     analytics=lambda filters: report(screen.conn, filters, screen.clock()))
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    token = re.search(r'name="csrf" value="([^"]+)"', client.get("/login").text).group(1)
    client.post("/login", data={"csrf": token, "password": PASSWORD})
    cost(screen, 1.0)
    assert "spent on ideas" not in client.get("/analytics", headers={"accept-language": "en"}).text
    cost(screen, 0.25, idea_id=1)
    assert "spent on ideas" in client.get("/analytics", headers={"accept-language": "en"}).text
