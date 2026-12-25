"""The sign-in limit by address, the demo mark and what a card remembers."""

import re
from dataclasses import replace
from datetime import date, timedelta

import pytest
from web_helpers import BASE, HASH, PASSWORD, Panel
from fastapi.testclient import TestClient

from kazimiesh.core.contracts import CardRecord, CardResult
from kazimiesh.core.types import CardStatus, CauseRating, Decision, RejectReason, Verdict
from kazimiesh.web.app import WebConfig
from kazimiesh.web.security import Attempts

PROXY = "172.20.0.1"


def browser(panel, address, forwarded=None):
    """Another visitor of the same panel, with its own cookies."""
    visitor = Panel.__new__(Panel)
    visitor.clock, visitor.cards, visitor.app = panel.clock, panel.cards, panel.app
    headers = {} if forwarded is None else {"x-forwarded-for": forwarded}
    visitor.client = TestClient(panel.app, base_url=BASE, follow_redirects=False,
                                client=(address, 50000), headers=headers)
    return visitor


def wrong(visitor, times):
    return [visitor.sign_in("no").status_code for _ in range(times)]


def test_a_stranger_does_not_lock_the_owner_out():
    panel = Panel()
    stranger = browser(panel, "203.0.113.5")
    assert wrong(stranger, 6) == [401] * 5 + [429]
    assert browser(panel, "198.51.100.7").sign_in().status_code == 303


def test_100_wrong_attempts_in_total_pause_everybody():
    panel = Panel()
    for number in range(20):
        assert wrong(browser(panel, f"203.0.113.{number}"), 5) == [401] * 5
    owner = browser(panel, "198.51.100.7")
    assert owner.sign_in().status_code == 429
    panel.clock.pass_time(minutes=15)
    assert owner.sign_in().status_code == 303


def test_the_proxy_header_is_ignored_without_a_trusted_proxy():
    panel = Panel()
    for number in range(5):
        assert wrong(browser(panel, PROXY, f"203.0.113.{number}"), 1) == [401]
    assert wrong(browser(panel, PROXY, "203.0.113.99"), 1) == [429]


@pytest.mark.parametrize("trusted", [PROXY, "172.16.0.0/12"])
def test_behind_a_trusted_proxy_the_last_address_counts(trusted):
    panel = Panel(trusted_proxy=trusted)
    # What the visitor wrote comes first; the proxy adds the true address at the end.
    for number in range(5):
        stranger = browser(panel, PROXY, f"10.0.0.{number}, 203.0.113.5")
        assert wrong(stranger, 1) == [401]
    assert wrong(browser(panel, PROXY, "203.0.113.5"), 1) == [429]
    assert browser(panel, PROXY, "198.51.100.7").sign_in().status_code == 303


def test_the_header_of_somebody_else_than_the_proxy_is_ignored():
    panel = Panel(trusted_proxy=PROXY)
    for number in range(5):
        assert wrong(browser(panel, "203.0.113.5", f"198.51.100.{number}"), 1) == [401]
    assert wrong(browser(panel, "203.0.113.5", "198.51.100.200"), 1) == [429]


def test_a_wrong_trusted_proxy_is_refused():
    with pytest.raises(ValueError, match="trusted_proxy"):
        WebConfig(HASH, BASE, trusted_proxy="yes")


def test_forgiving_takes_back_only_the_own_attempt():
    attempts = Attempts()
    now = Panel().clock.now
    attempts.reserve(now, "a")
    attempts.reserve(now, "b")
    attempts.forgive(now, "b")
    assert [attempts.reserve(now, "a") for _ in range(5)][-1] > 0


def every_page(panel):
    yield panel.client.get("/login")
    yield panel.client.get("/nothing")
    yield panel.client.post("/login", data={})
    assert panel.sign_in().status_code == 303
    for path in ("/", "/cards/1", "/cards/999", "/cards/3", "/cards/3/work-order"):
        yield panel.client.get(path)


@pytest.mark.parametrize(("language", "words"), [("en", "Demo: invented data"), ("pl", "Demo: zmyślone dane")])
def test_every_page_of_a_demo_says_that_it_is_one(language, words):
    panel = Panel(demo=True)
    panel.client.headers["accept-language"] = language
    for answer in every_page(panel):
        assert "demo" in answer.text.lower(), answer.url
        if answer.headers["content-type"].startswith("text/html"):
            assert words in answer.text, answer.url


def test_a_real_panel_has_no_demo_mark():
    for answer in every_page(Panel()):
        assert "Demo:" not in answer.text


def test_the_reason_and_the_rating_are_shown(panel):
    panel.cards.decide(1, Decision.NO, panel.clock(), RejectReason.NOT_WORTH_IT)
    panel.cards.rate_cause(1, CauseRating.NO, panel.clock())
    page = panel.client.get("/cards/1").text
    assert "Why it was rejected: Not worth it" in page
    assert "Your answer: No, it is wrong" in page


@pytest.mark.parametrize(("language", "words"), [
    ("en", ["Result", "Helped", "7.5%", "0.4%", "2026-02-02", "2026-02-20", "900"]),
    ("pl", ["Efekt", "Pomogło", "7,5%", "0,4%"]),
])
def test_the_verdict_and_its_numbers_are_shown(panel, language, words):
    panel.cards.set_status(1, CardStatus.CLOSED)
    panel.cards.records[1] = CardRecord(None, None, date(2026, 1, 20), CardResult(
        Verdict.HELPED, 0.075, 0.004, 1000, 900, date(2026, 2, 2), date(2026, 2, 20)))
    panel.client.headers["accept-language"] = language
    page = panel.client.get("/cards/1").text
    for word in words:
        assert word in page, word
    assert words[1] in panel.client.get("/").text


def test_a_verdict_without_numbers(panel):
    panel.cards.set_status(1, CardStatus.CLOSED)
    panel.cards.records[1] = CardRecord(None, None, None, CardResult(
        Verdict.NOT_ENOUGH_DATA, 0.075, None, 1000, 0, date(2026, 2, 2), date(2026, 2, 20)))
    page = panel.client.get("/cards/1").text
    assert "Not enough data" in page and "no data" in page


@pytest.mark.parametrize(("days", "shown"), [(59, False), (60, True), (400, True)])
def test_the_reminder_stays_as_long_as_the_card_waits(panel, days, shown):
    today = panel.clock().date()
    panel.cards.records[3] = CardRecord(None, None, today - timedelta(days=days), None)
    for path in ("/", "/cards/3"):
        assert (f"approved {days} days ago" in panel.client.get(path).text) is shown
    panel.cards.set_status(3, CardStatus.CLOSED)
    assert "days ago" not in panel.client.get("/cards/3").text


def test_a_release_92_days_back_is_accepted(panel):
    day = panel.clock().date() - timedelta(days=92)
    panel.post("/cards/3/release", day=day.isoformat())
    assert panel.cards.releases == [(3, None, day)]


def test_one_ipv6_network_is_one_visitor():
    panel = Panel()
    for number in range(5):
        assert wrong(browser(panel, f"2001:db8:1:2::{number + 1}"), 1) == [401]
    assert wrong(browser(panel, "2001:db8:1:2:ffff::9"), 1) == [429]
    assert wrong(browser(panel, "2001:db8:1:3::1"), 1) == [401]


def test_an_ipv4_address_in_ipv6_form_is_the_same_visitor():
    panel = Panel()
    assert wrong(browser(panel, "203.0.113.5"), 5) == [401] * 5
    assert wrong(browser(panel, "::ffff:203.0.113.5"), 1) == [429]
