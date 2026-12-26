"""A paused application gets no fix."""

from dataclasses import replace

from change_helpers import APP, NOW, add_card

from kazimiesh.core.db import connect
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.settings import Settings, WorkshopSettings
from kazimiesh.repairs import next_card

SETTINGS = Settings(apps=(replace(APP, workshop=WorkshopSettings(enabled=True)),))


def test_the_workshop_takes_no_card_of_a_paused_application(tmp_path):
    conn = connect(tmp_path / "k.db")
    add_card(conn, settings=SETTINGS)
    assert next_card(conn, SETTINGS, NOW) is not None
    set_pause(conn, SETTINGS.apps[0].id, True, "owner", NOW)
    assert next_card(conn, SETTINGS, NOW) is None
    set_pause(conn, SETTINGS.apps[0].id, False, "owner", NOW)
    assert next_card(conn, SETTINGS, NOW) is not None
