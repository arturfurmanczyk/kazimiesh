"""The words that code writes on cards, in the two languages."""

import json
import re
from datetime import date
from importlib import resources

from kazimiesh.core import words
from kazimiesh.core.settings import Settings


def lists():
    folder = resources.files("kazimiesh.core") / "wordlists"
    return {name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8")) for name in words.LANGUAGES}


def test_both_lists_have_the_same_keys_and_places_to_fill():
    en, pl = lists()["en"], lists()["pl"]
    assert en.keys() == pl.keys()
    for key in en:
        assert set(re.findall(r"{(\w+)}", en[key])) == set(re.findall(r"{(\w+)}", pl[key])), key
        assert pl[key].strip() and en[key].strip(), key


def test_days_and_numbers():
    assert words.day("pl", date(2026, 9, 5)) == "05.09.2026"
    assert words.day("en", date(2026, 9, 5)) == "2026-09-05"
    assert words.number("pl", "9.09%") == "9,09%"
    assert words.number("en", "9.09%") == "9.09%"


def test_english_is_the_default():
    assert Settings(apps=()).language == "en"
