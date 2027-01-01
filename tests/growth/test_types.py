from dataclasses import replace

import pytest

from kazimiesh.core.types import Confidence, NotAllowed, Risk
from kazimiesh.growth.types import (
    ChangeKind, Expected, IdeaDraft, IdeaStatus, Measure, MeasureKind, Size, draft_from_json, draft_to_json,
    move_idea, size_of,
)

DRAFT = IdeaDraft(
    seen="Measured: 90 of 240.", proposal="Show examples.", serves="More orders.", alternative="Ask five people.",
    change=ChangeKind.LAYOUT, size=Size.MEDIUM, risk=Risk.LOW, confidence=Confidence.LOW, why_unsure="Unknown why.",
    expected=Expected(Measure(MeasureKind.STEP_SHARE, "buy", "product", "order"), 0.45, 28), language="en",
)


def test_the_kind_sets_the_size_and_the_model_can_only_raise_it():
    assert size_of(ChangeKind.LAYOUT, False) == Size.MEDIUM
    assert size_of(ChangeKind.LAYOUT, True) == Size.LARGE
    for kind in (ChangeKind.FUNCTION, ChangeKind.DATA, ChangeKind.SERVICE, ChangeKind.OTHER):
        assert size_of(kind, False) == Size.LARGE


ALLOWED = {
    "waiting": {"draft", "open", "rejected"},
    "draft": {"open", "rejected"},
    "open": {"building", "talking", "later", "rejected"},
    "later": {"open"},
    "talking": {"building", "later", "rejected"},
    "building": {"measuring", "rejected"},
    "measuring": {"closed"},
    "rejected": set(),
    "closed": set(),
}


@pytest.mark.parametrize("current", list(IdeaStatus))
def test_an_idea_moves_only_along_the_allowed_ways(current):
    for target in IdeaStatus:
        if target.value in ALLOWED[current.value]:
            assert move_idea(current, target) == target
        else:
            with pytest.raises(NotAllowed):
                move_idea(current, target)


def test_a_draft_survives_the_database():
    assert draft_from_json(draft_to_json(DRAFT)) == DRAFT
    back = draft_from_json(draft_to_json(DRAFT))
    assert isinstance(back.expected.measure.kind, MeasureKind) and isinstance(back.change, ChangeKind)


def test_other_days_and_no_measure_survive_the_database():
    draft = draft_from_json(draft_to_json(DRAFT).replace('"days": 28', '"days": 14'))
    assert draft.expected.days == 14
    assert draft_from_json(draft_to_json(replace(DRAFT, expected=None))).expected is None
