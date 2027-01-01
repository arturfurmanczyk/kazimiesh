"""What an idea may not be built or released about without asking the owner.

Beside the rules of cards, whose lists stay as they are: an idea is the owner's free text and may touch
anything, while a card mends a known fault. Plain code, no model. In doubt the owner is asked.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterable

from kazimiesh.core.settings import AppSettings
from kazimiesh.diagnosis.risk import names_sensitive_words
from kazimiesh.growth.types import IdeaDraft
from kazimiesh.release.rules import asks_by_name

# Beside `names_sensitive_words`: signing in, roles, costs and offers, what binds the seller, consent and
# the shape of stored data. Compared in lower case without Polish letters; the Polish ones are stems.
_MORE = re.compile(
    r"(?<![a-z])(?:sign[ _-]?in|log[ _-]?in|logowa|zalogu|is[_ ](?:admin|staff|editor|member|owner)|roles?(?![a-z])|member"
    r"|koszt|cost|promoc|zniz|rabat|discount|subscri|abonament|charge|oplat|zaplac"
    r"|gwaranc|warrant|liabil|odstapi|reklamac|zwrot|refund|umow|zgod|consent|cookie|ciastecz"
    r"|cennik|taryf|tariff|price[ _-]?list|wylog|logged|zarejestr|moderator|warunki korzystania|field\()"
    r"|relationship\(|foreignkey"
    r"|mapped_column|add_column|(?<![a-z-])column\(")
# An amount of money, or a share.
_AMOUNT = re.compile(r"\d\s*(?:zl(?![a-z])|pln|eur(?![a-z])|usd|€|\$|%)|(?:€|\$|(?<![a-z])(?:usd|eur|pln|zl))\s*\d")
_NO_POLISH = str.maketrans("ąćęłńóśźż", "acelnoszz")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")
_INDEX = re.compile(r"^index [0-9a-f]+\.\..*$", re.MULTILINE)  # its numbers may spell a word


def touches(texts: Iterable[str], *, amounts: bool = True) -> bool:
    """Whether a text, also a patch, speaks of one of these things, however its letters are written."""
    for text in texts:
        plain = unicodedata.normalize("NFKC", html.unescape(_INDEX.sub("", text)))
        plain = "".join(c for c in plain if c.isprintable() or c.isspace())
        for read in (plain, _CAMEL.sub(" ", plain)):
            low = read.lower().translate(_NO_POLISH)
            if names_sensitive_words([read]) or _MORE.search(low) or amounts and _AMOUNT.search(low):
                return True
    return False


def card_touches(words: str, draft: IdeaDraft, more: Iterable[str] = ()) -> bool:
    """`touches` for a card, its idea and what else is given, such as paths and changed lines."""
    written = (words, draft.proposal, draft.serves, draft.alternative, draft.why_unsure)
    # `seen` starts with the measured share, which code writes, so a percentage there says nothing.
    return touches((*written, *more)) or touches((draft.seen,), amounts=False)


def plain_idea(app: AppSettings, words: str, draft: IdeaDraft) -> bool:
    """Whether neither the words nor the named files of a card call for the owner."""
    return not card_touches(words, draft, draft.files) and not any(
        asks_by_name(app, path) for path in draft.files)
