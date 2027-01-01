"""The page of one application: a head that is always there, and five tabs with addresses of their own."""

import re
from dataclasses import replace
from datetime import timedelta

import pytest
from projects_helpers import HOST, USER, Screen, settings, when

from kazimiesh.core.pauses import read_pause
from kazimiesh.core.settings import AppSettings

HOME = "/projects/demo-shop"
TABS = ("", "/problems", "/history", "/costs", "/settings")


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def content(page):
    """The page without its menu, which names every application and address."""
    return page[page.index("<main"):page.index("</main>")]


def tabs_of(page):
    return page[page.index('class="tabs"'):page.index("</nav>", page.index('class="tabs"'))]


def csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


@pytest.mark.parametrize("tab", TABS)
def test_every_tab_has_an_address_and_is_marked(screen, tab):
    page = screen.page(HOME + tab)
    links = re.findall(r'<a href="([^"]+)"( aria-current="page")?', tabs_of(page))
    assert [address for address, _ in links] == [HOME + name for name in TABS]
    assert [address for address, here in links if here] == [HOME + tab]


@pytest.mark.parametrize("tab", TABS)
def test_every_tab_needs_the_owner_and_a_known_application(tmp_path, tab):
    screen = Screen(tmp_path)
    answer = screen.client.get(HOME + tab)
    assert answer.status_code == 303 and answer.headers["location"] == f"/login?next={HOME}{tab}"
    screen.sign_in()
    for app_id in ("nope", "NOPE", "a" * 60):
        answer = screen.client.get(f"/projects/{app_id}{tab}")
        assert answer.status_code == 404 and "There is no such application" in answer.text


def test_an_address_that_is_no_tab(screen):
    assert screen.client.get(f"{HOME}/nothing").status_code == 404


@pytest.mark.parametrize("tab", TABS)
def test_the_head_says_the_state_on_every_tab(screen, tab):
    screen.fetched(version="2.3.1", at=when("2026-03-10T02:30:00Z"))
    screen.card()
    screen.approve(screen.card(operation="cart.add"))
    screen.cost("demo-shop", 1.25)
    page = content(screen.page(HOME + tab))
    for words in ("Last data: 2026-03-10, 02:30 UTC", "2.3.1", "Waiting for you: 1", "1.25 USD",
                  "Writing fixes: on", "Releasing: off"):
        assert words in page, words
    assert re.search(r"<dt>In repair</dt><dd>1</dd>", page)


@pytest.mark.parametrize("tab", TABS)
def test_no_tab_shows_a_server_a_key_or_a_path(screen, tab):
    page = screen.page(HOME + tab)
    for secret in (HOST, USER, "2222", "SECRET", "git.demo-shop.invalid", "/srv/demo-shop"):
        assert secret not in page, secret


@pytest.mark.parametrize("tab", TABS)
@pytest.mark.parametrize("language", ["en", "pl"])
def test_every_tab_of_every_application_renders_without_scripts(screen, language, tab):
    screen.fetched()
    screen.failed("my-app", "exit_255")
    screen.card()
    screen.card("old-app")
    for app_id in ("demo-shop", "my-app", "new-app", "old-app"):
        page = screen.page(f"/projects/{app_id}{tab}", language)
        assert f'<html lang="{language}">' in page
        assert not re.search(r"<script|<style|\sstyle=|\son\w+=|javascript:", page)


def test_the_chart_marks_the_cards(screen):
    screen.fetched()
    card = screen.card()
    page = content(screen.page(HOME))
    assert "chart-large" in page and "Errors per day: Demo shop" in page
    assert '<text class="marker-label"' in page and f"Card {card.id}</text>" in page


def test_an_application_without_data_has_words_and_no_empty_chart(screen):
    page = content(screen.page("/projects/new-app"))
    assert "chart-large" not in page and "No data yet. The data are downloaded every night at 02:30 UTC" in page


# --- Cards -------------------------------------------------------------------------------------------

def test_a_card_has_its_plain_title_and_its_state(screen):
    card = screen.card(cause="The search has no guard. It breaks.")
    page = content(screen.page(HOME))
    assert f'<a class="title" href="/cards/{card.id}">The search has no guard</a>' in page
    assert '<span class="tag turn">Waiting for you</span>' in page
    assert f"Card {card.id}" in page and "search.query" in page  # the names from the code stay, small


def test_the_loud_colour_marks_only_what_waits_for_the_owner(screen):
    card = screen.card()
    screen.approve(card)
    page = content(screen.page(HOME))
    assert '<span class="tag run">In repair</span>' in page and "tag turn" not in page
    screen.conn.execute("UPDATE cards SET status = 'rejected'")
    assert '<span class="tag">Rejected</span>' in content(screen.page(HOME))


def test_the_states_are_counted_above_the_cards(screen):
    for name in ("one.a", "two.b", "three.c"):
        screen.card(operation=name)
    screen.conn.execute("UPDATE cards SET status = 'rejected' WHERE id > 1")
    page = content(screen.page(HOME, "pl"))
    counts = page[page.index('class="counts"'):page.index('class="rows"')]
    assert "Czeka na Twoją decyzję: 1" in counts and "Odrzucona: 2" in counts


def test_repeated_work_is_named_even_when_the_card_has_a_cause(screen):
    screen.card(cause="The job forgets.")
    screen.conn.execute("UPDATE problems SET kind = 'repeated_work', error_type = NULL")
    assert "repeated work" in content(screen.page(HOME))


def test_the_cards_that_wait_come_first(screen):
    approved, waiting = screen.card(), screen.card(operation="cart.add")
    screen.approve(approved)
    page = content(screen.page(HOME))
    assert page.index(f'href="/cards/{waiting.id}"') < page.index(f'href="/cards/{approved.id}"')


def test_a_card_waiting_long_for_its_release_reminds(screen):
    # The workshop would release its own change, so this application has none.
    screen.approve(screen.card("my-app"))
    screen.clock.now += timedelta(days=70)
    screen.sign_in()
    assert "You approved 71 days ago" in content(screen.page("/projects/my-app"))


def test_the_cards_of_an_application_that_left_the_settings(screen):
    card = screen.card("old-app")
    page = content(screen.page("/projects/old-app"))
    assert "not in the settings" in page and f'href="/cards/{card.id}"' in page
    assert "/pause" not in page
    for tab in ("/problems", "/settings"):
        assert "not in the settings" in content(screen.page(f"/projects/old-app{tab}"))


# --- Problems without a card -------------------------------------------------------------------------

def test_a_problem_without_a_card_has_plain_words_and_its_reason(screen):
    screen.fetched()
    screen.queue.refresh("demo-shop", screen.clock().date())
    page = content(screen.page(f"{HOME}/problems"))
    assert "search.query fails with internal_error" in page and "Waits for the diagnosis on 2026-03-16" in page
    page = content(screen.page(f"{HOME}/problems", "pl"))
    assert "search.query kończy się błędem internal_error" in page


# --- History -----------------------------------------------------------------------------------------

def test_the_history_is_only_of_this_application_and_does_not_repeat_its_name(screen):
    mine, other = screen.card(cause="Mine is broken."), screen.card("my-app", cause="Other is broken.")
    page = content(screen.page(f"{HOME}/history"))
    assert f"New card {mine.id}" in page and "Mine is broken" in page
    assert f"New card {other.id}" not in page and "Other is broken" not in page
    assert "<small>Demo shop" not in page


def test_older_pages_of_the_history(screen):
    for days in range(40, 0, -1):
        screen.failed("demo-shop", f"exit_{100 + days}", screen.clock() - timedelta(days=days))
    first = content(screen.page(f"{HOME}/history"))
    assert "exit_101" in first and "exit_131" not in first and "Newest" not in first
    older = re.search(rf'href="({HOME}/history\?before=[^"]+)"', first).group(1)
    assert ":" not in older.split("?")[1]
    second = content(screen.page(older))
    second = second[second.index('class="tabs"'):]  # the head still tells of the newest failure
    assert "exit_131" in second and "exit_101" not in second
    assert "?before=" not in second and f'class="button" href="{HOME}/history"' in second


@pytest.mark.parametrize("before", ["", "x", "2026-99-99T99:99:99Z~00~1", "2026-03-01T00:00:00Z~00~" + "9" * 40,
                                    "\0", "' OR 1", "2001-01-01T00:00:00Z~00~1"])
def test_a_wrong_place_in_the_history_gives_the_newest_page(screen, before):
    card = screen.card()
    answer = screen.client.get(f"{HOME}/history", params={"before": before})
    assert answer.status_code == 200 and f"New card {card.id}" in answer.text


def test_the_numbers_of_the_downloads_stay_under_the_history(screen):
    screen.fetched(version="2.3.1")
    page = content(screen.page(f"{HOME}/history"))
    assert page.index('class="day"') < page.index("<details") < page.index('id="downloads"') < page.index('id="runs"')
    assert re.search(r"\d+ rows, days \S+ to \S+, version 2\.3\.1", page)


# --- The look of tables ------------------------------------------------------------------------------

def test_every_value_of_a_card_row_is_named_for_a_narrow_screen(screen):
    screen.card()
    page = content(screen.page(HOME))
    row = page[page.index('class="rows"'):page.index("</ul>", page.index('class="rows"'))]
    assert re.findall(r'<span class="key">([^<]*): </span>', row) == ["Risk", "Date", "State"]


def test_the_cost_table_labels_each_amount(screen):
    screen.cost("demo-shop", 1.25)
    page = content(screen.page(f"{HOME}/costs"))
    assert re.findall(r'data-label="([^"]+)"', page) == ["Diagnosis", "Workshop", "Together"]


# --- Switches ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("tab", TABS)
def test_the_pause_in_the_head_returns_to_the_same_tab(screen, tab):
    for value, words in (("yes", "Saved. The application is paused."), ("no", "Saved. The application goes on.")):
        page = content(screen.page(HOME + tab))
        form = page[page.index(f'action="{HOME}/pause"'):]
        form = form[:form.index("</form>")]
        sent = dict(re.findall(r'name="(\w+)" value="([^"]*)"', form))
        assert sent["paused"] == value
        answer = screen.client.post(f"{HOME}/pause", data=sent)
        assert answer.status_code == 303 and answer.headers["location"] == HOME + tab
        assert words in screen.page(HOME + tab)
        assert read_pause(screen.conn, "demo-shop").paused == (value == "yes")


@pytest.mark.parametrize("tab", ["nothing", "//evil.example", "../../login", "pause"])
def test_a_switch_returns_only_to_a_known_tab(screen, tab):
    answer = screen.client.post(f"{HOME}/pause", data={"csrf": csrf(screen.page(HOME)), "paused": "yes", "tab": tab})
    assert answer.headers["location"] == HOME


@pytest.mark.parametrize("tab", TABS)
def test_the_change_of_the_language_stays_on_the_tab(screen, tab):
    page = screen.page(HOME + tab)
    assert re.findall(r'name="next" value="([^"]+)"', page) == [HOME + tab] * 2
    csrf = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    answer = screen.client.post("/language", data={"csrf": csrf, "lang": "pl", "next": HOME + tab})
    assert answer.headers["location"] == HOME + tab


def test_its_own_application_says_that_it_changes_nothing_in_itself(tmp_path):
    known = settings()
    own = AppSettings("kazimiesh", "Kazimiesh", None, "/app/src", own=True)
    screen = Screen(tmp_path, replace(known, apps=(*known.apps, own))).sign_in()
    page = content(screen.page("/projects/kazimiesh"))
    assert "It writes no change to itself" in page and "of 2 USD" in page and "Writing fixes" not in page
    screen.conn.close()
