"""A database with one approved card, and changes for it."""

from datetime import UTC, datetime
from pathlib import Path

from kazimiesh.cards.store import SqliteCards
from kazimiesh.core.changes import Material, ReadyChange
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.settings import AppSettings, Settings, Source
from kazimiesh.core.types import CardDraft, CardKind, Confidence, Decision, Promise, Risk
from kazimiesh.signals.queue import SqliteQueue

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
APP = AppSettings("demo-shop", "Demo shop", Source("demo.invalid", "demo"), "/code")
SETTINGS = Settings(apps=(APP,))
MATERIAL = Material(Path("/work/clone/code"), "diff --git a/x b/x\n+new\n", "Looks right.")


def commit(letter):
    return letter * 40


def change(letter="b", **values):
    return ReadyChange(**({
        "card_id": 1, "app_id": "demo-shop", "base_commit": commit("a"), "commit": commit(letter),
        "files": ("shop/cart.py", "tests/test_new.py"), "tests_passed": True, "review_passed": True,
        "author_model": "model-a", "reviewer_model": "model-b", "has_migration": False, "risk": Risk.LOW,
    } | values))


def cards_of(conn, settings=SETTINGS):
    return SqliteCards(conn, SqliteQueue(conn, settings), settings)


def add_card(conn, *, name="cart.add", decision=Decision.YES, risk=Risk.LOW, settings=SETTINGS, now=NOW, kind=CardKind.FIX):
    with transaction(conn):
        problem = conn.execute(
            "INSERT INTO problems (app_id, fingerprint, kind, operation, error_type, first_seen)"
            " VALUES ('demo-shop', ?, 'error_rate', ?, 'internal_error', '2026-01-01')", (name, name)).lastrowid
    known = kind == CardKind.FIX
    draft = CardDraft(problem_id=problem, kind=kind, evidence="Totals are too low.",
                      cause="Quantity ignored." if known else None, cause_location="shop/cart.py:2" if known else None,
                      confidence=Confidence.HIGH if known else None, fix="Multiply by the quantity.",
                      risk=risk, promise=Promise(0.01) if known else None)
    cards = cards_of(conn, settings)
    card = cards.create("demo-shop", draft, now)
    return cards.decide(card.id, decision, now) if decision else card


def database(folder):
    conn = connect(folder / "kazimiesh.db")
    add_card(conn)
    return conn
