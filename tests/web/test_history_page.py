"""The page of the history: all applications in one line, a filter and older pages."""

import re
from datetime import timedelta
from html import unescape

import pytest
from panel_data_helpers import fetch
from projects_helpers import Screen, settings

from kazimiesh.core.db import utc_text


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def content(page):
    return page[page.index("<main"):page.index("</main>")]


def failures(screen, count, app="demo-shop"):
    """One failed download an hour, each with a code of its own."""
    for number in range(count):
        fetch(screen.conn, utc_text(screen.clock() - timedelta(hours=number)), app=app, error=f"exit_{number}")


def codes(page):
    return [int(code) for code in re.findall(r"\(exit_(\d+)\)", page)]


def link(page, words):
    return unescape(re.search(rf'<a[^>]* href="([^"]+)"[^>]*>{words}</a>', content(page)).group(1))


def test_the_events_of_all_applications_stand_in_one_line(screen):
    card = screen.card(cause="The search has no guard.")
    screen.failed("my-app", "timeout")
    page = content(screen.page("/history"))
    assert page.index("My app") < page.index(f"New card {card.id}")
    assert "Demo shop: The search has no guard" in page and f'href="/cards/{card.id}"' in page
    assert "<h2>Today</h2>" in page and "2026-03-08" in page


def test_the_filter_leaves_one_application_and_says_which(screen):
    screen.card()
    screen.failed("my-app", "timeout")
    page = screen.page("/history")
    assert re.search(r'<a href="/history" aria-current="page">All projects</a>', content(page))
    assert link(page, "My app") == "/history?app=my-app"
    page = screen.page("/history?app=my-app")
    assert "took too long" in page and "New card" not in page
    assert re.findall(r'<a href="([^"]+)" aria-current="page"', content(page)) == ["/history?app=my-app"]


def test_the_filter_is_a_row_of_tabs_above_a_panel_of_events(screen):
    screen.failed("my-app", "timeout")
    page = content(screen.page("/history"))
    assert page.index('<nav class="tabs" aria-label="Project">') < page.index('<div class="panel events">')


def test_an_application_that_left_the_settings_can_be_chosen(screen):
    screen.card("old-app")
    assert "New card" in screen.page("/history?app=old-app")


@pytest.mark.parametrize("app", ["", "&before="])
def test_an_empty_filter_means_all(screen, app):
    screen.failed("my-app", "timeout")
    assert "took too long" in screen.page(f"/history?app={app}")


def test_older_pages_go_on_where_the_last_one_ended(screen):
    failures(screen, 70)
    failures(screen, 3, app="my-app")
    seen, path = [], "/history?app=demo-shop"
    for _ in range(3):
        page = screen.page(path)
        seen += codes(page)
        if "Older" in content(page):
            path = link(page, "Older")
            assert "app=demo-shop" in path
    assert seen == list(range(70))
    assert "Older" not in content(page)
    assert link(page, "Back to the newest") == "/history?app=demo-shop"


def test_the_first_page_has_no_way_back(screen):
    assert "Back to the newest" not in screen.page("/history")


@pytest.mark.parametrize("before", ["nonsense", "9999-99-99T99:99:99Z~01~1", "%00", "'%20OR%201", "a" * 3000,
                                    "2026-03-10T09:00:00Z~01~" + "9" * 40])
def test_a_wrong_place_starts_from_the_newest(screen, before):
    answer = screen.client.get(f"/history?app=my-app&before={before}")
    assert answer.status_code == 303 and answer.headers["location"] == "/history?app=my-app"


@pytest.mark.parametrize("app", ["nope", "NOPE", "%00", "<script>", "a" * 3000])
def test_an_unknown_application_is_not_found(screen, app):
    answer = screen.client.get(f"/history?app={app}")
    assert answer.status_code == 404 and "There is no such application" in answer.text
    assert "<script" not in answer.text


def test_an_empty_history_says_so(screen):
    assert "Nothing has happened yet" in screen.page("/history")
    assert "Nothing has happened in this project yet" in screen.page("/history?app=my-app")


@pytest.mark.parametrize("language, words", [("en", "no connected applications"), ("pl", "nie ma podłączonych aplikacji")])
def test_a_panel_without_projects_explains_the_empty_page(panel, language, words):
    for path in ("/history", "/history?app=nope&before=nonsense"):
        answer = panel.client.get(path, headers={"accept-language": language})
        assert answer.status_code == 200 and words in answer.text
        assert "All projects" not in answer.text


def test_a_panel_with_an_empty_list_of_projects_still_shows_what_happened(tmp_path):
    screen = Screen(tmp_path, settings(apps=())).sign_in()
    assert "no connected applications" in screen.page("/history")
    screen.failed("old-app", "timeout")
    page = screen.page("/history")
    assert "took too long" in page and "no connected applications" not in page
