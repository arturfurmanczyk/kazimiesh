"""The plain title of a card: the first sentence of its cause, else a description of its problem.

No model is asked and nothing is stored. The cause stays in the language of its card; only the
description of a problem follows the language of the reader.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass

from kazimiesh.core.types import ProblemKey, ProblemKind

LIMIT = 90  # characters, about two lines on a phone
_LEAST = 40  # a shorter title cut at a comma would say too little

_DESCRIPTIONS = {
    "en": {
        ProblemKind.ERROR_RATE: "{operation} fails with {error_type}",
        ProblemKind.ERROR_VOLUME: "Errors logged again and again: {what}",
        ProblemKind.REPEATED_WORK: "{operation} does the same work again and again",
    },
    "pl": {
        ProblemKind.ERROR_RATE: "{operation} kończy się błędem {error_type}",
        ProblemKind.ERROR_VOLUME: "Powtarzające się błędy: {what}",
        ProblemKind.REPEATED_WORK: "{operation} robi w kółko tę samą pracę",
    },
}

# A mark ends a sentence only before a capital letter, so "cart.py" and "0.75.0" stay whole.
_END = re.compile(r"[.!?](?=\s+[^\W\d_]|\s*$)")
# Only as a word of their own: "webhook." ends a sentence, "ok." does not.
_ABBREVIATION = re.compile(r"(?<!\w)(?:e\.g|i\.e|vs|cf|np|m\.in|tj|itp|itd|ok|ul)\.\Z", re.IGNORECASE)
_CLAUSE = re.compile(r"[,;:](?= )| [–—-](?= )")


@dataclass(frozen=True)
class Title:
    text: str
    technical: str  # the names from the code, to be shown small beside the title


def title(cause: str | None, key: ProblemKey, language: str) -> Title:
    sentence = _first_sentence(cause or "")
    if not sentence:
        what = key.error_type or key.module or key.code_location or key.level
        sentence = _DESCRIPTIONS[language][key.kind].format(
            operation=key.operation, error_type=key.error_type, what=what)
    parts = (key.operation, key.error_type, key.module, key.code_location)
    return Title(_shorten(sentence), " · ".join(part for part in parts if part))


def card_titles(conn: sqlite3.Connection, card_ids: Collection[int], language: str) -> dict[int, Title]:
    """The titles of the cards that exist, in one query, for a list or a history."""
    if not card_ids:
        return {}
    rows = conn.execute(
        "SELECT c.id, c.cause, p.kind, p.operation, p.error_type, p.module, p.code_location, p.level"
        f" FROM cards c JOIN problems p ON p.id = c.problem_id WHERE c.id IN ({', '.join('?' * len(card_ids))})",
        tuple(card_ids))
    return {
        row["id"]: title(row["cause"], ProblemKey(
            ProblemKind(row["kind"]), row["operation"], row["error_type"], row["module"], row["code_location"],
            row["level"]), language)
        for row in rows
    }


def _first_sentence(cause: str) -> str:
    lines = cause.replace("`", "").strip().splitlines()
    if not lines:
        return ""
    line = lines[0].strip()
    for found in _END.finditer(line):
        upto, following = line[:found.end()], line[found.end():].lstrip()
        if following and (not following[0].isupper() or _ABBREVIATION.search(upto)):
            continue
        # A title has no full stop; a question keeps its mark.
        return upto.rstrip(".!")
    return line


def _shorten(text: str) -> str:
    if len(text) <= LIMIT:
        return text
    cuts = [found.start() for found in _CLAUSE.finditer(text, _LEAST, LIMIT)]
    if cuts:
        end = cuts[-1]
    else:
        end = text.rfind(" ", _LEAST, LIMIT + 1)
        if end < 0:
            end = LIMIT
    return text[:end].rstrip() + "…"
