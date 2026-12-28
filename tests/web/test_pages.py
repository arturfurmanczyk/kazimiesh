import json
import re
from datetime import date
from pathlib import Path

import pytest
from web_helpers import HASH
from fake_cards import START, fix_draft
from fastapi.testclient import TestClient

import kazimiesh.web.app as web_app
from kazimiesh.core.contracts import CardStore, PastFix
from kazimiesh.core.types import CardStatus, Decision, Promise, RejectReason, Verdict

LOCALE = Path(web_app.__file__).parent / "locale"


def texts(language):
    return json.loads((LOCALE / f"{language}.json").read_text(encoding="utf-8"))


def test_the_fake_is_a_card_store(panel):
    assert isinstance(panel.cards, CardStore)


def test_both_languages_have_the_same_keys_and_placeholders():
    english, polish = texts("en"), texts("pl")
    assert english.keys() == polish.keys()
    for key in english:
        assert english[key].strip() and polish[key].strip(), key
        assert re.findall(r"\{\w+\}", english[key]) == re.findall(r"\{\w+\}", polish[key]), key


def test_the_list_puts_waiting_cards_first(panel):
    page = panel.client.get("/").text
    assert page.index("Waiting for you") < page.index("In repair")
    assert page.index('href="/cards/1"') < page.index('href="/cards/2"') < page.index("In repair")
    assert page.index("In repair") < page.index('href="/cards/3"')
    assert "demo-shop · search.query · KeyError" in page


def test_the_list_without_waiting_cards(panel):
    for card_id in (1, 2):
        panel.cards.set_status(card_id, CardStatus.CLOSED)
    assert "Nothing waits for you" in panel.client.get("/").text


def test_a_card_shows_what_the_owner_needs(panel):
    page = panel.client.get("/cards/1").text
    for part in ("demo-shop · search.query · KeyError", "18 of 240 search calls",
                 "An empty query is not handled", "shop/search.py:12", "Confidence: medium",
                 "Answer an empty query", "Low", "at most 1%", "14 days",
                 "Retry the search once.", "Approved", "Yes", "Later", "Was the cause right?"):
        assert part in page, part
    for field in ('value="yes"', 'value="no"', 'value="later"', 'value="unknown"',
                  'value="wrong_cause"', 'value="not_a_problem"', 'value="not_worth_it"',
                  'value="already_fixed"'):
        assert field in page, field


def test_a_past_fix_shows_its_reason_and_verdict(panel):
    panel.cards.past[1] = [
        PastFix("Older.", None, Decision.NO, RejectReason.NOT_WORTH_IT, None),
        PastFix("Newer.", "c", Decision.YES, None, Verdict.WORSE),
    ]
    page = panel.client.get("/cards/1").text
    assert page.index("Newer.") < page.index("Older.")
    assert "Not worth it" in page and "Worse" in page


@pytest.mark.parametrize("problem_id, target, expected", [
    (1, 0.01, "Failed calls: at most 1%"),
    (1, 0.005, "Failed calls: at most 0.5%"),
    (2, 1.5, "Calls per item: at most 1.5"),
])
def test_the_promise_is_written_in_the_unit_of_the_problem(panel, problem_id, target, expected):
    card = panel.cards.create("demo-shop", fix_draft(problem_id, promise=Promise(target)), START)
    assert expected in panel.client.get(f"/cards/{card.id}").text


def test_without_the_problem_the_card_still_shows(make_panel):
    panel = make_panel()
    app = web_app.create_app(panel.cards, web_app.WebConfig(
        password_hash=HASH, public_url="https://panel.demo-shop.invalid"), panel.clock)
    panel.client = TestClient(app, base_url="https://panel.demo-shop.invalid", follow_redirects=False)
    panel.sign_in()
    page = panel.client.get("/cards/1").text
    assert "Target value: at most 0.01" in page
    assert "Card 1 · demo-shop" in page


def test_a_card_that_needs_data(panel):
    page = panel.client.get("/cards/2").text
    assert "Cause not known yet" in page and "What to record" in page
    assert "Was the cause right?" not in page
    assert "Target" not in page


def test_script_in_card_text_is_shown_as_text(panel):
    attack = '<script>alert("x")</script>'
    panel.cards.create("demo-shop", fix_draft(
        1, evidence=attack, cause=attack, cause_location=attack, fix=attack), START)
    panel.cards.past[1] = [PastFix(attack, attack, None, None, None)]
    for path in ("/", "/cards/4"):
        page = panel.client.get(path).text
        assert "<script" not in page
        assert "&lt;script&gt;" in page


def test_a_missing_card(panel):
    for path in ("/cards/999", "/cards/abc", "/cards/99999999999999999999",
                 "/cards/999/work-order"):
        answer = panel.client.get(path)
        assert answer.status_code == 404
        assert "There is no such card" in answer.text


def test_an_open_card_links_to_its_decision(panel):
    page = panel.client.get("/cards/1").text
    assert 'href="#decision"' in page and 'id="decision"' in page
    assert 'href="#decision"' not in panel.client.get("/cards/3").text


def test_the_work_order_is_a_markdown_download(panel):
    assert 'href="/cards/3/work-order"' in panel.client.get("/cards/3").text
    answer = panel.client.get("/cards/3/work-order")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "text/markdown; charset=utf-8"
    assert answer.headers["content-disposition"] == 'attachment; filename="work-order-3.md"'
    assert answer.text == panel.cards.work_order(3)


def test_there_is_no_work_order_before_yes(panel):
    assert "work-order" not in panel.client.get("/cards/1").text
    assert panel.client.get("/cards/1/work-order").status_code == 404


@pytest.mark.parametrize("header, language", [
    ("pl-PL,pl;q=0.9,en;q=0.8", "pl"), ("en-GB,en;q=0.9,pl;q=0.2", "en"),
    ("de-DE", "en"), ("de,pl;q=0.5", "pl"), ("pl;q=0,en", "en"), ("", "en"), ("pl;q=abc", "en"),
])
def test_the_browser_chooses_the_language(anonymous, header, language):
    page = anonymous.client.get("/login", headers={"accept-language": header}).text
    assert f'<html lang="{language}">' in page
    assert texts(language)["signin.title"] in page


def test_the_language_can_be_changed(panel):
    answer = panel.post("/language", lang="pl", next="/cards/1")
    assert str(answer.url).endswith("/cards/1")
    assert '<html lang="pl">' in answer.text and "Czy to naprawić?" in answer.text
    assert '<html lang="pl">' in panel.client.get("/", headers={"accept-language": "en"}).text
    assert '<html lang="en">' in panel.post("/language", lang="en").text


def test_an_unknown_language_is_ignored(panel):
    assert '<html lang="en">' in panel.post("/language", lang="xx").text


@pytest.mark.parametrize("language", ["en", "pl"])
def test_every_state_renders_in_both_languages(panel, language):
    panel.post("/language", lang=language)
    for status in CardStatus:
        panel.cards.set_status(1, status)
        for path in ("/", "/cards/1"):
            answer = panel.client.get(path)
            assert answer.status_code == 200
            assert texts(language)[f"status.{status}"] in answer.text


def test_a_recorded_release_is_shown(panel):
    panel.cards.set_release(3, day=date(2026, 3, 5))
    assert "2026-03-05" in panel.client.get("/cards/3").text


def test_the_number_of_a_card_stands_in_the_list_and_on_the_card(panel):
    listed = panel.client.get("/").text
    for card_id in (1, 2, 3):
        assert f"<strong>Card {card_id} · demo-shop" in listed
        assert f"<h1>Card {card_id} · demo-shop" in panel.client.get(f"/cards/{card_id}").text


@pytest.mark.parametrize("release, expected", [
    ({"version": "2.4.1"}, "Release saved: version 2.4.1. The card moves on at night"),
    ({"day": date(2026, 3, 5)}, "Release saved: 2026-03-05. The card moves on at night"),
])
def test_the_owner_sees_that_a_release_is_saved_though_the_card_is_still_in_repair(panel, release, expected):
    for path in ("/", "/cards/3"):
        assert "Release saved" not in panel.client.get(path).text
    panel.cards.set_release(3, **release)
    for path in ("/", "/cards/3"):
        assert expected in panel.client.get(path).text, path
    page = panel.client.get("/cards/3").text
    assert page.index("Change the saved release") < page.index('action="/cards/3/release"')
    panel.cards.set_status(3, CardStatus.CLOSED)
    assert "moves on at night" not in panel.client.get("/cards/3").text
