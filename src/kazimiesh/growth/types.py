"""Ideas: what a card of one holds, its states and the allowed ways between them."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime
from enum import StrEnum
from pathlib import PurePosixPath

from kazimiesh.core.types import Confidence, NotAllowed, Risk, Verdict


class IdeaStatus(StrEnum):
    WAITING = "waiting"
    OPEN = "open"
    LATER = "later"
    TALKING = "talking"
    REJECTED = "rejected"
    BUILDING = "building"
    MEASURING = "measuring"
    CLOSED = "closed"


class Stage(StrEnum):
    """Where an idea stands while it is talked over or built."""

    TALK = "talk"
    WORTH = "worth"
    REQUIREMENTS = "requirements"
    BUILD = "build"


class Size(StrEnum):
    MEDIUM = "medium"
    LARGE = "large"


class ChangeKind(StrEnum):
    TEXT = "text"
    LINK = "link"
    MESSAGE = "message"
    LAYOUT = "layout"
    HELP = "help"
    SPEED = "speed"
    CONTENT = "content"
    FUNCTION = "function"
    DATA = "data"
    SERVICE = "service"
    OTHER = "other"


class IdeaReject(StrEnum):
    NOT_THE_GOAL = "not_the_goal"
    TOO_EXPENSIVE = "too_expensive"
    WEAK_EVIDENCE = "weak_evidence"
    ALREADY_THERE = "already_there"
    BAD_IDEA = "bad_idea"


class IdeaDecision(StrEnum):
    YES = "yes"
    TALK = "talk"
    LATER = "later"
    NO = "no"


class MeasureKind(StrEnum):
    STEP_SHARE = "step_share"
    ACTION_USE = "action_use"
    OPERATION_USE = "operation_use"
    METRIC = "metric"


@dataclass(frozen=True)
class Measure:
    kind: MeasureKind
    name: str  # a path, an action, an operation or a metric
    first: str | None = None  # the steps, only for a share of a path
    last: str | None = None


@dataclass(frozen=True)
class Expected:
    measure: Measure
    target: float
    days: int = 28


@dataclass(frozen=True)
class IdeaDraft:
    seen: str
    proposal: str
    serves: str
    alternative: str
    change: ChangeKind
    size: Size
    risk: Risk
    confidence: Confidence
    why_unsure: str
    expected: Expected | None
    language: str  # of its texts, fixed when the card is written
    # What code found of the files the model named. Kept apart from the texts, which a model can shape.
    # Empty on an older card: then no file is known, and the owner is asked.
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class Idea:
    id: int
    project: str
    app_id: str
    words: str
    status: IdeaStatus
    stage: Stage | None
    draft: IdeaDraft | None
    created_at: datetime
    hidden_until: date | None
    release_version: str | None
    release_day: date | None
    tries: int
    failure: str | None


@dataclass(frozen=True)
class Judged:
    verdict: Verdict
    before: float | None
    after: float | None


WORDS_LIMIT = 2000  # characters of the owner's idea

_ALWAYS_LARGE = frozenset({ChangeKind.FUNCTION, ChangeKind.DATA, ChangeKind.SERVICE, ChangeKind.OTHER})


def size_of(change: ChangeKind, larger: bool) -> Size:
    """The kind of change sets the size; `larger` can only raise it."""
    return Size.LARGE if larger or change in _ALWAYS_LARGE else Size.MEDIUM


_MOVES: dict[IdeaStatus, frozenset[IdeaStatus]] = {
    IdeaStatus.WAITING: frozenset({IdeaStatus.OPEN, IdeaStatus.REJECTED}),
    IdeaStatus.OPEN: frozenset({IdeaStatus.BUILDING, IdeaStatus.TALKING, IdeaStatus.LATER, IdeaStatus.REJECTED}),
    IdeaStatus.LATER: frozenset({IdeaStatus.OPEN}),
    IdeaStatus.TALKING: frozenset({IdeaStatus.BUILDING, IdeaStatus.LATER, IdeaStatus.REJECTED}),
    IdeaStatus.BUILDING: frozenset({IdeaStatus.TALKING, IdeaStatus.MEASURING, IdeaStatus.REJECTED}),
    IdeaStatus.MEASURING: frozenset({IdeaStatus.CLOSED}),
}


def move_idea(current: IdeaStatus, target: IdeaStatus) -> IdeaStatus:
    """Return `target`, or raise `NotAllowed`."""
    if target not in _MOVES.get(current, frozenset()):
        raise NotAllowed(f"cannot move an idea from {current} to {target}")
    return target


_SMALL_CHANGES = (ChangeKind.TEXT, ChangeKind.LINK, ChangeKind.LAYOUT)


# What a visitor sees and no program runs. Code in a template language counts: words and rules of the
# paths are checked beside this.
_SHOWN = (".html", ".htm", ".jinja", ".jinja2", ".j2", ".twig", ".mustache", ".hbs", ".css", ".scss", ".sass", ".less",
          ".po", ".pot", ".ftl", ".strings", ".md")
_TEMPLATES = (".jinja", ".jinja2", ".j2", ".twig", ".mustache", ".hbs")
_TEXT_FOLDERS = frozenset({"locale", "locales", "i18n", "lang", "translations"})


def shown_file(path: str) -> bool:
    """Whether a file is a template, a style sheet or a text."""
    *folders, name = path.replace("\\", "/").lower().split("/")
    for suffix in _TEMPLATES:  # a template may also make a configuration file or a script
        if name.endswith(suffix) and PurePosixPath(name.removesuffix(suffix)).suffix not in ("", ".html", ".htm", ".txt"):
            return False
    # Plain text files elsewhere list what is installed or built.
    return name.endswith(_SHOWN) or (name.endswith(".txt") and not _TEXT_FOLDERS.isdisjoint(folders))


def starts_alone(draft: IdeaDraft) -> bool:
    """Small enough to be built without a yes: the owner wrote the idea, and it can be taken back."""
    return (draft.change in _SMALL_CHANGES and draft.size == Size.MEDIUM and draft.risk == Risk.LOW
            and bool(draft.files) and all(map(shown_file, draft.files)))


def awaits_build(idea: Idea) -> bool:
    """Said yes to, or started on its own, and not released by anyone yet."""
    return idea.status == IdeaStatus.BUILDING and idea.release_version is None and idea.release_day is None


def named_files(draft: IdeaDraft) -> frozenset[str]:
    return frozenset(draft.files)


def draft_to_json(draft: IdeaDraft) -> str:
    return json.dumps(asdict(draft), ensure_ascii=False)


def draft_from_json(text: str) -> IdeaDraft:
    data = json.loads(text)
    if (expected := data["expected"]) is not None:
        measure = Measure(**{**expected["measure"], "kind": MeasureKind(expected["measure"]["kind"])})
        data["expected"] = Expected(measure, expected["target"], expected["days"])
    for name, kind in (("change", ChangeKind), ("size", Size), ("risk", Risk), ("confidence", Confidence)):
        data[name] = kind(data[name])
    data["files"] = tuple(data.get("files") or ())
    return IdeaDraft(**data)
