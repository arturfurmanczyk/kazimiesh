"""A model that says prepared answers, so that the demo and the tests need no key and no network."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from kazimiesh.diagnosis.model import Reply, Request, ToolCall, Usage

# Only for the price table; nothing is sent anywhere.
WRITER, REVIEWER = "claude-sonnet-5-6", "claude-opus-5-6"
_USAGE = Usage(input_tokens=1000, output_tokens=100)


@dataclass(frozen=True)
class Answer:
    tool: str  # propose_fix or ask_for_data
    given: Mapping[str, object]
    read: str | None = None  # a file to read before answering


class ScriptedModel:
    """Answers by the operation of the problem, or by its error type when it has no operation."""

    name = WRITER

    def __init__(self, answers: Mapping[str, Answer]) -> None:
        self._answers = answers

    def turn(self, request: Request) -> Reply:
        data = json.loads(request.messages[0]["content"].split("\n", 1)[1])
        problem = data["problem"]
        answer = self._answers[problem["operation"] or problem["error_type"]]
        if answer.read is not None and len(request.messages) == 1:
            return use("read_file", {"path": answer.read, "first_line": 1, "last_line": 40})
        return use(answer.tool, dict(answer.given))


class ScriptedWriter:
    """Writes the card of an idea. `said` gives, by the words of the owner, the texts and the measure of the
    ideas the demo plays through; every other idea gets the texts under the empty key."""

    name = WRITER

    def __init__(self, said: Mapping[str, Mapping[str, str]]) -> None:
        self._said = said

    def turn(self, request: Request) -> Reply:
        data = json.loads(request.messages[0]["content"].split("\n", 1)[1])
        said = dict(self._said.get(data["owner_idea"], self._said[""]))
        picked, target = self._pick(data["measures"], said.pop("measure"))
        files = ["shop/search.html"] if data["part"]["has_code"] else []
        return use("write_idea", {
            **said, "change": "layout", "larger": False, "files": files, "risk": "low", "confidence": "low",
            "measure": picked, "operation": "", "target": target,
        })

    def _pick(self, offered: list[dict], wanted: str) -> tuple[str, float]:
        """The measure with a target half as high again, or a fifth for the goal of the shop."""
        for choice in offered:
            if choice["id"] == wanted and choice["value_now"] is not None:
                better = 1.2 if wanted == "step_share:buy:product:order" else 1.5
                return wanted, min(1.0, round(choice["value_now"] * better, 3))
        return "none", 0


def use(tool: str, given: Mapping[str, object]) -> Reply:
    """The answer of a model that calls one tool."""
    call = ToolCall(f"call-{tool}", tool, given)
    content = [{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}]
    return Reply(content, (call,), "tool_use", _USAGE)


def fix(path: str, line: int, *, evidence: str, cause: str, change: str, promise: float,
        risk: str = "low", confidence: str = "high") -> Answer:
    return Answer(
        "propose_fix",
        {
            "evidence": evidence, "cause": cause, "cause_path": path, "cause_line": line,
            "confidence": confidence, "fix": change, "files": [path], "changes_existing_test": False,
            "risk": risk, "promise": promise,
        },
        read=path,
    )


def ask(*, evidence: str, record: str, files: tuple[str, ...], risk: str = "low") -> Answer:
    return Answer(
        "ask_for_data",
        {
            "evidence": evidence, "record": record, "files": list(files),
            "changes_existing_test": False, "risk": risk,
        },
    )
