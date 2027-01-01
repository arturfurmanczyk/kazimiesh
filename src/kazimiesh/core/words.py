"""The sentences that code writes on cards and work orders, in the owner's language.

A card keeps the language it was written in. File paths, codes and names are never translated.
"""

import json
import re
from datetime import date
from importlib import resources

LANGUAGES = ("en", "pl")

_WORDS = {
    language: json.loads(
        resources.files(__package__).joinpath("wordlists", f"{language}.json").read_text(encoding="utf-8")
    )
    for language in LANGUAGES
}


def say(language: str, key: str, **values: object) -> str:
    return _WORDS[language][key].format(**values)


def quoted(text: str) -> str:
    """Put text in a fenced block that nothing inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def day(language: str, value: date) -> str:
    return value.strftime("%d.%m.%Y") if language == "pl" else value.isoformat()


def number(language: str, written: str) -> str:
    """Put a number that is already written in the form of the language."""
    return written.replace(".", ",") if language == "pl" else written
