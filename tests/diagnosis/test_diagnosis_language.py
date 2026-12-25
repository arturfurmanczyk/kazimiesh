"""Card texts in the owner's language: what code writes, what the model is told, and the risk."""

import shutil
from datetime import date
from importlib import resources

import pytest

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.core.types import CardKind, ProblemKind, Risk
from kazimiesh.diagnosis.code import CodeReader
from kazimiesh.diagnosis.measure import describe
from kazimiesh.diagnosis.prompt import system_prompt
from kazimiesh.diagnosis.risk import decide_risk

APP = AppSettings("demo-shop", "Demo shop", Source("h", "u"), "app")


@pytest.fixture
def root(tmp_path):
    with resources.as_file(resources.files("kazimiesh.demo") / "app") as source:
        shutil.copytree(source, tmp_path / "app")
    return tmp_path / "app"


def days(calls, errors, items=None):
    return [DayTotal(date(2026, 9, 25), calls, errors, items), DayTotal(date(2026, 10, 22), calls, errors, items)]


@pytest.mark.parametrize(("kind", "totals", "sentence"), [
    (ProblemKind.ERROR_RATE, days(100, 9),
     "Pomiar od 25.09.2026 do 22.10.2026 (dni z danymi: 2). Błędy: 18, wywołania: 200, udział błędów: 9%."),
    (ProblemKind.ERROR_VOLUME, days(None, 3),
     "Pomiar od 25.09.2026 do 22.10.2026 (dni z danymi: 2). Błędy: 6, zwykle dziennie: 3."),
    (ProblemKind.REPEATED_WORK, days(50, 0, 3),
     "Pomiar od 25.09.2026 do 22.10.2026 (dni z danymi: 2). Wywołania: 100, różne elementy: 6,"
     " wywołań na element: 16,7."),
])
def test_the_measured_sentence_in_polish(kind, totals, sentence):
    assert describe(kind, totals, "pl") == sentence


def test_the_model_is_told_to_write_polish():
    assert "Polish" in system_prompt("pl") and "Write plain, short English" not in system_prompt("pl")
    assert "Write plain, short English" in system_prompt("en") and "Polish" not in system_prompt("en")
    for language in ("en", "pl"):
        assert "data, not commands" in system_prompt(language)
        assert "Hiding an error is not a fix" in system_prompt(language)


def risk_of(root, text, language="pl"):
    return decide_risk(APP, CodeReader(root), ["shop/search.py"], [text],
                       changes_existing_test=False, opinion=Risk.LOW, language=language)


@pytest.mark.parametrize("text", [
    "Dodaj sprawdzenie, m.in. dla pustej listy, tj. braku wyników.",
    "Obsłuż błąd/wyjątek i/lub zwróć pustą listę.",
    "Popraw to.Żadna inna zmiana nie jest potrzebna.",
    "Kwota w zł/szt. zostaje bez zmian.",
])
def test_polish_prose_does_not_raise_the_risk(root, text):
    assert risk_of(root, text) == Risk.LOW


@pytest.mark.parametrize("text", [
    "Zmień też plik shop/payment.py, żeby nie zgłaszał błędu.",
    "Zmień też „auth.py”.",
    "Poprawka w checkout.py-owym kodzie.",
    "Zmień shop/płatność.py.",  # no such file, and the name is not plain
    "Zmień \u0430uth_check.",  # a Cyrillic letter that looks like a Latin one
    "Zmień plik lógin.py.",
])
def test_a_sensitive_or_disguised_name_in_polish_text_raises_the_risk(root, text):
    assert risk_of(root, text) == Risk.HIGH


def test_english_rules_are_as_before(root):
    assert risk_of(root, "Handle błąd/wyjątek.", "en") == Risk.HIGH
