"""Checks the final answer of the model and turns it into a card."""

from typing import Any

from kazimiesh.core.settings import AppSettings, is_closed
from kazimiesh.core.types import CardDraft, CardKind, Confidence, Problem, ProblemKind, Promise, Risk
from kazimiesh.core.words import say
from kazimiesh.diagnosis.code import CodeError, CodeReader, canonical, visible, without_line
from kazimiesh.diagnosis.measure import highest_promise, least_possible
from kazimiesh.diagnosis.risk import decide_risk
from kazimiesh.diagnosis.tools import ReadingTools

ANSWER_TOOLS = frozenset({"propose_fix", "ask_for_data"})

MAX_TEXT = 4000
MAX_FILES = 30
MAX_PATH = 300

_COMMON = {"evidence": str, "files": list, "changes_existing_test": bool, "risk": str}
_FIELDS = {
    "propose_fix": _COMMON | {"cause": str, "cause_path": str, "cause_line": int, "confidence": str,
                              "fix": str, "promise": (int, float)},
    "ask_for_data": _COMMON | {"record": str},
}

_WRONG_FILE = (
    "Each entry of files must be the exact path of one existing file, or a plain path of a new file in an"
    " existing folder. No folders and no patterns."
)


class WrongAnswer(ValueError):
    """The answer is refused; str() tells the model what to correct."""


def card_from_answer(
    name: str, given: Any, *, problem: Problem, app: AppSettings, value: float, facts: str,
    reader: CodeReader, tools: ReadingTools, language: str = "en",
) -> CardDraft:
    """Return the card, or raise WrongAnswer. `value` and `facts` are measured by code."""
    fields = _checked(given, _FIELDS[name])
    evidence = f"{facts}\n\n{_text(fields, 'evidence')}"
    places = {path: "closed" if is_closed(path, app) else place
              for path, place in _files(fields["files"], reader).items()}
    files = list(places)
    opinion = _choice(fields, "risk", Risk)
    if name == "ask_for_data":
        record = _proposal(_text(fields, "record"), app, files, language)
        risk = _risk(problem, app, reader, files, [record], fields["changes_existing_test"], opinion, language)
        return CardDraft(
            problem.id, CardKind.NEEDS_DATA, evidence, None, None, None,
            _with_files(record, places, language), risk, None, language,
        )

    cause, fix = _text(fields, "cause"), _text(fields, "fix")
    path, line = _cause(fields["cause_path"], fields["cause_line"], reader, tools)
    fix = _proposal(fix, app, [path, *files], language)
    promise = _promise(fields["promise"], value, problem.key.kind)
    risk = _risk(
        problem, app, reader, [path, *files], [cause, fix], fields["changes_existing_test"], opinion, language
    )
    return CardDraft(
        problem.id, CardKind.FIX, evidence, cause, f"{path}:{line}",
        _choice(fields, "confidence", Confidence), _with_files(fix, places, language), risk, promise, language,
    )


def card_without_cause(
    problem: Problem, app: AppSettings, facts: str, reader: CodeReader, language: str = "en"
) -> CardDraft:
    """The card for a diagnosis that ended without a confirmed cause. Written by code, not by the model."""
    record = say(language, f"record.{problem.key.kind}")
    place = without_line(problem.key.code_location or "")
    if app.own and place and is_closed(place, app):
        record = say(language, "closed.own")
    return CardDraft(
        problem_id=problem.id,
        kind=CardKind.NEEDS_DATA,
        evidence=f"{facts}\n\n{say(language, 'nocause.evidence')}",
        cause=None,
        cause_location=None,
        confidence=None,
        fix=f"{record} {say(language, 'record.no_personal')}",
        risk=_risk(problem, app, reader, [], [], False, Risk.LOW, language),
        promise=None,
        language=language,
    )


def _proposal(text: str, app: AppSettings, files: list[str], language: str) -> str:
    """In a closed part of itself Kazimiesh only reports a failure and its place: what the model would
    change there does not reach the card."""
    return say(language, "closed.own") if app.own and any(is_closed(path, app) for path in files) else text


def _risk(problem, app, reader, files, texts, changes_test, opinion, language) -> Risk:
    if app.own and any(is_closed(path, app) for path in files):
        return Risk.HIGH
    if problem.key.code_location:
        # Written by the application, so it may lie outside the code: read it as a text.
        texts = [*texts, problem.key.code_location]
    return decide_risk(
        app, reader, files, texts, changes_existing_test=changes_test, opinion=opinion, language=language
    )


def _checked(given: Any, fields: dict) -> dict:
    # Checked again here: the promise of the service about types is not a check of our own.
    if not isinstance(given, dict) or given.keys() != fields.keys():
        raise WrongAnswer("The answer must have exactly the fields of the tool.")
    for name, expected in fields.items():
        value = given[name]
        if not isinstance(value, expected) or (isinstance(value, bool) and expected is not bool):
            raise WrongAnswer(f"{name} has the wrong type.")
    return given


def _text(fields: dict, name: str) -> str:
    text = "\n".join(visible(line) for line in fields[name].replace("\r\n", "\n").split("\n")).strip()
    if not text:
        raise WrongAnswer(f"{name} is empty.")
    if len(text) > MAX_TEXT:
        raise WrongAnswer(f"{name} is longer than {MAX_TEXT} characters.")
    return text


def _choice(fields: dict, name: str, kind):
    try:
        return kind(fields[name])
    except ValueError:
        raise WrongAnswer(f"{name} must be low, medium or high.") from None


def _files(files: list, reader: CodeReader) -> dict[str, str]:
    """Give the plain name of every file and what it is, as CodeReader.place says."""
    if not files or len(files) > MAX_FILES:
        raise WrongAnswer(f"files must name from 1 to {MAX_FILES} files.")
    places: dict[str, str] = {}
    for path in files:
        if not isinstance(path, str) or len(path) > MAX_PATH or not path.isprintable():
            raise WrongAnswer(_WRONG_FILE)
        path = without_line(path)
        try:
            places[canonical(path)] = reader.place(path)
        except CodeError:
            raise WrongAnswer(_WRONG_FILE) from None
    return places


def _with_files(text: str, places: dict[str, str], language: str) -> str:
    """Add the list of files, so that the person who decides sees it."""
    notes = {"file": "", "new": say(language, "files.new"), "hidden": say(language, "files.hidden"),
             "closed": say(language, "files.closed")}
    lines = [f"- {path}{notes[place]}" for path, place in places.items()]
    return "\n".join([f"{text}\n\n{say(language, 'files.title')}", *lines])


def _cause(path: str, line: int, reader: CodeReader, tools: ReadingTools) -> tuple[str, int]:
    name = canonical(path)
    if not tools.has_read(name, line):
        raise WrongAnswer(
            "cause_path and cause_line must be a line with code that you have read with read_file."
            " Read it first. If you do not know the place, use ask_for_data."
        )
    try:
        reader.read(name, line, line)
    except CodeError:
        raise WrongAnswer("cause_path and cause_line do not exist any more.") from None
    return name, line


def _promise(target: int | float, value: float, kind: ProblemKind) -> Promise:
    least = least_possible(kind)
    # Also false for NaN; a comparison takes numbers of any size.
    if not least <= target <= highest_promise(value):
        raise WrongAnswer(f"promise must be at least {least} and at most highest_promise.")
    return Promise(target=float(target))
