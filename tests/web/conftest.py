import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent))

from fake_cards import PROBLEMS, sample_cards  # noqa: E402

from platnerz.web.app import WebConfig, create_app  # noqa: E402

PASSWORD = "only-for-tests"
HASH = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1).hash(PASSWORD)
BASE = "https://panel.demo-shop.invalid"


class Clock:
    def __init__(self):
        self.now = datetime.fromisoformat("2026-03-10T09:00:00Z")

    def __call__(self):
        return self.now

    def pass_time(self, **kwargs):
        self.now += timedelta(**kwargs)


class Panel:
    """A browser on the panel, with the fake store behind it."""

    def __init__(self, base=BASE, **config):
        self.clock = Clock()
        self.cards = sample_cards()
        config.setdefault("public_url", base)
        self.app = create_app(self.cards, WebConfig(password_hash=HASH, **config), self.clock,
                              problem_of=PROBLEMS.get)
        self.client = TestClient(self.app, base_url=base, follow_redirects=False)

    def csrf(self, path="/"):
        page = self.client.get(path, follow_redirects=True)
        return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)

    def sign_in(self, password=PASSWORD, **fields):
        data = {"csrf": self.csrf("/login"), "password": password, **fields}
        return self.client.post("/login", data=data)

    def post(self, path, **fields):
        """Post with a good token and follow to the page that answers."""
        return self.client.post(path, data={"csrf": self.csrf(), **fields}, follow_redirects=True)


@pytest.fixture
def make_panel():
    return Panel


@pytest.fixture
def anonymous():
    return Panel()


@pytest.fixture
def panel():
    panel = Panel()
    assert panel.sign_in().status_code == 303
    return panel
