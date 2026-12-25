import json
import re
import sqlite3

import pytest
from fastapi.testclient import TestClient
from web_helpers import BASE, HASH, PASSWORD, Clock

from kazimiesh.analytics.report import Filters, report
from kazimiesh.core.db import connect
from kazimiesh.web.app import WebConfig, create_app

NOW = "2026-03-09T08:00:00Z"


class Screen:
    """The panel over a real database, as the service gives it."""

    def __init__(self, tmp_path):
        connect(tmp_path / "p.db").close()  # makes the schema
        # The test client runs the panel in a thread of its own.
        self.conn = sqlite3.connect(tmp_path / "p.db", isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.clock = Clock()
        self.asked = []

        def numbers(filters):
            self.asked.append(filters)
            return report(self.conn, filters, self.clock())

        app = create_app(None, WebConfig(password_hash=HASH, public_url=BASE), self.clock, analytics=numbers)
        self.client = TestClient(app, base_url=BASE, follow_redirects=False)

    def sign_in(self):
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/login").text).group(1)
        self.client.post("/login", data={"csrf": csrf, "password": PASSWORD})

    def card(self, app="shop", rating=None, version="v1", problem=1):
        self.conn.execute("INSERT INTO problems (app_id, fingerprint, kind, first_seen) VALUES (?, ?, 'error_volume',"
                          " '2026-03-01')", (app, str(problem)))
        card = self.conn.execute(
            "INSERT INTO cards (app_id, problem_id, kind, evidence, cause, confidence, fix, risk, created_at)"
            " VALUES (?, ?, 'fix', 'SECRET-CARD', 'c', 'high', 'SECRET-CARD', 'low', ?)",
            (app, problem, NOW)).lastrowid
        self.conn.execute("INSERT INTO diagnoses (app_id, problem_id, slot, started_at, ended_at, engine_version,"
                          " card_id, calls) VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                          (app, problem, NOW, NOW, NOW, version, card))
        if rating:
            self.conn.execute("INSERT INTO cause_ratings (card_id, rating, rated_at, note) VALUES (?, ?, ?,"
                              " 'SECRET-NOTE')", (card, rating, NOW))


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path)
    screen.sign_in()
    yield screen
    screen.conn.close()


@pytest.mark.parametrize("path", ["/analytics", "/analytics/export.json"])
def test_only_the_signed_in_owner_sees_the_numbers(tmp_path, path):
    answer = Screen(tmp_path).client.get(path)
    assert answer.status_code == 303 and answer.headers["location"].startswith("/login")


@pytest.mark.parametrize("language,title,missing", [
    ("en", "How Kazimiesh works", "no data"), ("pl", "Jak działa Kazimiesh", "brak danych"),
])
def test_an_empty_screen_in_both_languages(screen, language, title, missing):
    page = screen.client.get("/analytics", headers={"accept-language": language}).text
    assert title in page and missing in page


def test_under_ten_ratings_only_counts(screen):
    for number in range(1, 5):
        screen.card(rating="yes" if number < 4 else "no", problem=number)
    page = screen.client.get("/analytics").text
    assert "3 of 4" in page and "75%" not in page


def test_from_ten_ratings_a_percentage(screen):
    for number in range(1, 11):
        screen.card(rating="yes" if number < 9 else "no", problem=number)
    assert "80%" in screen.client.get("/analytics").text


def test_the_filters_are_read_and_strange_ones_ignored(screen):
    screen.card()
    screen.client.get("/analytics?days=30&app=shop&version=v1")
    assert screen.asked[-1] == Filters(30, "shop", "v1")
    screen.client.get("/analytics?days=7&app=%3Cx%3E&version=nope")
    assert screen.asked[-1] == Filters()


def test_two_versions_side_by_side(screen):
    screen.card(problem=1, version="v1", rating="yes")
    screen.card(problem=2, version="v2", rating="no")
    page = screen.client.get("/analytics?a=v1&b=v2").text
    table = page[page.index('id="compare"'):]
    assert "1 of 1" in table and "0 of 1" in table


def test_the_export_is_a_file_of_numbers_only(screen):
    screen.card(rating="yes")
    answer = screen.client.get("/analytics/export.json?app=shop")
    assert answer.headers["content-disposition"].startswith('attachment; filename="kazimiesh-numbers-')
    assert answer.headers["cache-control"] == "no-store"
    assert "SECRET" not in answer.text
    assert json.loads(answer.text)["filters"]["app"] == "shop"


def test_the_list_links_to_the_screen(tmp_path):
    screen = Screen(tmp_path)
    screen.sign_in()
    assert 'href="/analytics"' in screen.client.get("/analytics").text


def test_a_panel_without_numbers_has_no_screen(panel):
    assert panel.client.get("/analytics").status_code == 404
    assert 'href="/analytics"' not in panel.client.get("/").text
