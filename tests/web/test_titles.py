"""Card titles in plain words, with the technical name beside them."""

import pytest
from panel_data_helpers import card, database, problem

from kazimiesh.core.types import ProblemKey, ProblemKind
from kazimiesh.web import titles

RATE = ProblemKey(ProblemKind.ERROR_RATE, operation="search.query", error_type="internal_error")
VOLUME = ProblemKey(ProblemKind.ERROR_VOLUME, error_type="KeyError", module="shop", code_location="shop/cart.py:3")
WORK = ProblemKey(ProblemKind.REPEATED_WORK, operation="thumbnail.make")


def text(cause, key=RATE, language="en"):
    return titles.title(cause, key, language).text


def test_the_first_sentence_of_the_cause_is_the_title():
    assert text("The search has no guard. It reads the first hit.") == "The search has no guard"
    assert text("Kod czyta rabat! Potem się myli.", language="pl") == "Kod czyta rabat"
    assert text("Why is it empty? Nobody asks.") == "Why is it empty?"


@pytest.mark.parametrize("cause", [
    "The file cart.py reads a discount",
    "Version 0.75.0 of the shop dropped the check",
    "The job asks e.g. Redis for a key",
    "Zadanie prosi np. Redis o klucz",
    "The path shop/cart.py:48 is wrong",
    "Kod m.in. Liczy to dwa razy",
])
def test_a_dot_inside_a_name_or_an_abbreviation_does_not_end_the_sentence(cause):
    assert text(cause + ". And more follows.") == cause


@pytest.mark.parametrize("word", ["webhook", "book", "rok", "Paul"])
def test_a_word_that_only_ends_like_an_abbreviation_ends_the_sentence(word):
    assert text(f"The order is lost in the {word}. The handler returns early.") == f"The order is lost in the {word}"


def test_a_new_line_ends_the_sentence_and_code_marks_are_dropped():
    assert text("The call `hits[0]` fails\nmore detail") == "The call hits[0] fails"


def test_a_long_cause_is_cut_at_a_clause():
    cause = ("The nightly job asks for a ready report for accounts that never had one built, "
             "and logs a warning every single time it does that, on every single run")
    assert text(cause) == "The nightly job asks for a ready report for accounts that never had one built…"


def test_a_long_cause_without_a_clause_is_cut_between_words():
    cause = "word " * 40
    found = text(cause)
    assert found.endswith("word…") and len(found) <= 91


def test_a_single_endless_word_is_still_shortened():
    assert len(text("x" * 300)) == 91


@pytest.mark.parametrize(("key", "english", "polish"), [
    (RATE, "search.query fails with internal_error", "search.query kończy się błędem internal_error"),
    (VOLUME, "Errors logged again and again: KeyError", "Powtarzające się błędy: KeyError"),
    (WORK, "thumbnail.make does the same work again and again", "thumbnail.make robi w kółko tę samą pracę"),
])
def test_without_a_cause_the_problem_is_described(key, english, polish):
    assert text(None, key) == english and text("  ", key, "pl") == polish


def test_a_volume_without_a_code_is_named_by_its_place():
    key = ProblemKey(ProblemKind.ERROR_VOLUME, module="shop", level="warning")
    assert text(None, key) == "Errors logged again and again: shop"


def test_the_technical_name_stands_apart():
    assert titles.title("Cause.", RATE, "en").technical == "search.query · internal_error"
    assert titles.title(None, VOLUME, "en").technical == "KeyError · shop · shop/cart.py:3"
    assert titles.title(None, WORK, "en").technical == "thumbnail.make"


def test_the_titles_of_many_cards_are_read_at_once(tmp_path):
    conn = database(tmp_path)
    first = card(conn, cause="The search has no guard.")
    second = card(conn, problem(conn, kind="repeated_work", operation="thumbnail.make", error_type=None),
                  cause=None)
    found = titles.card_titles(conn, [first, second, 999], "en")
    assert set(found) == {first, second}
    assert found[first].text == "The search has no guard"
    assert found[second].text == "thumbnail.make does the same work again and again"
    assert titles.card_titles(conn, [], "en") == {}
    conn.close()
