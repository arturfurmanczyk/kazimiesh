from datetime import time

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.settings import SettingsError, load_settings

APPS = """
apps:
  - id: demo-shop
    name: Demo shop
    source: {host: demo-shop.invalid, user: kazimiesh}
    code_path: app
"""


def test_the_hours_have_defaults():
    settings = load_settings(APPS)
    assert settings.night_at == time(2, 30)
    assert (settings.diagnosis_day, settings.diagnosis_at) == (0, time(5, 0))


def test_the_hours_can_be_set():
    settings = load_settings(APPS + 'night_at: "23:05"\ndiagnosis_at: "sun 00:15"\n')
    assert settings.night_at == time(23, 5)
    assert (settings.diagnosis_day, settings.diagnosis_at) == (6, time(0, 15))


@pytest.mark.parametrize(
    "line",
    ["night_at: 2:30", 'night_at: "24:00"', 'night_at: "2:30"', "night_at: null",
     'diagnosis_at: "05:00"', 'diagnosis_at: "monday 05:00"', 'diagnosis_at: "mon 5"', "diagnosis_at: 3"],
)
def test_a_wrong_hour_is_refused_without_its_value(line):
    with pytest.raises(SettingsError) as error:
        load_settings(APPS + line + "\n")
    assert str(error.value).startswith(line.split(":")[0])
    assert "24:00" not in str(error.value) and "monday" not in str(error.value)


def test_the_zone_of_the_panel_is_utc_unless_set():
    assert load_settings(APPS).time_zone == "UTC"
    assert load_settings(APPS + "time_zone: Europe/Warsaw\n").time_zone == "Europe/Warsaw"


@pytest.mark.parametrize("value", ["Europe/Nowhere", "Europe", "../etc/passwd", "''", "2", "null"])
def test_a_wrong_zone_is_refused_without_its_value(value):
    with pytest.raises(SettingsError) as error:
        load_settings(APPS + f"time_zone: {value}\n")
    assert str(error.value).startswith("time_zone: expected") and "Nowhere" not in str(error.value)


def test_the_database_keeps_the_runs(tmp_path):
    conn = connect(tmp_path / "a.db")
    conn.execute("INSERT INTO runs (job, started_at) VALUES ('night', '2026-01-01T02:30:00Z')")
    with pytest.raises(Exception):
        conn.execute("INSERT INTO runs (job, started_at) VALUES ('other', '2026-01-01T02:30:00Z')")
    conn.close()
