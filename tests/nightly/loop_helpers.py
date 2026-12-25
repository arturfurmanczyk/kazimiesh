"""A demo shop whose days can be chosen, and a simulated calendar around it."""

import shutil
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from importlib import resources

from kazimiesh.cards.store import SqliteCards
from kazimiesh.core.db import connect
from kazimiesh.core.settings import AppSettings, Settings, Source
from kazimiesh.core.types import CardStatus
from kazimiesh.demo.model import ScriptedModel, fix
from kazimiesh.demo.world import calls, export
from kazimiesh.nightly import night, week
from kazimiesh.signals.queue import SqliteQueue

START = date(2026, 1, 5)  # a Monday
URL = "https://panel.demo-shop.invalid"
MARKER = "marker-card-text"


def search_fix(promise=0.01):
    return fix(
        "shop/search.py", 7, evidence=f"{MARKER}: an empty list reaches hits[0].",
        cause=f"{MARKER}: no results are not expected.",
        change=f"{MARKER}: return an empty list for no hits.", promise=promise,
    )


def copy_code(folder):
    with resources.as_file(resources.files("kazimiesh.demo") / "app") as source:
        shutil.copytree(source, folder, dirs_exist_ok=True)
    return folder


@dataclass
class Shop:
    """10 of every 100 searches fail until something changes it."""

    calls: int = 300
    errors: int = 30
    changes: dict = field(default_factory=dict)  # first day -> (calls, errors, version)

    def day(self, day):
        total, errors, version = self.calls, self.errors, "1.4.0"
        for first, change in sorted(self.changes.items()):
            if day >= first:
                total, errors, version = change
        return total, errors, version

    def rows(self, day):
        total, errors, _ = self.day(day)
        errors = min(errors, total)
        return calls(day, "search.query", total - errors) + calls(
            day, "search.query", errors, "internal_error"
        )

    def fetch(self, today):
        return export(today, 35, self.rows, version=self.day(today - timedelta(days=1))[2])


class Calendar:
    def __init__(self, tmp_path, apps=None, shop=None, notifier=None, model=None, **settings):
        code = copy_code(tmp_path / "app")
        apps = apps or (AppSettings("demo-shop", "Demo shop", Source("h", "u"), str(code)),)
        self.settings = Settings(apps=apps, **settings)
        self.conn = connect(tmp_path / "kazimiesh.db")
        self.shop = shop or Shop()
        self.notifier = notifier
        self.model = model or ScriptedModel({"search.query": search_fix()})
        self.today = START
        self.cards = SqliteCards(self.conn, SqliteQueue(self.conn, self.settings), self.settings)

    def fetch_of(self, app):
        return lambda: self.shop.fetch(self.today)

    def pass_days(self, days, until=lambda: False):
        for _ in range(days):
            night(self.settings, self.conn, self.fetch_of, self.at(2, 30),
                  notifier=self.notifier, panel_url=URL)
            if self.today.weekday() == 0:
                week(self.settings, self.conn, self.model, self.at(5, 0),
                     notifier=self.notifier, panel_url=URL)
            self.today += timedelta(days=1)
            if until():
                return

    def at(self, hour, minute=0):
        return datetime.combine(self.today, time(hour, minute), UTC)

    def waiting(self):
        return self.cards.list(CardStatus.OPEN)

    def verdicts(self):
        return [row[0] for row in self.conn.execute("SELECT verdict FROM verdicts ORDER BY id")]

    def problem_state(self, problem_id):
        row = self.conn.execute("SELECT state FROM problems WHERE id = ?", (problem_id,)).fetchone()
        return row[0]
