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


# --- The conclusion and the answers come first ----------------------------------------------------------

def content(page):
    return page[page.index("<main"):page.index("</main>")]


def heading(page):
    return re.search(r"<h1>(.*?)</h1>", page).group(1)


def answer(page, name):
    """One answer as plain words."""
    found = re.search(rf'<li id="answer-{name}">(.*?)</li>', page, re.S).group(1)
    return " ".join(re.sub(r"<[^>]+>", " ", found).split())


def decide(screen, card, decision, reason=None):
    screen.conn.execute("INSERT INTO decisions (card_id, decision, reason, decided_at) VALUES (?, ?, ?, ?)",
                        (card, decision, reason, NOW))


def last_card(screen):
    return screen.conn.execute("SELECT max(id) FROM cards").fetchone()[0]


@pytest.mark.parametrize("language, conclusion", [
    ("en", "Too few rated cards to say how well it works."),
    ("pl", "Na razie za mało ocenionych kart, żeby ocenić skuteczność."),
])
def test_without_enough_cards_the_page_says_so_first(screen, language, conclusion):
    page = content(screen.client.get("/analytics", headers={"accept-language": language}).text)
    assert heading(page) == conclusion
    assert page.index("<h1>") < page.index('id="progress"') < page.index('id="answer-cause"') < page.index("<form")


@pytest.mark.parametrize("right, wrong, conclusion", [
    (6, 0, "Among the first 10 cards enough causes were right."),
    (0, 5, "Among the first 10 cards too few causes were right."),
    (5, 4, "Too few rated cards to say how well it works."),
])
def test_the_conclusion_follows_the_threshold(screen, right, wrong, conclusion):
    for number in range(right + wrong):
        screen.card(rating="yes" if number < right else "no", problem=number + 1)
    assert heading(screen.client.get("/analytics").text) == conclusion


def test_the_first_ten_cards_are_drawn_and_told(screen):
    for number, rating in enumerate(("yes", "yes", "no", None, "unknown"), 1):
        screen.card(rating=rating, problem=number)
    page = content(screen.client.get("/analytics").text)
    drawn = page[page.index('class="slots"'):]
    drawn = drawn[:drawn.index("</div>")]
    assert re.findall(r'<i class="(\w+)">', drawn) == ["right"] * 2 + ["wrong"] + ["unrated"] * 2 + ["free"] * 5
    for words in ("Right: 2", "Wrong: 1", "Not judged: 2", "Free places: 5"):
        assert words in page


def test_an_empty_database_is_told_in_words_and_not_in_zeros(screen):
    page = content(screen.client.get("/analytics").text)
    assert answer(page, "cause").endswith("No cause has been rated as right or wrong.")
    assert answer(page, "worth").endswith("There are no cards.")
    assert answer(page, "help").endswith("No fix has been measured.")
    assert answer(page, "cost").endswith("Nothing has been spent on the model.")
    assert answer(page, "stops").endswith("There has been no diagnosis.")
    assert answer(page, "workshop").endswith("The workshop has done nothing.")
    assert "<td>0</td>" not in page


def test_the_answers_are_sentences_with_the_numbers_of_the_report(screen):
    decisions = [("yes", None), ("yes", None), ("no", "not_worth_it"), ("later", None), None]
    for number, given in enumerate(decisions, 1):
        screen.card(rating="yes" if number < 3 else None, problem=number)
        if given:
            decide(screen, last_card(screen), *given)
    screen.conn.execute("INSERT INTO model_calls (app_id, problem_id, model, input_tokens, output_tokens,"
                        " cost_microusd, called_at, diagnosis_id) VALUES ('shop', 1, 'm', 1, 1, 1234000, ?, 1)", (NOW,))
    screen.conn.execute("INSERT INTO diagnoses (app_id, problem_id, slot, started_at, ended_at, reason, calls)"
                        " VALUES ('shop', 99, ?, ?, ?, 'too_small', 1)", (NOW, NOW, NOW))
    page = content(screen.client.get("/analytics").text)
    assert "2 of 2 rated causes were right. That is too few for a conclusion." in answer(page, "cause")
    assert "You approved 2 of 5 cards. Rejected: 1. Postponed: 1. No decision: 1." in answer(page, "worth")
    assert "Spent on the model: 1.23 USD. A card costs 1.23 USD on average." in answer(page, "cost")
    assert "Diagnoses without a card: 1. Too small to halve: 1." in answer(page, "stops")
    page = content(screen.client.get("/analytics", headers={"accept-language": "pl"}).text)
    assert "Zatwierdzone przez Ciebie: 2 z 5 kart." in answer(page, "worth") and "1,23 USD" in answer(page, "cost")


def test_a_choice_is_named_above_the_answers_and_can_be_taken_back(screen):
    screen.card()
    page = content(screen.client.get("/analytics").text)
    assert 'id="chosen"' not in page and '<details id="numbers">' in page
    page = content(screen.client.get("/analytics?days=30&app=shop&version=v1").text)
    chosen = page[page.index('id="chosen"'):page.index('id="answer-cause"')]
    assert "Last 30 days" in chosen and "shop" in chosen and "v1" in chosen and 'href="/analytics"' in chosen
    assert '<details id="numbers" open>' in page  # what was asked for below is in sight


def test_an_answer_of_a_choice_is_only_about_what_is_missing(screen):
    screen.card()
    page = content(screen.client.get("/analytics?app=shop").text)
    assert "You approved 0 of 1 cards. No decision: 1." in answer(page, "worth")
    assert answer(page, "help").endswith("No fix has been measured.")


def test_i_do_not_know_is_a_rating_too(screen):
    screen.card(rating="unknown")
    said = answer(content(screen.client.get("/analytics").text), "cause")
    assert said.endswith("No cause has been rated as right or wrong. I do not know: 1.")


def test_the_answer_does_not_contradict_the_conclusion(screen):
    for number in range(1, 7):
        screen.card(rating="yes", problem=number)
    said = answer(content(screen.client.get("/analytics").text), "cause")
    assert "6 of 6" in said and "too few" not in said
    assert "too few" in answer(content(screen.client.get("/analytics?days=30").text), "cause")


def test_failed_runs_are_told_even_without_a_diagnosis(screen):
    for _ in range(2):
        screen.conn.execute("INSERT INTO runs (job, started_at, finished_at, failure) VALUES ('week', ?, ?, 'x')",
                            (NOW, NOW))
    said = answer(content(screen.client.get("/analytics").text), "stops")
    assert said.endswith("There has been no diagnosis. Scheduled runs that failed: 2.")


def test_the_table_of_reasons_needs_a_rejected_card(screen):
    screen.card()
    assert "Reasons for no" not in screen.client.get("/analytics").text
    decide(screen, last_card(screen), "no", "not_worth_it")
    assert "Reasons for no" in screen.client.get("/analytics").text


def test_a_strange_name_of_a_version_is_shown_as_text(screen):
    screen.card(version="<script>x</script>")
    page = screen.client.get("/analytics", params={"version": "<script>x</script>"}).text
    assert "<script" not in page and "&lt;script&gt;" in page


def test_the_page_has_no_scripts_or_styles_of_its_own(screen):
    screen.card(rating="yes")
    assert not re.search(r"<script|<style|\sstyle=|\son\w+=|javascript:", screen.client.get("/analytics").text)
