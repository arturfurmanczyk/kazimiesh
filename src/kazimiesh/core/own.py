"""What holds when Kazimiesh watches itself. Fixed in code and in no setting, so that no change of the
settings, and no model, makes it wider.

It counts its own failures, makes one card about itself at a time and writes no change to itself: the
workshop and the release part refuse its own code. Which parts a card may propose a fix for stands here.
What no list names is closed, also what is added later."""

import re
from decimal import Decimal
from enum import StrEnum
from pathlib import Path

APP_ID = "kazimiesh"  # fixed: the limits below are counted by it
LIMIT_USD = Decimal("2")  # of the monthly limit, for the diagnosis of Kazimiesh itself
MOST_CARDS = 1            # that are not over; the next comes after the verdict on the one before


class Part(StrEnum):
    CLOSED = "closed"      # a card only reports the failure and its place
    ORDINARY = "ordinary"  # a card may propose a fix, which always waits for the owner
    OPEN = "open"          # the texts of the panel


_OPEN = re.compile(r"web/locale/[a-z]{2}/[a-z]+\.json")
_ORDINARY = re.compile("|".join((
    r"signals/queue\.py",                         # the queue
    r"cards/(store|order|__init__)\.py",          # the cards
    r"web/templates/[a-z_]+\.html", r"web/static/[a-z_.-]+",  # the look of the panel
    r"notify/[a-z_]+\.py",                        # the notifications
    r"diagnosis/prompt\.py",                      # what the diagnosis is told
    r"core/schema\.sql", r"core/migrate_[0-9]+_[0-9]+\.sql",  # the layout of the database
)))
# Signing in, the yes to a change, and the numbers by which Kazimiesh is judged.
_CLOSED_PAGES = re.compile(r"web/templates/(login|change|analytics)\.html")
_PACKAGE = re.compile(r"(?:src/)?kazimiesh/(.+)")


def part_of(path: str) -> Part:
    """Judge a path from the root of the repository, or of the folder that holds the package."""
    found = _PACKAGE.fullmatch(path)
    if found is None or _CLOSED_PAGES.fullmatch(found[1]):
        return Part.CLOSED
    if _OPEN.fullmatch(found[1]):
        return Part.OPEN
    return Part.ORDINARY if _ORDINARY.fullmatch(found[1]) else Part.CLOSED


def is_own_code(folder: Path) -> bool:
    """Whether a copy of some code is that of Kazimiesh, whatever the settings call it."""
    return any((Path(folder) / root / "release" / "gate.py").is_file() for root in ("src/kazimiesh", "kazimiesh"))


def code_folder() -> Path:
    """The folder that holds the running package: always the very code that runs."""
    return Path(__file__).resolve().parents[2]
