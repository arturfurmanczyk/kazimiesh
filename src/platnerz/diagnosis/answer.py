"""Checks the final answer of the model and turns it into a card."""

from typing import Any

from platnerz.core.settings import AppSettings
from platnerz.core.types import CardDraft, CardKind, Confidence, Problem, ProblemKind, Promise, Risk
from platnerz.diagnosis.code import CodeError, CodeReader, canonical, visible, without_line
from platnerz.diagnosis.measure import highest_promise, least_possible
from platnerz.diagnosis.risk import decide_risk
from platnerz.diagnosis.tools import ReadingTools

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

_RECORD = {
    ProblemKind.ERROR_RATE: "Record, for every such error, the file and line where it starts and the version"
    " of the application.",
    ProblemKind.ERROR_VOLUME: "Record, for every such error, its type, the file and line where it starts and"
    " the version of the application.",
    ProblemKind.REPEATED_WORK: "Record, for every call of this operation, what started it and whether the same"
    " item was already done, as a count without the item's name.",
}


_WRONG_FILE = (
    "Each entry of files must be the exact path of one existing file, or a plain path of a new file in an"
    " existing folder. No folders and no patterns."
)


class WrongAnswer(ValueError):
    """The answer is refused; str() tells the model what to correct."""


def card_from_answer(
    name: str, given: Any, *, problem: Problem, app: AppSettings, value: float, facts: str,
    reader: CodeReader, tools: ReadingTools,
) -> CardDraft:
    """Return the card, or raise WrongAnswer. `value` and `facts` are measured by code."""
    fields = _checked(given, _FIELDS[name])
    evidence = f"{facts}\n\n{_text(fields, 'evidence')}"
    places = _files(fields["files"], reader)
    files = list(places)
    opinion = _choice(fields, "risk", Risk)
    if name == "ask_for_data":
        record = _text(fields, "record")
        risk = _risk(problem, app, reader, files, [record], fields["changes_existing_test"], opinion)
        return CardDraft(
            problem.id, CardKind.NEEDS_DATA, evidence, None, None, None, _with_files(record, places), risk, None
        )

    cause, fix = _text(fields, "cause"), _text(fields, "fix")
    path, line = _cause(fields["cause_path"], fields["cause_line"], reader, tools)
    promise = _promise(fields["promise"], value, problem.key.kind)
    risk = _risk(
        problem, app, reader, [path, *files], [cause, fix], fields["changes_existing_test"], opinion
    )
    return CardDraft(
        problem.id, CardKind.FIX, evidence, cause, f"{path}:{line}",
        _choice(fields, "confidence", Confidence), _with_files(fix, places), risk, promise,
    )


def card_without_cause(problem: Problem, app: AppSettings, facts: str, reader: CodeReader) -> CardDraft:
    """The card for a diagnosis that ended without a confirmed cause. Written by code, not by the model."""
    return CardDraft(
        problem_id=problem.id,
        kind=CardKind.NEEDS_DATA,
        evidence=f"{facts}\n\nThe diagnosis ended without a cause that could be confirmed in the code.",
        cause=None,
        cause_location=None,
        confidence=None,
        fix=f"{_RECORD[problem.key.kind]} Do not record personal data.",
        risk=_risk(problem, app, reader, [], [], False, Risk.LOW),
        promise=None,
    )


def _risk(problem, app, reader, files, texts, changes_test, opinion) -> Risk:
    if problem.key.code_location:
        # Written by the application, so it may lie outside the code: read it as a text.
        texts = [*texts, problem.key.code_location]
    return decide_risk(app, reader, files, texts, changes_existing_test=changes_test, opinion=opinion)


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


def _with_files(text: str, places: dict[str, str]) -> str:
    """Add the list of files, so that the person who decides sees it."""
    notes = {"file": "", "new": " (new)", "hidden": " (not shown to the model)"}
    lines = [f"- {path}{notes[place]}" for path, place in places.items()]
    return "\n".join([f"{text}\n\nFiles named for this change:", *lines])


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
