"""The sentences and charts every screen shares, over the rows the engine writes."""

from datetime import UTC, date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from panel_data_helpers import change, decision, fetch, order, step, verdict
from projects_helpers import Screen, settings
from web_helpers import BASE, HASH

from kazimiesh.core.db import utc_text
from kazimiesh.web import story
from kazimiesh.web.config import WebConfig
from kazimiesh.web.panel import Panel
from kazimiesh.web.projects import Projects
from kazimiesh.web.texts import LANGUAGES
from kazimiesh.web.timeline import Kind


@pytest.fixture
def screen(tmp_path):
    return Screen(tmp_path)


def panel_of(screen, **more):
    return Panel(screen.cards, WebConfig(HASH, BASE), screen.clock,
                 projects=Projects(screen.conn, settings(**more)))


def entries(panel, language="en", **options):
    events = panel.projects.history(panel.zone, limit=100).events
    return [entry for day in story.days(panel, language, events, **options) for entry in day["entries"]]


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_kind_of_event_has_a_sentence(screen, language):
    now, conn = screen.clock(), screen.conn

    def at(hours):
        return utc_text(now - timedelta(hours=hours))

    for days in (9, 8, 7):
        fetch(conn, utc_text(now - timedelta(days=days)))
    fetch(conn, at(80), rejected='["bad_row"]')
    fetch(conn, at(79), error="timeout")
    problem = screen.problem()
    screen.diagnosed("demo-shop", problem, now - timedelta(hours=60))
    card = screen.card(operation="cart.add")
    for hours, kind in ((30, "later"), (29, "no"), (28, "yes")):
        decision(conn, card.id, at(hours), kind, "not_worth_it" if kind == "no" else None)
    made = change(conn, card.id, at(27))
    change(conn, card.id, at(26), commit="c" * 40, tests_passed=0)
    for hours, kind in enumerate(("approve", "reject", "roll_back", "again"), 20):
        order(conn, card.id, None if kind == "again" else made, kind, at(hours))
    for hours, name in enumerate(("merging", "merged", "deployed", "healthy", "rolling_back", "rolled_back"), 10):
        step(conn, made, name, at(20 - hours))
    verdict(conn, card.id, at(3))
    conn.execute("UPDATE cards SET release_day = '2026-01-05' WHERE id = ?", (card.id,))
    panel = panel_of(screen)
    panel.projects.set_pause("my-app", True, now - timedelta(hours=2))
    panel.projects.set_pause("my-app", False, now - timedelta(hours=1))

    events = panel.projects.history(panel.zone, limit=100).events
    assert {event.kind for event in events} >= set(Kind) - {Kind.AUTOMATION}
    for entry in entries(panel, language):
        assert entry["text"] and "{" not in entry["text"]


@pytest.mark.parametrize("data", [{"on": True, "by": "owner"}, {"on": False, "by": "settings"},
                                  {"on": False, "by": "failure"}])
def test_the_automation_has_its_sentences(screen, data):
    event = SimpleNamespace(kind=Kind.AUTOMATION, data=data, card_id=None)
    said = story.sentence(panel_of(screen), "en", event)
    assert ("failed release" in said) == (data["by"] == "failure")
    assert said.endswith("switched on") == data["on"]


@pytest.mark.parametrize("failure, words", [("no_data", "no data to check yet"), ("model_unavailable", "did not finish"),
                                            (None, "Problems checked: 0")])
def test_a_new_application_is_not_a_diagnosis_that_failed(screen, failure, words):
    event = SimpleNamespace(kind=Kind.DIAGNOSIS, card_id=None,
                            data={"problems": 0, "cards": 0, "cost_usd": 0.0, "failure": failure})
    assert words in story.sentence(panel_of(screen), "en", event)


def test_an_entry_names_the_application_and_the_card_unless_the_page_does(screen):
    card = screen.card(cause="The search has no guard. It breaks.")
    panel = panel_of(screen)
    entry = entries(panel)[0]
    assert entry["text"] == f"New card {card.id}"
    assert entry["detail"] == "Demo shop: The search has no guard"
    assert entry["href"] == f"/cards/{card.id}"
    assert entries(panel, app_names=False)[0]["detail"] == "The search has no guard"
    assert entries(panel, app_names=False, card_names=False)[0]["detail"] == ""


def test_hours_and_days_follow_the_zone_of_the_settings(screen):
    late = (screen.clock() - timedelta(days=3)).replace(hour=23, minute=30, second=0)
    screen.failed("demo-shop", "timeout", late)
    panel = panel_of(screen, time_zone="Asia/Tokyo")
    page = panel.projects.history(panel.zone)
    [day] = story.days(panel, "en", page.events)
    assert day["label"] == late.astimezone(ZoneInfo("Asia/Tokyo")).date().isoformat()
    assert day["entries"][0]["time"] == "08:30"


def test_today_and_yesterday_have_names():
    today = date(2026, 3, 10)
    assert [story.day_name("pl", today - timedelta(days=n), today) for n in range(3)] == [
        "Dziś", "Wczoraj", "08.03.2026"]


def test_a_release_known_only_by_its_day_shows_no_hour(screen):
    card = screen.card()
    screen.conn.execute("UPDATE cards SET release_day = '2026-01-05' WHERE id = ?", (card.id,))
    [entry] = [found for found in entries(panel_of(screen)) if "released" in found["text"]]
    assert entry["time"] == ""


def test_the_charts_end_yesterday_and_say_what_they_show(screen):
    screen.fetched(days=20, errors=10)
    panel = panel_of(screen)
    yesterday = screen.clock().astimezone(UTC).date() - timedelta(days=1)
    chart = story.app_chart(panel, "en", "demo-shop")
    assert yesterday.isoformat() in chart and screen.clock().date().isoformat() not in chart
    assert "Errors per day: Demo shop" in chart and "Total " in chart
    assert "Total " in story.small_chart(panel, "en", "demo-shop")
    assert "There is no data yet" in story.small_chart(panel, "en", "new-app")


def test_the_chart_of_a_card_marks_the_card(screen):
    screen.fetched()
    card = screen.card()
    assert f"Card {card.id}" in story.card_chart(panel_of(screen), "en", card.id)
    with pytest.raises(LookupError):
        story.card_chart(panel_of(screen), "en", 999)
