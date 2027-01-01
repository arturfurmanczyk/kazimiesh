"""One conversation with a model about one problem or idea, paid for through the budget."""

import json
from collections.abc import Sequence
from datetime import datetime

from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.model import Model, Reply, Request

MAX_TOKENS = 8000
# Added to every estimate for the parts of a prompt that the service writes itself.
_EXTRA_TOKENS = 1000


class Talk:
    """The conversation with the model. It only grows, and knows an upper bound of its size in tokens."""

    def __init__(
        self, model: Model, budget: Budget, app_id: str, problem_id: int | None, now: datetime,
        system: str, message: str, tools: Sequence[dict],
    ):
        self._system = system
        self._tools = tools
        self._model = model
        self._budget = budget
        self._app_id = app_id
        self._problem_id = problem_id
        self._now = now
        self._messages: list[dict] = [{"role": "user", "content": message}]
        # A token is at least one byte of UTF-8, so the number of bytes is never too low.
        self._most_tokens = _size([system, tools, message]) + _EXTRA_TOKENS

    def ask(self) -> Reply:
        return self._budget.call(
            self._model,
            Request(self._system, self._tools, tuple(self._messages), MAX_TOKENS),
            prompt_tokens=self._most_tokens,
            app_id=self._app_id,
            problem_id=self._problem_id,
            now=self._now,
        )

    def add(self, reply: Reply, content: str | list[dict]) -> None:
        if reply.content:
            self._messages.append({"role": "assistant", "content": reply.content})
        self._messages.append({"role": "user", "content": content})
        # From here on the service has counted all but the newest message.
        usage = reply.usage
        self._most_tokens = usage.prompt_tokens + usage.output_tokens + _size(content) + _EXTRA_TOKENS


def _size(content: object) -> int:
    return len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
