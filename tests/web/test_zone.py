"""The hours of the panel in the zone of the settings. The days of the database stay in UTC."""

import re
from datetime import time

import pytest
from projects_helpers import Screen, settings, when

from kazimiesh.core.db import utc_text
from kazimiesh.core.pauses import set_pause


def opened(tmp_path, **more):
    return Screen(tmp_path, settings(**more)).sign_in()


def common_settings(page):
    return re.sub(r"<[^>]+>|\s+", " ", page[page.index('id="settings"'):])


def test_in_utc_every_hour_says_so(tmp_path):
    screen = opened(tmp_path)
    screen.fetched(at=when("2026-03-10T02:30:00Z"))
    assert "2026-03-10, 02:30 UTC" in screen.page()
    assert "every night at 02:30 UTC" in screen.part(screen.page(), "new-app")
    shown = common_settings(screen.page("/projects/demo-shop/settings"))
    assert "02:30 UTC" in shown and "Monday 05:00 UTC" in shown


@pytest.mark.parametrize("language, day", [("en", "2026-03-10"), ("pl", "10.03.2026")])
def test_another_zone_moves_every_hour_and_no_page_says_utc(tmp_path, language, day):
    screen = opened(tmp_path, time_zone="Europe/Warsaw")
    screen.fetched(at=when("2026-03-10T02:30:00Z"))
    screen.failed("my-app", "timeout", at=when("2026-03-10T02:31:00Z"))
    set_pause(screen.conn, "my-app", True, "owner", when("2026-03-10T02:32:00Z"))
    screen.conn.execute("INSERT INTO runs (job, started_at, finished_at) VALUES ('night', ?, ?)",
                        (utc_text(when("2026-03-10T02:33:00Z")),) * 2)
    home, project = screen.page("/", language), screen.page("/projects/demo-shop/history", language)
    for hour in ("03:30", "03:31", "03:32"):
        assert f"{day}, {hour}" in home, hour
    assert f"{day}, 03:33" in project
    shown = common_settings(screen.page("/projects/demo-shop/settings", language))
    assert "03:30" in shown and "06:00" in shown and "Europe/Warsaw" in shown
    card = screen.card()
    for path in ("/", "/projects/demo-shop", "/projects/demo-shop/history", "/projects/demo-shop/settings",
                 "/projects/new-app", "/history", f"/cards/{card.id}"):
        assert "UTC" not in screen.page(path, language), path


def test_the_day_moves_with_the_hour(tmp_path):
    screen = opened(tmp_path, time_zone="Europe/Warsaw")
    screen.fetched(at=when("2026-03-09T23:30:00Z"))
    assert "2026-03-10, 00:30" in screen.page()


def test_the_weekly_diagnosis_can_fall_on_another_day_in_the_zone(tmp_path):
    screen = opened(tmp_path, time_zone="Europe/Warsaw", diagnosis_at=time(23, 30))
    assert "Tuesday 00:30" in common_settings(screen.page("/projects/demo-shop/settings"))


def test_summer_time_is_that_of_the_next_run(tmp_path):
    screen = opened(tmp_path, time_zone="Europe/Warsaw")
    screen.clock.now = when("2026-07-01T09:00:00Z")
    screen.sign_in()
    shown = common_settings(screen.page("/projects/demo-shop/settings"))
    assert "04:30" in shown and "07:00" in shown


def test_the_queue_names_the_day_of_the_next_diagnosis_in_the_zone(tmp_path):
    screen = opened(tmp_path, time_zone="Europe/Warsaw", diagnosis_at=time(23, 30))
    screen.fetched()
    screen.problem(state="queued")
    screen.queue.refresh("demo-shop", screen.clock().date())
    assert "Waits for the diagnosis on 2026-03-17" in screen.page("/projects/demo-shop/problems")
