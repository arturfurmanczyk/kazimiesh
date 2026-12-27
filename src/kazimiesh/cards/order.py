"""The work order: the Markdown file that the coding tool gets after a yes.

Card text and problem names come from a model and from exports, so they are only ever
placed inside fenced blocks. Everything outside the blocks is written here.
"""

import re

from kazimiesh.core.types import Card, CardKind, Problem, ProblemKind
from kazimiesh.core.words import number, say
from kazimiesh.source import mark

PROHIBITIONS = ("tests", "silence", "scope", "owner")


def render(card: Card, problem: Problem) -> str:
    """Write the order in the language of the card."""
    draft = card.draft
    key = problem.key

    def words(name: str, **values: object) -> str:
        return say(draft.language, name, **values)

    names = [
        f"{words(f'order.{label}')}: {value}"
        for label, value in (
            ("application", card.app_id),
            ("operation", key.operation),
            ("error_type", key.error_type),
            ("module", key.module),
            ("code_location", key.code_location),
            ("level", key.level),
        )
        if value is not None
    ]
    parts = [
        f"# {words('order.title', card=card.id)}",
        words("order.data_notice"),
        f"## {words('order.problem')}",
        _quote("\n".join(names)),
        f"## {words('order.evidence')}",
        _quote(draft.evidence),
    ]
    if draft.kind == CardKind.NEEDS_DATA:
        parts += [
            f"## {words('order.record')}",
            words("order.record_intro"),
            _quote(draft.fix),
            words("order.record_privacy"),
            f"## {words('order.how')}",
            words("order.not_measured"),
        ]
    else:
        place = draft.cause_location or words("order.no_place")
        parts += [
            f"## {words('order.cause')}",
            _quote(
                f"{draft.cause}\n"
                f"{words('order.place', place=place)}\n"
                f"{words('order.confidence', level=words(f'confidence.{draft.confidence}'))}"
            ),
            f"## {words('order.scope')}",
            words("order.scope_intro"),
            _quote(draft.fix),
            f"## {words('order.promise')}",
            words("order.promise_line", target=_target(draft.language, key.kind, draft.promise.target),
                  days=draft.promise.days),
            f"## {words('order.how')}",
            f"{words(f'how.{key.kind}')} {words('how.rest')}",
        ]
    parts += [
        f"## {words('order.mark')}",
        words("order.mark_intro"),
        _quote(mark(card.app_id, card.id)),
        f"## {words('order.prohibitions')}",
        "\n".join(f"- {words(f'prohibition.{name}')}" for name in PROHIBITIONS),
    ]
    return "\n\n".join(parts) + "\n"


def _target(language: str, kind: ProblemKind, target: float) -> str:
    value = target * 100 if kind == ProblemKind.ERROR_RATE else target
    return say(language, f"target.{kind}", value=number(language, f"{value:.10g}"))


def _quote(text: str) -> str:
    """Put text in a fenced block that nothing inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"
