"""Where a card stands on its path. The home page and the card must never say two different things."""

import re
from datetime import timedelta

import pytest
from projects_helpers import Screen
from test_today import order, ready, step, written

from kazimiesh.core.db import utc_text


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def shown_on(screen, path):
    found = re.search(r'<li class="now ?(\w*)" aria-current="step"><span>([^<]*)', screen.page(path))
    return found.groups()


@pytest.mark.parametrize("steps, answer, card, expected", [
    ((), "approve", {}, ("", "Release")),
    ((), "reject", {}, ("stopped", "Fix")),
    (("merging", "merged"), "approve", {}, ("", "Release")),
    (("merging", "failed"), "approve", {}, ("stopped", "Release")),
    (("deployed", "rolled_back"), "approve", {}, ("stopped", "Release")),
    (("deployed", "healthy"), "approve", {"release_day": "2026-03-10"}, ("", "Release")),
    (("deployed", "healthy", "rolling_back", "failed"), "approve", {"release_day": "2026-03-10"}, ("stopped", "Release")),
    # Taking back failed while the fix was already being measured.
    (("deployed", "healthy", "rolling_back", "failed"), "approve",
     {"release_day": "2026-03-10", "status": "measuring"}, ("stopped", "Release")),
    # The owner released by hand after a release that failed.
    (("merging", "failed"), "approve", {"release_version": "2.4.1"}, ("", "Release")),
    (("deployed", "healthy"), "approve", {"release_day": "2026-03-10", "status": "measuring"}, ("", "Measurement")),
])
def test_the_home_page_and_the_card_show_the_same_step(screen, steps, answer, card, expected):
    made = screen.card()
    screen.approve(made)
    commit = ready(screen, made, screen.clock() - timedelta(hours=9))
    written(screen, made)
    order(screen.conn, made.id, commit, answer, utc_text(screen.clock() - timedelta(hours=8)))
    for hours, name in enumerate(steps):
        step(screen.conn, commit, name, utc_text(screen.clock() - timedelta(hours=7 - hours)))
    for column, value in card.items():
        screen.conn.execute(f"UPDATE cards SET {column} = ? WHERE id = ?", (value, made.id))
    assert {path: shown_on(screen, path) for path in ("/", f"/cards/{made.id}")} == {
        "/": expected, f"/cards/{made.id}": expected}


def test_a_change_taken_back_says_so_on_the_home_page(screen):
    made = screen.card()
    screen.approve(made)
    commit = ready(screen, made, screen.clock() - timedelta(hours=9))
    written(screen, made)
    order(screen.conn, made.id, commit, "approve", utc_text(screen.clock() - timedelta(hours=8)))
    step(screen.conn, commit, "rolled_back", utc_text(screen.clock() - timedelta(hours=7)))
    assert "The last change was rejected or taken back" in screen.page("/")
