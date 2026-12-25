from datetime import date, timedelta

import pytest

from kazimiesh.core.contracts import CardRecord


@pytest.mark.parametrize(("language", "asked", "measuring"), [
    ("en", "You approved 62 days ago. Give the release version or date so that the result can be measured.",
     "You approved 62 days ago and no release has been measured yet."),
    ("pl", "Zatwierdzono 62 dni temu. Podaj wersję albo datę wdrożenia, żeby zmierzyć skutek.",
     "Zatwierdzono 62 dni temu, a wdrożenie nie zostało jeszcze zmierzone."),
])
def test_the_reminder_says_what_to_do(panel, language, asked, measuring):
    panel.client.headers["accept-language"] = language
    panel.cards.records[3] = CardRecord(None, None, panel.clock().date() - timedelta(days=62), None)
    for path in ("/", "/cards/3"):
        page = panel.client.get(path).text
        assert asked in page and measuring not in page
    panel.cards.set_release(3, version="1.5.0")
    for path in ("/", "/cards/3"):
        page = panel.client.get(path).text
        assert measuring in page and asked not in page


def test_the_card_itself_is_not_among_the_earlier_fixes(panel):
    asked = []
    original = panel.cards.history

    def history(problem_id, *, before_card=None):
        asked.append((problem_id, before_card))
        return original(problem_id)

    panel.cards.history = history
    panel.client.get("/cards/1")
    assert asked == [(1, 1)]


def test_dates_in_polish(panel):
    panel.client.headers["accept-language"] = "pl"
    panel.cards.set_release(3, day=date(2026, 3, 5))
    assert "05.03.2026" in panel.client.get("/cards/3").text
    panel.post("/cards/1/decision", decision="later")
    page = panel.client.get("/cards/1").text
    assert "09.04.2026" in page and "2026-04-09" not in page
