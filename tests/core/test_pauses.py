from datetime import UTC, datetime

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.pauses import is_paused, read_pause, set_pause

NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
LATER = datetime(2026, 1, 6, 12, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path):
    conn = connect(tmp_path / "p.db")
    yield conn
    conn.close()


def test_an_application_is_paused_and_goes_on(conn):
    assert read_pause(conn, "demo-shop") is None and not is_paused(conn, "demo-shop")
    set_pause(conn, "demo-shop", True, " owner ", NOW)
    pause = read_pause(conn, "demo-shop")
    assert (pause.paused, pause.changed_by, pause.changed_at) == (True, "owner", NOW)
    assert not is_paused(conn, "my-app")  # each on its own
    set_pause(conn, "demo-shop", False, "owner", LATER)
    assert not is_paused(conn, "demo-shop") and read_pause(conn, "demo-shop").changed_at == LATER
    assert conn.execute("SELECT count(*) FROM app_pauses").fetchone()[0] == 2


def test_the_same_again_keeps_who_was_first(conn):
    set_pause(conn, "demo-shop", False, "owner", NOW)
    assert read_pause(conn, "demo-shop") is None
    set_pause(conn, "demo-shop", True, "owner", NOW)
    assert set_pause(conn, "demo-shop", True, "other", LATER).changed_by == "owner"


@pytest.mark.parametrize("name", ["", "  ", "x" * 101])
def test_a_pause_needs_a_name(conn, name):
    with pytest.raises(ValueError):
        set_pause(conn, "demo-shop", True, name, NOW)
