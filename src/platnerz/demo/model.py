"""A model that says prepared answers, so that the demo and the tests need no key and no network."""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from platnerz.diagnosis.model import Reply, Request, ToolCall, Usage

_USAGE = Usage(input_tokens=1000, output_tokens=100)


@dataclass(frozen=True)
class Answer:
    tool: str  # propose_fix or ask_for_data
    given: Mapping[str, object]
    read: str | None = None  # a file to read before answering


class ScriptedModel:
    """Answers by the operation of the problem, or by its error type when it has no operation."""

    name = "claude-sonnet-5-6"  # only for the price table; nothing is sent anywhere

    def __init__(self, answers: Mapping[str, Answer]) -> None:
        self._answers = answers

    def turn(self, request: Request) -> Reply:
        data = json.loads(request.messages[0]["content"].split("\n", 1)[1])
        problem = data["problem"]
        answer = self._answers[problem["operation"] or problem["error_type"]]
        if answer.read is not None and len(request.messages) == 1:
            call = ToolCall("read", "read_file", {"path": answer.read, "first_line": 1, "last_line": 40})
        else:
            call = ToolCall("answer", answer.tool, dict(answer.given))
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
