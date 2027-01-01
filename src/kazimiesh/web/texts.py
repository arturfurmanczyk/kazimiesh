"""The texts of the panel in English and Polish."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from kazimiesh.core.words import LANGUAGES

# One file for what several areas say, and one for each area, in a folder of each language.
FILES = ("common", "today", "history", "card", "change", "project", "score", "idea")


def read_texts(folder: Path) -> dict[str, str]:
    """All texts of one language. A key stands in one file only, or one of its texts would be lost unseen."""
    texts: dict[str, str] = {}
    for name in FILES:
        # As pairs: a dict would already have dropped a key that repeats inside the file.
        for key, value in json.loads((folder / f"{name}.json").read_text(encoding="utf-8"), object_pairs_hook=list):
            if key in texts:
                raise ValueError(f"{name}.json: {key} is used twice")
            texts[key] = value
    return texts


_TEXTS = {language: read_texts(Path(__file__).parent / "locale" / language) for language in LANGUAGES}


def text(language: str, key: str, **values: object) -> str:
    return _TEXTS[language][key].format(**values)


def keys(language: str) -> set[str]:
    return set(_TEXTS[language])


def number(language: str, value: float) -> str:
    """Three significant digits, never in the 1e+02 form, with a comma in Polish."""
    written = format(Decimal(f"{value:.3g}"), "f")
    return written.replace(".", ",") if language == "pl" else written


def choose_language(cookie: str | None, accept: str) -> str:
    """The language the owner picked, else the first of ours the browser prefers."""
    if cookie in LANGUAGES:
        return cookie
    best, best_weight = "en", 0.0
    for item in accept.split(","):
        tag, _, parameter = item.partition(";")
        language = tag.strip().lower().split("-")[0]
        try:
            weight = float(parameter.strip().removeprefix("q=")) if parameter else 1.0
        except ValueError:
            continue
        if language in LANGUAGES and weight > best_weight:
            best, best_weight = language, weight
    return best
