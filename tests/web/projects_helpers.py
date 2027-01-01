"""The panel with projects over a real database, with invented applications."""

import re
import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial

from fake_cards import fix_draft
from fastapi.testclient import TestClient
from web_helpers import BASE, HASH, PASSWORD, Clock

from kazimiesh.cards.store import SqliteCards, load_problem
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.core.db import connect, utc_text
from kazimiesh.core.export import parse_export
from kazimiesh.core.settings import AppSettings, Settings, Source, WorkshopSettings
from kazimiesh.core.types import Decision
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.demo.world import calls, export
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.signals.store import SqliteSignals
from kazimiesh.web.app import WebConfig, create_app
from kazimiesh.web.projects import Projects

HOST = "server.demo-shop.invalid"
USER = "secret-user"


def app_settings(app_id, name, **more):
    return AppSettings(app_id, name, Source(HOST, USER, 2222), f"/srv/{app_id}/code", **more)


def settings(**more):
    apps = (
        app_settings("demo-shop", "Demo shop", workshop=WorkshopSettings(enabled=True, command=("run", "SECRET")),
                     expected_codes=("forbidden",), code_remote="git@git.demo-shop.invalid:owner/shop.git"),
        app_settings("my-app", "My app"),
        app_settings("new-app", "New app"),
    )
    more.setdefault("apps", apps)
    more.setdefault("monthly_limit_usd", Decimal("10"))
    return Settings(**more)


class Screen:
    def __init__(self, tmp_path, configured=None, *, ideas=False):
        self.settings = configured or settings()
        connect(tmp_path / "p.db").close()  # makes the schema
        # The test client runs the panel in a thread of its own.
        self.conn = sqlite3.connect(tmp_path / "p.db", isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")  # as `connect` does
        self.clock = Clock()
        self.queue = SqliteQueue(self.conn, self.settings)
        self.cards = SqliteCards(self.conn, self.queue, self.settings)
        self.signals = SqliteSignals(self.conn)
        self.ideas = SqliteIdeas(self.conn, self.settings) if ideas else None
        app = create_app(
            self.cards, WebConfig(password_hash=HASH, public_url=BASE), self.clock,
            problem_of=partial(load_problem, self.conn), desk=ChangeDesk(self.conn, self.settings),
            projects=Projects(self.conn, self.settings), ideas=self.ideas,
        )
        self.client = TestClient(app, base_url=BASE, follow_redirects=False)

    def sign_in(self):
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/login").text).group(1)
        self.client.post("/login", data={"csrf": csrf, "password": PASSWORD})
        return self

    def page(self, path="/", language="en"):
        answer = self.client.get(path, headers={"accept-language": language})
        assert answer.status_code == 200, answer.status_code
        return answer.text

    def part(self, page, app_id):
        """What the home page says about one application."""
        start = page.index(f'id="app-{app_id}"')
        return page[start:page.index("</li>", start)]

    def fetched(self, app_id="demo-shop", version="1.4.0", at=None, days=20, errors=10, rows=None):
        at = at or self.clock() - timedelta(hours=6)
        rows = rows or (lambda day: calls(day, "search.query", 100)
                        + calls(day, "search.query", errors, "internal_error"))
        text = export(at.date(), days, rows, version=version, service=app_id)
        self.signals.save(app_id, parse_export(text), at)

    def failed(self, app_id, code, at=None):
        self.conn.execute("INSERT INTO fetches (app_id, fetched_at, row_count, rejected, error)"
                          " VALUES (?, ?, 0, '[]', ?)", (app_id, utc_text(at or self.clock()), code))

    def problem(self, app_id="demo-shop", state="queued", operation="search.query", code="internal_error"):
        return self.conn.execute(
            "INSERT INTO problems (app_id, fingerprint, kind, operation, error_type, state, first_seen)"
            " VALUES (?, ?, 'error_rate', ?, ?, ?, '2026-03-01')",
            (app_id, f"{operation}/{code}/{state}", operation, code, state)).lastrowid

    def card(self, app_id="demo-shop", operation="search.query", **draft):
        problem = self.problem(app_id, "has_card", operation)
        return self.cards.create(app_id, fix_draft(problem, **draft), self.clock() - timedelta(days=2))

    def approve(self, card):
        self.cards.decide(card.id, Decision.YES, self.clock() - timedelta(days=1))

    def cost(self, app_id, usd, at=None, repair_id=None, problem_id=None):
        self.conn.execute(
            "INSERT INTO model_calls (app_id, problem_id, model, input_tokens, output_tokens, cost_microusd,"
            " called_at, repair_id) VALUES (?, ?, 'm', 1, 1, ?, ?, ?)",
            (app_id, problem_id, int(usd * 1_000_000), utc_text(at or self.clock()), repair_id))

    def diagnosed(self, app_id, problem_id, at, reason="too_small", card_id=None, slot=None):
        self.conn.execute(
            "INSERT INTO diagnoses (app_id, problem_id, slot, calls, started_at, ended_at, reason, card_id)"
            " VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
            (app_id, problem_id, utc_text(slot or at), utc_text(at), utc_text(at), reason, card_id))


def when(text):
    return datetime.fromisoformat(text)
