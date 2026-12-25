"""A database with problems, and a queue that stands in for the real one."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from kazimiesh.cards.store import SqliteCards
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.settings import AppSettings, Settings, Source
from kazimiesh.core.types import CardDraft, CardKind, Confidence, Promise, Risk, ProblemState

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


class FakeQueue:
    def __init__(self):
        self.calls = []

    def refresh(self, app_id, today):
        raise AssertionError("not used")

    def top(self, app_id, limit):
        raise AssertionError("not used")

    def set_state(self, problem_id, state, *, failed_fix=False):
        self.calls.append((problem_id, state, failed_fix))

    def prepare_rejection(self, problem_id):
        return lambda: self.set_state(problem_id, ProblemState.REJECTED)


def add_problem(conn, number, kind="error_rate", app_id="demo-shop"):
    with transaction(conn):
        conn.execute(
            "INSERT INTO problems (id, app_id, fingerprint, kind, operation, error_type, first_seen)"
            " VALUES (?, ?, ?, ?, 'search.query', 'internal_error', '2026-02-01')",
            (number, app_id, f"print{number}", kind),
        )


def draft(problem_id, **changes):
    values = dict(
        problem_id=problem_id,
        kind=CardKind.FIX,
        evidence="18 of 240 calls failed",
        cause="an empty answer is not handled",
        cause_location="shop/search.py:12",
        confidence=Confidence.MEDIUM,
        fix="return no results instead of failing",
        risk=Risk.LOW,
        promise=Promise(0.01),
    )
    values.update(changes)
    return CardDraft(**values)


def settings(max_open_cards=5):
    app = AppSettings("demo-shop", "Demo shop", Source("example.test", "export"), "code")
    return Settings(apps=(app,), max_open_cards=max_open_cards, monthly_limit_usd=Decimal("1"))


@pytest.fixture
def database(tmp_path):
    return tmp_path / "kazimiesh.db"


@pytest.fixture
def conn(database):
    connection = connect(database)
    for number in range(1, 9):
        add_problem(connection, number)
    yield connection
    connection.close()


@pytest.fixture
def queue():
    return FakeQueue()


@pytest.fixture
def cards(conn, queue):
    return SqliteCards(conn, queue, settings())
