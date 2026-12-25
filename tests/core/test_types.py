"""Tests for the shared types."""

from dataclasses import replace
from itertools import product

import pytest

from kazimiesh.core.types import (
    CardDraft,
    CardKind,
    CardStatus,
    Confidence,
    NotAllowed,
    ProblemKey,
    ProblemKind,
    Promise,
    Risk,
    move,
)

ALLOWED = {
    ("open", "in_repair"),
    ("open", "rejected"),
    ("open", "later"),
    ("later", "open"),
    ("in_repair", "measuring"),
    ("in_repair", "closed"),
    ("measuring", "closed"),
}


@pytest.mark.parametrize("current,target", list(product(CardStatus, CardStatus)))
def test_ac5_every_pair_of_states(current, target):
    if (current.value, target.value) in ALLOWED:
        assert move(current, target) is target
    else:
        with pytest.raises(NotAllowed):
            move(current, target)


def test_fingerprint_is_stable():
    key = ProblemKey(ProblemKind.ERROR_RATE, operation="search.query", error_type="internal_error")
    same = ProblemKey(ProblemKind.ERROR_RATE, operation="search.query", error_type="internal_error")
    assert key.fingerprint() == same.fingerprint() == "fcbbfecb40065fe9"

    full = ProblemKey(
        ProblemKind.ERROR_RATE,
        operation="a",
        error_type="b",
        module="c",
        code_location="d",
        level="error",
    )
    changes = {
        "kind": ProblemKind.ERROR_VOLUME,
        "operation": "x",
        "error_type": "x",
        "module": "x",
        "code_location": "x",
        "level": "warning",
    }
    for name, value in changes.items():
        assert replace(full, **{name: value}).fingerprint() != full.fingerprint(), name


@pytest.mark.parametrize(
    "kind,fields",
    [
        (ProblemKind.ERROR_RATE, {}),
        (ProblemKind.ERROR_RATE, {"operation": "a"}),
        (ProblemKind.ERROR_RATE, {"error_type": "b"}),
        (ProblemKind.REPEATED_WORK, {}),
        (ProblemKind.REPEATED_WORK, {"error_type": "b"}),
        (ProblemKind.ERROR_VOLUME, {}),
        (ProblemKind.ERROR_VOLUME, {"operation": "a"}),
    ],
)
def test_problem_key_refuses_missing_fields(kind, fields):
    with pytest.raises(ValueError):
        ProblemKey(kind, **fields)


@pytest.mark.parametrize("name", ["error_type", "module", "code_location", "level"])
def test_error_volume_needs_only_one_field(name):
    assert ProblemKey(ProblemKind.ERROR_VOLUME, **{name: "x"}).fingerprint()


def draft(kind, **changes):
    fields = {
        "problem_id": 1,
        "kind": kind,
        "evidence": "evidence",
        "cause": None,
        "cause_location": None,
        "confidence": None,
        "fix": "fix",
        "risk": Risk.LOW,
        "promise": None,
    }
    fields.update(changes)
    return CardDraft(**fields)


COMPLETE_FIX = {"cause": "cause", "confidence": Confidence.HIGH, "promise": Promise(0.01)}


def test_complete_drafts_are_accepted():
    assert draft(CardKind.FIX, **COMPLETE_FIX).promise.days == 14
    assert draft(CardKind.NEEDS_DATA).cause is None


@pytest.mark.parametrize("missing", ["cause", "confidence", "promise"])
def test_fix_refuses_missing_field(missing):
    with pytest.raises(ValueError):
        draft(CardKind.FIX, **{**COMPLETE_FIX, missing: None})


@pytest.mark.parametrize("name", ["cause", "evidence", "fix"])
def test_fix_refuses_blank_text(name):
    with pytest.raises(ValueError):
        draft(CardKind.FIX, **{**COMPLETE_FIX, name: " "})


@pytest.mark.parametrize("changes", [{"cause": "cause"}, {"promise": Promise(0.01)}])
def test_needs_data_refuses_cause_and_promise(changes):
    with pytest.raises(ValueError):
        draft(CardKind.NEEDS_DATA, **changes)
