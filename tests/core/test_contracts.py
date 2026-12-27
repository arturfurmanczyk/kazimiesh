"""Tests for the contracts between the parts of the engine."""

import inspect
from dataclasses import fields

import pytest

from kazimiesh.core.contracts import (
    CardStore,
    DayTotal,
    Notifier,
    PastFix,
    ProblemQueue,
    SignalStore,
)

SIGNATURES = {
    SignalStore: {
        "save": "(self, app_id: 'str', export: 'Export', fetched_at: 'datetime') -> 'None'",
        "totals": "(self, problem: 'Problem', first: 'date', last: 'date') -> 'list[DayTotal]'",
        "version_first_seen": "(self, app_id: 'str', version: 'str') -> 'date | None'",
    },
    ProblemQueue: {
        "refresh": "(self, app_id: 'str', today: 'date') -> 'None'",
        "top": "(self, app_id: 'str', limit: 'int') -> 'list[Problem]'",
        "prepare_rejection": "(self, problem_id: 'int') -> 'Callable[[], None]'",
        "set_state": (
            "(self, problem_id: 'int', state: 'ProblemState', *, "
            "failed_fix: 'bool' = False) -> 'None'"
        ),
    },
    CardStore: {
        "open_count": "(self) -> 'int'",
        "places_left": "(self, app_id: 'str') -> 'int'",
        "create": "(self, app_id: 'str', draft: 'CardDraft', now: 'datetime') -> 'Card'",
        "get": "(self, card_id: 'int') -> 'Card | None'",
        "list": "(self, status: 'CardStatus | None' = None) -> 'Sequence[Card]'",
        "decide": (
            "(self, card_id: 'int', decision: 'Decision', now: 'datetime', "
            "reason: 'RejectReason | None' = None, note: 'str | None' = None) -> 'Card'"
        ),
        "rate_cause": (
            "(self, card_id: 'int', rating: 'CauseRating', now: 'datetime', "
            "note: 'str | None' = None) -> 'None'"
        ),
        "set_release": (
            "(self, card_id: 'int', *, version: 'str | None' = None, "
            "day: 'date | None' = None) -> 'Card'"
        ),
        "work_order": "(self, card_id: 'int') -> 'str'",
        "history": (
            "(self, problem_id: 'int', *, before_card: 'int | None' = None) -> 'Sequence[PastFix]'"
        ),
        "record": "(self, card_id: 'int') -> 'CardRecord'",
    },
    Notifier: {
        "cards_waiting": "(self, count: 'int', panel_url: 'str') -> 'bool'",
        "releases_waiting": "(self, count: 'int', panel_url: 'str') -> 'bool'",
    },
}


def methods(cls):
    return {
        name: value
        for name, value in vars(cls).items()
        if not name.startswith("_") and inspect.isfunction(value)
    }


def test_ac8_signatures_are_fixed():
    for protocol, expected in SIGNATURES.items():
        actual = {name: str(inspect.signature(f)) for name, f in methods(protocol).items()}
        assert actual == expected, protocol.__name__


def test_every_method_has_a_one_line_docstring():
    for protocol in SIGNATURES:
        for name, function in methods(protocol).items():
            assert function.__doc__ and "\n" not in function.__doc__, name


def test_data_classes_have_the_agreed_fields():
    assert [f.name for f in fields(DayTotal)] == ["day", "calls", "errors", "distinct_items"]
    assert [f.name for f in fields(PastFix)] == [
        "fix",
        "cause",
        "decision",
        "reject_reason",
        "verdict",
    ]


def stub(names):
    return type("Stub", (), {name: lambda self, *a, **k: None for name in names})()


@pytest.mark.parametrize("protocol", list(SIGNATURES))
def test_complete_class_matches(protocol):
    assert isinstance(stub(SIGNATURES[protocol]), protocol)


@pytest.mark.parametrize("protocol", list(SIGNATURES))
def test_incomplete_class_does_not_match(protocol):
    assert not isinstance(stub(list(SIGNATURES[protocol])[:-1]), protocol)
