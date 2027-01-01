"""The frame of every page: the menu, the applications, the limit, the language and the way out."""

import html
import re
from dataclasses import replace
from decimal import Decimal

import pytest
from projects_helpers import Screen, settings, when

from kazimiesh.core.pauses import set_pause


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def side(page):
    return page[page.index('<aside class="side"'):page.index("</aside>")]


def top(page):
    """The bar of a narrow screen, with the same menu inside."""
    return page[page.index('<header class="top"'):page.index("</header>")]


def entry(page, app_id):
    """The link of one application in the menu."""
    return re.search(rf'<a href="/projects/{app_id}".*?</a>', side(page), re.S).group()


def test_the_menu_leads_everywhere(screen):
    card = screen.card()
    for path in ("/", "/history", "/projects/demo-shop", f"/cards/{card.id}"):
        page = screen.page(path)
        for part in (side(page), top(page)):  # on a computer, on a phone
            for address in ("/", "/history", "/projects/demo-shop", "/projects/my-app", "/projects/new-app"):
                assert f'<a href="{address}"' in part, (path, address)
            assert 'action="/language"' in part and 'action="/logout"' in part


def test_the_menu_shows_where_you_are(screen):
    card = screen.card("my-app")
    marked = lambda part: re.findall(r'<a href="([^"]+)"[^>]* aria-current="(\w+)"', part)
    assert marked(side(screen.page("/"))) == [("/", "page")] == marked(top(screen.page("/")))
    assert marked(side(screen.page("/history"))) == [("/history", "page")] == marked(top(screen.page("/history")))
    for part in (side, top):
        assert marked(part(screen.page("/projects/my-app"))) == [("/projects/my-app", "page")]
        assert marked(part(screen.page(f"/cards/{card.id}"))) == [("/projects/my-app", "true")]


def test_the_bar_says_what_waits_while_its_menu_is_closed(screen):
    screen.card()
    summary = re.search(r"<summary>.*?</summary>", top(screen.page("/history")), re.S).group()
    assert "Menu" in summary and re.search(r'class="number">1 ', summary)
    assert "<details open" not in top(screen.page("/history"))


def test_no_name_on_a_page_is_given_twice(screen):
    for path in ("/", "/history", "/projects/demo-shop"):
        ids = re.findall(r'\sid="([^"]+)"', screen.page(path))
        assert len(ids) == len(set(ids)), path


def test_the_menu_counts_what_waits_for_the_owner(screen):
    assert 'class="number"' not in screen.page("/history")
    screen.card()
    screen.approve(screen.card(operation="cart.add"))
    screen.card("my-app")
    page = screen.page("/history")
    assert re.search(r'class="number">1 ', entry(page, "demo-shop"))
    assert re.search(r'class="number">1 ', entry(page, "my-app"))
    assert 'class="number"' not in entry(page, "new-app")
    assert re.search(r'<a href="/"[^>]*>Today <span class="number">2 ', side(page))
    assert re.search(r'<a href="/"[^>]*>Today <span class="number">2 ', top(page))


def test_the_dot_of_an_application_is_said_in_words_too(screen):
    screen.fetched("demo-shop")
    screen.failed("my-app", "timeout")
    page = screen.page("/history")
    assert 'class="dot good"' in entry(page, "demo-shop") and "last download succeeded" in entry(page, "demo-shop")
    assert 'class="dot bad"' in entry(page, "my-app") and "last download failed" in entry(page, "my-app")
    assert 'class="dot"' in entry(page, "new-app") and "no data yet" in entry(page, "new-app")
    set_pause(screen.conn, "demo-shop", True, "owner", when("2026-03-10T08:00:00Z"))
    assert 'class="dot"' in entry(screen.page("/history"), "demo-shop")
    assert "paused" in entry(screen.page("/history"), "demo-shop")


def test_an_application_that_left_the_settings_stays_in_the_menu(screen):
    screen.card("old-app")
    assert "not in the settings" in entry(screen.page("/history"), "old-app")


def test_the_limit_of_the_models_is_on_every_page(screen):
    screen.cost("demo-shop", 1.5)
    assert "1.5 of 10 USD" in side(screen.page("/history"))
    assert '<progress max="10" value="1.5"' in side(screen.page("/history"))
    assert "1,5 z 10 USD" in side(screen.page("/history", "pl"))


def test_a_limit_of_zero_is_no_error(tmp_path):
    screen = Screen(tmp_path, settings(monthly_limit_usd=Decimal("0"))).sign_in()
    assert "0 of 0 USD" in side(screen.page("/history")) and "<progress" not in side(screen.page("/history"))


def test_a_name_in_the_menu_is_only_text(tmp_path):
    known = settings()
    apps = (replace(known.apps[0], name="<script>x</script>"), *known.apps[1:])
    assert "&lt;script&gt;" in side(Screen(tmp_path, replace(known, apps=apps)).sign_in().page("/history"))


def test_a_visitor_sees_no_menu(anonymous):
    for path in ("/login", "/nope"):
        page = anonymous.client.get(path).text
        assert 'class="side"' not in page and 'class="top"' not in page and "/history" not in page


def test_a_panel_of_cards_only_has_a_menu_without_applications(panel):
    page = panel.client.get("/").text
    assert "/projects/" not in page and "<progress" not in page
    assert re.search(r'<a href="/"[^>]*>Today <span class="number">2 ', side(page))


@pytest.mark.parametrize("language, title", [("en", "History"), ("pl", "Historia")])
def test_the_history_has_its_page(screen, language, title):
    page = screen.page("/history", language)
    assert f"<h1>{title}</h1>" in page and 'class="area-history' in page


def test_signing_in_and_the_language_lead_back_to_the_history(tmp_path):
    screen = Screen(tmp_path)
    assert screen.client.get("/history").headers["location"] == "/login?next=/history"
    csrf = re.search(r'name="csrf" value="([^"]+)"', screen.sign_in().page("/history")).group(1)
    answer = screen.client.post("/language", data={"csrf": csrf, "lang": "pl", "next": "/history"})
    assert answer.headers["location"] == "/history"


def test_no_page_has_scripts_or_styles_of_its_own(screen):
    card = screen.card()
    for path in ("/", "/history", "/projects/demo-shop", f"/cards/{card.id}"):
        page = screen.page(path)
        assert not re.search(r"<script|<style|\sstyle=|\son\w+=|javascript:", page), path


def test_the_font_is_served_from_the_panel_itself(anonymous):
    styles = anonymous.client.get("/static/style.css").text
    addresses = re.findall(r'url\("([^"]+)"\)', styles)
    assert len(addresses) == 2 and "http" not in styles
    for address in addresses:
        answer = anonymous.client.get(address)
        assert answer.status_code == 200 and answer.content[:4] == b"wOF2"
        assert answer.headers["content-type"] == "font/woff2" and "max-age" in answer.headers["cache-control"]


@pytest.mark.parametrize("name", ["OFL.txt", "nope.woff2", "..%2Fcommon.css", "%2e%2e%2f%2e%2e%2fapp.py"])
def test_only_the_fonts_are_given_out(anonymous, name):
    assert anonymous.client.get(f"/static/fonts/{name}").status_code == 404


def test_the_button_keeps_its_distance_from_a_field_that_a_password_manager_changed(anonymous):
    # Such an extension puts its own element after the field, so a rule for the next neighbour is not enough.
    assert 'input:not([type="hidden"]) ~ button' in anonymous.client.get("/static/style.css").text


CURSOR = "before=2026-03-09T05%3A00%3A00Z~04~1"


@pytest.mark.parametrize("address", [
    "/projects/demo-shop/costs", "/projects/demo-shop/history", f"/projects/demo-shop/history?{CURSOR}",
    "/history?app=demo-shop", f"/history?{CURSOR}", f"/history?app=demo-shop&{CURSOR}",
])
def test_the_language_and_signing_in_keep_the_place(screen, address):
    page = screen.page(address)
    form = page[page.index('action="/language"'):]
    kept = html.unescape(re.search(r'name="next" value="([^"]*)"', form).group(1))
    assert kept == address
    token = re.search(r'name="csrf" value="([^"]+)"', form).group(1)
    answer = screen.client.post("/language", data={"csrf": token, "lang": "pl", "next": kept})
    assert answer.headers["location"] == address
    screen.client.cookies.clear()
    asked = screen.client.get(address).headers["location"]
    assert asked.startswith("/login?next=")
    # The address travels inside another one, so its own signs must not end it.
    assert f'name="next" value="{html.escape(address)}"' in screen.client.get(asked).text


def test_an_address_with_unknown_questions_keeps_only_its_path(screen):
    assert 'name="next" value="/history"' in screen.page("/history?app=demo-shop&x=1")


@pytest.mark.parametrize("address", ["/cards/999", "/nothing", "/history?app=nope"])
def test_a_page_that_is_not_there_has_a_heading(screen, address):
    page = screen.client.get(address)
    # A role on the heading itself would take the heading away from a screen reader.
    assert page.status_code == 404 and len(re.findall(r"<h1>[^<]+</h1>", page.text)) == 1


def test_the_language_of_the_sign_in_page_keeps_the_way_back(screen):
    screen.client.cookies.clear()
    page = screen.client.get("/history?app=demo-shop", follow_redirects=True).text
    assert re.findall(r'name="next" value="([^"]*)"', page) == ["/history?app=demo-shop"] * 2


def test_the_way_past_the_menu_is_not_covered_by_the_bar(anonymous):
    styles = anonymous.client.get("/static/style.css").text
    skip, bar = (int(re.search(rule + r" \{[^}]*z-index: (\d+)", styles).group(1)) for rule in (r"\.skip", r"\.top"))
    assert skip > bar
