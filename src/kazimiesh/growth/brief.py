"""The file of an idea for Claude Code: for a talk about it, or the order to build it.

The owner's words, the card and the profile are only ever placed inside fenced blocks. Everything
outside the blocks is written here."""

from __future__ import annotations

from kazimiesh.cards.order import PROHIBITIONS
from kazimiesh.core.profiles import Profile
from kazimiesh.core.settings import AppSettings
from kazimiesh.core.types import NotAllowed
from kazimiesh.core.words import number, quoted, say
from kazimiesh.growth.types import ChangeKind, Expected, Idea, IdeaStatus, MeasureKind, Size
from kazimiesh.source import idea_mark

# The tools of a large change, in the order they are used.
_PATH = ("herold", "zavisha", "orshak")
_QUESTIONS = ("why", "cheaper", "proof")


def render(idea: Idea, profile: Profile | None, language: str, *, app: AppSettings | None = None) -> str:
    """A talk while the idea is talked over, an order once it is built. No file before the owner's word."""
    draft = idea.draft
    if draft is None or idea.status not in (IdeaStatus.TALKING, IdeaStatus.BUILDING):
        raise NotAllowed("there is a file only for an idea that is talked over or built")
    talk = idea.status == IdeaStatus.TALKING

    def words(name: str, **values: object) -> str:
        return say(language, name, **values)

    def section(name: str, text: str) -> list[str]:
        return [f"## {words(f'idea.{name}')}", quoted(text)] if text else []

    parts = [
        f"# {words('idea.title.talk' if talk else 'idea.title.order', number=idea.id)}",
        words("idea.data_notice"),
        words("idea.talk" if talk else "idea.order"),
        *section("words", idea.words),
        f"## {words('idea.card')}",
        words("idea.facts", size=words(f"size.{draft.size}"), risk=words(f"risk.{draft.risk}"),
              level=words(f"confidence.{draft.confidence}")),
        *section("seen", draft.seen),
        *section("proposal", draft.proposal),
        *section("serves", draft.serves),
        *section("alternative", draft.alternative),
        *section("why_unsure", draft.why_unsure),
        *section("goal", profile.goal if profile else ""),
        f"## {words('idea.measure')}",
        *_measure(idea, profile, language),
    ]
    if draft.change == ChangeKind.FUNCTION or (
        draft.expected and draft.expected.measure.kind in (MeasureKind.ACTION_USE, MeasureKind.OPERATION_USE)
    ):
        parts.append(words("idea.counter"))
    # The settings of the part may hold more than the profile of the project, and the builder needs all.
    sensitive = (app.sensitive_paths if app else ()) + (profile.sensitive_paths.get(idea.app_id, ()) if profile else ())
    parts += section("sensitive", "\n".join(dict.fromkeys(sensitive)))
    parts += section("closed", "\n".join(app.closed_paths if app else ()))
    if talk:
        parts += [f"## {words('idea.questions')}", "\n".join(f"- {words(f'idea.question.{q}')}" for q in _QUESTIONS)]
        if draft.size == Size.LARGE:
            parts += [
                f"## {words('idea.path')}",
                words("idea.path_intro"),
                "\n".join(f"{step}. {words(f'idea.path.{tool}')}" for step, tool in enumerate(_PATH, 1)),
            ]
    parts += [
        f"## {words('order.mark')}",
        words("order.mark_intro"),
        quoted(idea_mark(idea.app_id, idea.id)),
        f"## {words('order.prohibitions')}",
        "\n".join(f"- {words(f'prohibition.{name}')}" for name in PROHIBITIONS),
    ]
    return "\n\n".join(parts) + "\n"


def _measure(idea: Idea, profile: Profile | None, language: str) -> list[str]:
    """The goal in a sentence of the service; the names, which a model may have written, in a block."""
    expected = idea.draft.expected
    if expected is None:
        return [say(language, "idea.no_measure")]
    measure = expected.measure
    names = [name for name in (measure.name, measure.first, measure.last) if name is not None]
    return [_target(expected, idea.app_id, profile, language), quoted("\n".join(names))]


def _target(expected: Expected, app_id: str, profile: Profile | None, language: str) -> str:
    kind = expected.measure.kind
    value = expected.target * 100 if kind == MeasureKind.STEP_SHARE else expected.target
    key = f"idea.target.{kind}"
    if kind == MeasureKind.METRIC:
        metric = next((m for m in (profile.metrics if profile else ())
                       if (m.id, m.app_id) == (expected.measure.name, app_id)), None)
        if metric is not None:
            key = f"{key}.{metric.better}"
    return say(language, key, value=number(language, f"{value:.10g}"), days=expected.days)
