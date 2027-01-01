"""The home page: what waits for the owner, what is under way, the applications and the last days."""

import re
from dataclasses import replace
from datetime import timedelta

import pytest
from change_helpers import MATERIAL, change as finished
from fake_cards import needs_data_draft
from panel_data_helpers import fetch, insert, order, step
from projects_helpers import Screen, app_settings, settings, when

from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.db import utc_text
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.types import CardStatus, Decision


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def ready(screen, card, at, letter="b"):
    """A change of the card that can be released; gives its number."""
    store = SqliteChanges(screen.conn)
    store.save(finished(letter, card_id=card.id), at, MATERIAL)
    return store.of_card(card.id)[0].id


def written(screen, card):
    """The run of the workshop that made the change."""
    at = utc_text(screen.clock() - timedelta(hours=10))
    insert(screen.conn, "repairs", card_id=card.id, order_id=0, started_at=at, finished_at=at, reason="ready", attempts=1)


def headline(page):
    return re.search(r"<h1>(.*?)</h1>", page, re.S).group(1)


def section(page, name):
    start = page.index(f'id="{name}"')
    return page[start:page.index("</section>", start)]


def words(part):
    return " ".join(re.sub(r"<[^>]+>", " ", part).split())


def present_step(part):
    """The class and the words of the step where a card stands."""
    found = re.search(r'<li class="now ?(\w*)" aria-current="step"><span>([^<]*)', part)
    return found.group(1), found.group(2)


@pytest.mark.parametrize("count, english, polish", [
    (1, "One card waits for your decision.", "Jedna karta czeka na Twoją decyzję."),
    (2, "2 cards wait for your decision.", "2 karty czekają na Twoją decyzję."),
    (5, "5 cards wait for your decision.", "5 kart czeka na Twoją decyzję."),
    (12, "12 cards wait for your decision.", "12 kart czeka na Twoją decyzję."),
    (22, "22 cards wait for your decision.", "22 karty czekają na Twoją decyzję."),
])
def test_the_headline_says_how_many_cards_wait(tmp_path, count, english, polish):
    screen = Screen(tmp_path, settings(max_open_cards=50)).sign_in()
    for number in range(count):
        screen.card(operation=f"part{number}.run")
    assert headline(screen.page()) == english
    assert headline(screen.page(language="pl")) == polish


def test_when_nothing_waits_it_says_so_and_names_the_next_diagnosis(tmp_path):
    screen = Screen(tmp_path, settings(time_zone="Europe/Warsaw")).sign_in()
    page = screen.page()
    assert headline(page) == "Nothing waits for you."
    assert "next weekly diagnosis: 2026-03-16, 06:00" in page
    assert 'id="waiting"' not in page and 'id="running"' not in page
    screen.card()
    assert "next weekly diagnosis" not in screen.page()


def test_a_waiting_card_has_a_plain_title_its_application_and_a_way_to_decide(screen):
    card = screen.card(cause="The search has no guard. It breaks.")
    part = section(screen.page(), "waiting")
    assert f'<h2 id="card-{card.id}">The search has no guard</h2>' in part
    assert f'aria-describedby="card-{card.id}">Look and decide</a>' in part
    assert f"Demo shop, card {card.id}" in part and "since 2026-03-08" in part
    assert "search.query · internal_error" in part
    assert "18 of 240 search calls" in part
    assert re.search(rf'<a class="button primary" href="/cards/{card.id}"', part)


def test_a_card_without_a_cause_says_that_it_is_not_known(screen):
    problem = screen.problem(operation="thumbnail.make", state="has_card")
    screen.cards.create("demo-shop", needs_data_draft(problem), screen.clock())
    part = section(screen.page(), "waiting")
    assert ">thumbnail.make fails with internal_error</h2>" in part
    assert "Cause not known yet" in part


def test_a_finished_change_waits_before_the_cards_and_leads_to_the_card_and_the_change(screen):
    waiting = screen.card(cause="The first one.")
    fixed = screen.card(operation="cart.add", cause="The cart is slow.")
    screen.approve(fixed)
    ready(screen, fixed, screen.clock() - timedelta(hours=3), "c")
    page = screen.page()
    part = section(page, "waiting")
    assert headline(page) == "2 cards wait for your decision."
    assert part.index("The cart is slow") < part.index("The first one")
    assert "Finished change" in part and "2026-03-10, 06:00 UTC" in part
    assert f'class="button primary" href="/cards/{fixed.id}/changes/{"c" * 40}"' in part
    assert f'href="/cards/{fixed.id}"' in part and f'href="/cards/{waiting.id}"' in part
    assert 'id="running"' not in page


def test_an_approved_card_stands_at_its_fix(screen):
    card = screen.card(cause="The search has no guard.")
    screen.approve(card)
    part = section(screen.page(), "running")
    assert "The search has no guard" in part and f"Demo shop, card {card.id}" in words(part)
    assert f'href="/cards/{card.id}"' in part
    assert present_step(part) == ("", "Fix")


def test_a_released_card_stands_at_the_measuring(screen):
    card = screen.card()
    screen.approve(card)
    screen.conn.execute("UPDATE cards SET status = 'measuring', release_day = '2026-03-09' WHERE id = ?", (card.id,))
    part = section(screen.page(), "running")
    assert present_step(part) == ("", "Measurement")
    assert "Released 2026-03-09" in part


def test_a_release_that_waits_for_the_night_is_shown(screen):
    card = screen.card()
    screen.approve(card)
    screen.cards.set_release(card.id, version="2.4.1")
    part = section(screen.page(), "running")
    assert present_step(part) == ("", "Release")
    assert "Release saved: version 2.4.1" in part


@pytest.mark.parametrize("steps, answer, expected", [
    ((), "approve", ("", "Release")),
    (("merging", "merged"), "approve", ("", "Release")),
    (("merging", "failed"), "approve", ("stopped", "Release")),
    (("deployed", "rolled_back"), "approve", ("stopped", "Release")),
    ((), "reject", ("stopped", "Fix")),
])
def test_the_change_of_a_card_moves_it_along_the_path(screen, steps, answer, expected):
    card = screen.card()
    screen.approve(card)
    made = ready(screen, card, screen.clock() - timedelta(hours=9))
    written(screen, card)
    order(screen.conn, card.id, made, answer, utc_text(screen.clock() - timedelta(hours=8)))
    for hours, name in enumerate(steps):
        step(screen.conn, made, name, utc_text(screen.clock() - timedelta(hours=7 - hours)))
    page = screen.page()
    assert present_step(section(page, "running")) == expected
    assert ("needs your help" in page) == (expected[0] == "stopped")
    assert ("rejected or taken back" in page) == (steps[-1:] == ("rolled_back",) or answer == "reject")
    assert present_step(screen.page(f"/cards/{card.id}")) == expected


@pytest.mark.parametrize("status", ["in_repair", "measuring"])
def test_a_release_that_failed_while_it_was_taken_back_is_not_shown_as_going_well(screen, status):
    card = screen.card()
    screen.approve(card)
    made = ready(screen, card, screen.clock() - timedelta(hours=9))
    for hours, name in enumerate(("deployed", "healthy", "rolling_back", "failed")):
        step(screen.conn, made, name, utc_text(screen.clock() - timedelta(hours=7 - hours)))
    screen.conn.execute("UPDATE cards SET status = ?, release_day = '2026-03-10' WHERE id = ?", (status, card.id))
    part = section(screen.page(), "running")
    assert present_step(part) == ("stopped", "Release")
    assert "The release stopped" in part and "being measured" not in part and "Release saved" not in part
    assert present_step(screen.page(f"/cards/{card.id}")) == ("stopped", "Release")


def broken(screen, days_ago):
    """A closed card whose fix made things worse, and taking it back failed."""
    card = screen.card()
    screen.approve(card)
    made = ready(screen, card, screen.clock() - timedelta(days=30))
    for name in ("deployed", "healthy", "rolling_back", "failed"):
        step(screen.conn, made, name, utc_text(screen.clock() - timedelta(days=days_ago)))
    screen.conn.execute("UPDATE cards SET status = 'closed', release_day = '2026-02-10' WHERE id = ?", (card.id,))


def test_a_closed_card_that_left_the_application_broken_still_asks_for_help(screen):
    broken(screen, days_ago=2)
    page = screen.page()
    assert "needs your help" in page and present_step(section(page, "running")) == ("stopped", "Release")


def test_an_old_failure_of_a_closed_card_is_no_longer_recalled(screen):
    broken(screen, days_ago=20)
    page = screen.page()
    assert "needs your help" not in page and 'id="running"' not in page


def test_a_rejected_change_with_the_workshop_switched_off_is_left_to_the_owner(tmp_path):
    screen = Screen(tmp_path, settings(apps=(app_settings("demo-shop", "Demo shop"),))).sign_in()
    card = screen.card()
    screen.approve(card)
    order(screen.conn, card.id, ready(screen, card, screen.clock() - timedelta(hours=9)), "reject",
          utc_text(screen.clock()))
    part = section(screen.page(), "running")
    assert present_step(part) == ("stopped", "Fix") and "has to be fixed by hand" in part


@pytest.mark.parametrize("code, expected", [("stale", ("", "Fix")), ("closed_path", ("stopped", "Fix"))])
def test_a_change_that_cannot_go_out_stops_only_when_a_new_one_would_not_help(screen, code, expected):
    card = screen.card()
    screen.approve(card)
    made = ready(screen, card, screen.clock() - timedelta(hours=9))
    written(screen, card)
    insert(screen.conn, "release_tries", change_id=made, code=code, last_order=0, tried_at=utc_text(screen.clock()))
    part = section(screen.page(), "running")
    assert present_step(part) == expected
    assert ("settings close for changes" in part) == (code == "closed_path")


def test_a_release_by_hand_after_a_failed_one_counts(screen):
    card = screen.card()
    screen.approve(card)
    step(screen.conn, ready(screen, card, screen.clock() - timedelta(hours=9)), "failed", utc_text(screen.clock()))
    screen.conn.execute("UPDATE cards SET release_version = '2.4.1' WHERE id = ?", (card.id,))
    part = section(screen.page(), "running")
    assert present_step(part) == ("", "Release") and "Release saved: version 2.4.1" in part
    assert present_step(screen.page(f"/cards/{card.id}")) == ("", "Release")


def test_a_change_that_main_has_overtaken_is_written_again_without_the_owner(screen):
    card = screen.card()
    screen.approve(card)
    made = ready(screen, card, screen.clock() - timedelta(hours=9))
    written(screen, card)
    insert(screen.conn, "release_tries", change_id=made, code="stale", last_order=0, tried_at=utc_text(screen.clock()))
    for path in ("/", f"/cards/{card.id}"):
        assert present_step(screen.page(path)) == ("", "Fix"), path


def test_what_stopped_stands_before_what_goes_on(screen):
    stopped, going = screen.card(cause="Stopped one."), screen.card(operation="cart.add", cause="Going one.")
    for card in (stopped, going):
        screen.approve(card)
    order(screen.conn, stopped.id, ready(screen, stopped, screen.clock() - timedelta(hours=9)), "reject",
          utc_text(screen.clock()))
    written(screen, stopped)
    part = section(screen.page(), "running")
    assert part.index("Stopped one") < part.index("Going one")


def test_a_workshop_that_gave_up_says_why(screen):
    card = screen.card()
    screen.approve(card)
    for hours in (9, 8, 7, 6, 5):
        at = utc_text(screen.clock() - timedelta(hours=hours))
        insert(screen.conn, "repairs", card_id=card.id, order_id=0, started_at=at, finished_at=at,
               reason="base_tests_fail", attempts=1)
    part = section(screen.page(), "running")
    assert present_step(part) == ("stopped", "Fix")
    assert "own tests fail even without a change" in part


def test_postponed_and_finished_cards_are_not_on_the_page(screen):
    later, closed = screen.card(cause="Postponed one."), screen.card(operation="cart.add", cause="Closed one.")
    screen.cards.decide(later.id, Decision.LATER, screen.clock())
    screen.approve(closed)
    screen.conn.execute("UPDATE cards SET status = 'closed' WHERE id = ?", (closed.id,))
    page = screen.page()
    assert headline(page) == "Nothing waits for you."
    assert 'id="waiting"' not in page and 'id="running"' not in page


def test_an_application_shows_its_state_and_its_chart(screen):
    screen.fetched(version="2.3.1")
    screen.card()
    screen.failed("my-app", "timeout")
    page = screen.page()
    assert page.index('<ul class="rows apps" id="projects"') < page.index('id="app-demo-shop"')
    shop, mine, new = (screen.part(page, app_id) for app_id in ("demo-shop", "my-app", "new-app"))
    assert '<span class="tag turn">Waits for you</span>' in shop
    assert "Errors per day: Demo shop" in shop and "chart-spark" in shop
    assert "yesterday: 10" in shop
    assert '<span class="tag bad">Download failed</span>' in mine and "yesterday" not in mine
    assert '<span class="tag">No data yet</span>' in new


def test_the_applications_have_named_columns_and_each_row_names_itself(screen):
    screen.fetched()
    page = screen.page()
    names = re.search(r'<div class="columns" aria-hidden="true">(.*?)</div>', page, re.S).group(1)
    assert re.findall(r"<span>(.*?)</span>", names) == [
        "Application", "Errors per day, last 30 days", "Error count", "State"]
    # On a phone the names of the columns are gone, so the row says what its chart shows.
    assert '<small aria-hidden="true">Errors per day, last 30 days</small>' in screen.part(page, "demo-shop")


@pytest.mark.parametrize("state, tag", [
    ("good", '<span class="tag good">Data downloaded</span>'),
    ("repairing", '<span class="tag run">Card under way</span>'),
    ("measuring", '<span class="tag run">Card under way</span>'),
    ("paused", '<span class="tag">Paused</span>'),
])
def test_the_other_states_of_an_application(screen, state, tag):
    screen.fetched()
    if state in ("repairing", "measuring"):
        card = screen.card()
        screen.approve(card)
    if state == "measuring":
        screen.conn.execute("UPDATE cards SET status = 'measuring', release_day = '2026-03-09'")
    if state == "paused":
        set_pause(screen.conn, "demo-shop", True, "owner", when("2026-03-10T08:00:00Z"))
    part = screen.part(screen.page(), "demo-shop")
    assert re.findall(r'<span class="tag.*?</span>', part) == [tag]


def test_a_failure_is_not_hidden_by_a_waiting_card(screen):
    screen.card()
    screen.failed("demo-shop", "timeout")
    part = screen.part(screen.page(), "demo-shop")
    assert "Waits for you" in part and "Download failed" in part


def test_only_the_three_last_days_of_the_history_are_shown(screen):
    for day in (9, 7, 5, 3):
        fetch(screen.conn, f"2026-03-0{day}T02:30:00Z", app="demo-shop", error="timeout")
    part = section(screen.page(), "recent")
    assert "Yesterday" in part and "2026-03-07" in part and "2026-03-05" in part and "2026-03-03" not in part
    assert 'href="/history"' in part


def test_kazimiesh_itself_shows_its_own_part_of_the_limit(tmp_path):
    base = settings()
    screen = Screen(tmp_path, replace(base, apps=(base.apps[0], app_settings("kazimiesh", "Kazimiesh", own=True)))).sign_in()
    screen.cost("kazimiesh", 0.5)
    page = screen.page()
    assert "0.5 of 2 USD" in screen.part(page, "kazimiesh") and "of 2 USD" not in screen.part(page, "demo-shop")


def test_a_busy_day_does_not_push_out_the_days_before(screen):
    for minute in range(40):
        fetch(screen.conn, f"2026-03-09T02:{minute:02}:00Z", app="demo-shop", error="timeout")
    fetch(screen.conn, "2026-03-07T02:30:00Z", app="demo-shop", error="timeout")
    part = section(screen.page(), "recent")
    assert part.count("took too long") == 41 and "2026-03-07" in part


def test_a_new_panel_has_an_empty_history(screen):
    assert "Nothing has happened yet" in section(screen.page(), "recent")


def test_without_applications_the_page_opens_with_how_to_add_one(tmp_path):
    page = Screen(tmp_path, settings(apps=())).sign_in().page()
    assert "<details open>" in page and "next weekly diagnosis" not in page
    assert 'id="projects"' in page


def test_words_from_outside_are_only_text(tmp_path):
    base = settings()
    apps = (replace(base.apps[0], name="<b>shop</b>"), *base.apps[1:])
    screen = Screen(tmp_path, replace(base, apps=apps)).sign_in()
    screen.card(cause="<script>alert(1)</script>", evidence="<img src=x>")
    page = screen.page()
    assert "<script" not in page and "<img" not in page and "<b>shop" not in page


def test_a_panel_of_cards_only_keeps_every_card_within_reach(panel):
    panel.cards.create("demo-shop", needs_data_draft(), panel.clock())
    panel.cards.set_status(4, CardStatus.REJECTED)
    page = panel.client.get("/").text
    assert headline(page) == "2 cards wait for your decision."
    assert "An empty query is not handled" in section(page, "waiting")
    assert 'href="/cards/3"' in section(page, "running")
    rest = section(page, "others")
    assert 'href="/cards/4"' in rest and "Rejected" in rest
    assert 'id="projects"' not in page and 'id="recent"' not in page
