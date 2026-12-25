from datetime import date

import pytest

from kazimiesh.core.types import CardStatus, NotAllowed


def test_yes(panel):
    answer = panel.post("/cards/1/decision", decision="yes")
    assert answer.status_code == 200 and str(answer.url).endswith("/cards/1")
    assert "Saved: yes" in answer.text and 'href="/cards/1/work-order"' in answer.text
    assert panel.cards.decisions[-1] == (1, "yes", None)
    assert "Saved: yes" not in panel.client.get("/cards/1").text  # said once


def test_no_needs_a_reason(panel):
    answer = panel.post("/cards/1/decision", decision="no")
    assert "Choose a reason" in answer.text
    assert panel.cards.get(1).status == CardStatus.OPEN
    answer = panel.post("/cards/1/decision", decision="no", reason="not_worth_it")
    assert "Saved: no" in answer.text
    assert panel.cards.decisions[-1] == (1, "no", "not_worth_it")


def test_later_hides_the_card(panel):
    answer = panel.post("/cards/1/decision", decision="later")
    assert "2026-04-09" in answer.text
    assert panel.cards.get(1).status == CardStatus.LATER


def test_a_reason_sent_with_yes_is_ignored(panel):
    panel.post("/cards/1/decision", decision="yes", reason="wrong_cause")
    assert panel.cards.decisions[-1] == (1, "yes", None)


@pytest.mark.parametrize("fields", [{}, {"decision": "maybe"}, {"decision": "no", "reason": "x"}])
def test_a_strange_decision_changes_nothing(panel, fields):
    assert panel.post("/cards/1/decision", **fields).status_code == 200
    assert panel.cards.get(1).status == CardStatus.OPEN


def test_a_double_click_on_yes(panel):
    data = {"csrf": panel.csrf(), "decision": "yes"}
    panel.client.post("/cards/1/decision", data=data)
    answer = panel.client.post("/cards/1/decision", data=data, follow_redirects=True)
    assert answer.status_code == 200
    assert "already decided" in answer.text and "Nothing was changed" in answer.text
    assert [d for d in panel.cards.decisions if d[0] == 1] == [(1, "yes", None)]


def test_a_card_decided_in_the_meantime_elsewhere(panel):
    def refuse(*args, **kwargs):
        raise NotAllowed("cannot move")
    panel.cards.decide = refuse
    answer = panel.post("/cards/1/decision", decision="later")
    assert "already decided" in answer.text


@pytest.mark.parametrize("status", [s for s in CardStatus if s != CardStatus.OPEN])
def test_only_an_open_card_has_buttons(panel, status):
    panel.cards.set_status(1, status)
    assert "/cards/1/decision" not in panel.client.get("/cards/1").text
    answer = panel.post("/cards/1/decision", decision="yes")
    assert "already decided" in answer.text
    assert panel.cards.get(1).status == status


def test_a_change_to_a_missing_card(panel):
    for path in ("/cards/999/decision", "/cards/999/cause", "/cards/999/release"):
        assert panel.post(path, decision="yes", rating="yes", version="1").status_code == 404


def test_was_the_cause_right(panel):
    for rating in ("yes", "no", "unknown"):
        assert "Your answer about the cause is saved" in panel.post("/cards/1/cause", rating=rating).text
    assert panel.cards.ratings == [(1, "yes"), (1, "no"), (1, "unknown")]
    assert panel.cards.get(1).status == CardStatus.OPEN


def test_a_strange_rating_or_a_card_without_cause(panel):
    panel.post("/cards/1/cause", rating="perhaps")
    panel.post("/cards/2/cause", rating="yes")
    assert panel.cards.ratings == []


def test_release_by_version(panel):
    answer = panel.post("/cards/3/release", version=" 2.4.1 ", day="")
    assert "Saved" in answer.text and "2.4.1" in answer.text
    assert panel.cards.releases == [(3, "2.4.1", None)]


def test_release_by_day(panel):
    panel.post("/cards/3/release", version="", day="2026-03-10")
    assert panel.cards.releases == [(3, None, date(2026, 3, 10))]


@pytest.mark.parametrize("version, day, message", [
    ("", "", "version or a date"),
    ("1.0", "2026-03-01", "version or a date"),
    ("", "2026-03-11", "cannot be in the future"),
    ("", "10.03.2026", "not a date"),
    ("", "2026-02-30", "not a date"),
    ("", "20260301", "not a date"),
    ("v" * 101, "", "too long"),
])
def test_a_release_that_is_refused(panel, version, day, message):
    answer = panel.post("/cards/3/release", version=version, day=day)
    assert message in answer.text
    assert panel.cards.releases == []


def test_release_only_for_a_card_in_repair(panel):
    assert "/cards/1/release" not in panel.client.get("/cards/1").text
    answer = panel.post("/cards/1/release", version="1.0")
    assert "not in repair" in answer.text
    assert panel.cards.releases == []


def test_a_release_the_store_refuses(panel):
    def refuse(*args, **kwargs):
        raise ValueError("internal words")
    panel.cards.set_release = refuse
    answer = panel.post("/cards/3/release", version="1.0")
    assert "could not be saved" in answer.text and "internal words" not in answer.text


def test_a_note_is_saved_with_a_no_and_with_a_rating_and_shown_on_the_card(panel):
    panel.post("/cards/1/cause", rating="no", note="Look at the cache <b>")
    page = panel.post("/cards/1/decision", decision="no", reason="wrong_cause", note="Not the search").text
    assert "Look at the cache &lt;b&gt;" in page and "Not the search" in page
    assert panel.cards.notes == ["Look at the cache <b>", "Not the search"]


def test_a_note_that_is_too_long_saves_nothing(panel):
    page = panel.post("/cards/1/cause", rating="no", note="x" * 501).text
    assert "too long" in page
    assert panel.cards.ratings == []


def test_the_note_does_not_reach_the_logs(panel, caplog):
    caplog.set_level("DEBUG")
    panel.post("/cards/1/cause", rating="no", note="SECRET-NOTE")
    panel.post("/cards/1/decision", decision="no", reason="wrong_cause", note="SECRET-NOTE")
    assert "SECRET-NOTE" not in caplog.text
