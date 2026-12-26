"""A shop where small fixes may go on without a question: real git, real tests, an invented server."""

from dataclasses import replace
from datetime import timedelta

from change_helpers import NOW, cards_of, change, MATERIAL

from kazimiesh.changes.automation import Automation
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.settings import (
    AppSettings,
    AutomaticSettings,
    ReleaseSettings,
    Settings,
    Source,
    WorkshopSettings,
)
from kazimiesh.core.types import CardDraft, CardKind, Confidence, Decision, Promise, Risk
from kazimiesh.demo.loop import COMMAND, Shop

SMALL = {"operation": "stock.available", "place": "shop/stock.py:6"}
OTHER = {"operation": "thumbnails.run", "place": "shop/thumbnails.py:9"}
TOUCHY = {"operation": "cart.add", "place": "shop/cart.py:2"}


class World:
    def __init__(self, folder, *, automatic=True, good=3, level=3):
        self.shop = Shop(folder)
        self.server = self.shop.server
        app = AppSettings(
            "demo-shop", "Demo shop", Source("demo.invalid", "demo"), str(self.shop.code), autonomy=level,
            workshop=WorkshopSettings(enabled=True, command=COMMAND),
            release=ReleaseSettings(enabled=True, remote=str(self.shop.shared)),
            automatic=AutomaticSettings(automatic, 3))
        self.settings = Settings(apps=(app,))
        self.conn = connect(folder / "kazimiesh.db")
        self.store = SqliteChanges(self.conn)
        self.now = NOW
        for number in range(good):
            self.past_release(f"past {number}", f"{number + 1:x}")
        self.base = self.shop.main()
        self.release()  # the release part sees the settings for the first time

    @property
    def app(self):
        return self.settings.apps[0]

    @property
    def automation(self):
        return Automation(self.conn, self.app, lambda: self.now)

    @property
    def cards(self):
        return cards_of(self.conn, self.settings)

    def set_app(self, **values):
        self.settings = replace(self.settings, apps=(replace(self.app, **values),))

    def past_release(self, name, digit, *steps, app_id="demo-shop"):
        """A change of an earlier card that was released, with these last steps."""
        with transaction(self.conn):
            problem = self.conn.execute(
                "INSERT INTO problems (app_id, fingerprint, kind, operation, error_type, first_seen)"
                " VALUES (?, ?, 'error_rate', ?, 'x', '2026-01-01')", (app_id, name, name)).lastrowid
            card = self.conn.execute(
                "INSERT INTO cards (app_id, problem_id, kind, evidence, cause, confidence, fix, risk, promise_target,"
                " promise_days, status, created_at) VALUES (?, ?, 'fix', 'e', 'c', 'high', 'f', 'low', 0, 14, 'closed',"
                " '2026-01-01T00:00:00Z')", (app_id, problem)).lastrowid
        commit = digit * 40
        self.store.save(change(card_id=card, commit=commit, app_id=app_id), self.now, MATERIAL)
        for step in steps or (Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY):
            self.store.record_step(app_id, commit, step, self.now)
        return card, commit

    def new_card(self, what=SMALL, kind=CardKind.FIX, risk=Risk.LOW, fix="Mend the named place."):
        with transaction(self.conn):
            problem = self.conn.execute(
                "INSERT INTO problems (app_id, fingerprint, kind, operation, error_type, first_seen)"
                " VALUES ('demo-shop', ?, 'error_rate', ?, 'internal_error', '2026-01-01')",
                (what["operation"], what["operation"])).lastrowid
        known = kind == CardKind.FIX
        return self.cards.create("demo-shop", CardDraft(
            problem, kind, "Some calls fail.", "An entry may be missing." if known else None, what["place"],
            Confidence.HIGH if known else None, fix, risk, Promise(0.01) if known else None), self.now)

    def yes(self, card):
        self.cards.decide(card.id, Decision.YES, self.now)

    def status(self, card):
        return str(self.cards.get(card.id).status)

    def repair(self):
        return self.shop.repair(self.settings, self.conn, lambda: self.now)

    def release(self, **passed):
        self.now += timedelta(**passed)
        self.shop.release(self.settings, self.conn, lambda: self.now)

    def steps(self, card):
        return [step for step, _ in self.store.of_card(card.id)[0].steps]

    def ready(self, what=SMALL, **values):
        """A finished change of a card that the owner approved."""
        card = self.new_card(what, **values)
        self.yes(card)
        assert self.repair().reason == "ready"
        return card

    def told(self):
        return [row[0] for row in self.conn.execute("SELECT event FROM messages ORDER BY id")]

    def unmet(self, card):
        last = self.automation.decisions(card.id)[-1]
        assert not last.passed
        return {name for name, met in last.rules.items() if not met}
