import os
import signal
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx
import pytest

from platnerz import service
from platnerz.cards.store import SqliteCards
from platnerz.core.types import CardKind, CardStatus, Verdict
from platnerz.demo.run import build, demo
from platnerz.signals.queue import SqliteQueue


@pytest.mark.parametrize("now", ["2026-03-10T09:00:00Z", "2027-01-01T00:00:00Z", "2026-12-24T23:59:59Z"])
def test_the_demo_shows_every_state(tmp_path, now):
    conn, settings = build(tmp_path, datetime.fromisoformat(now))
    cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
    status = {card.id: card for card in cards.list()}
    assert len(status) == 5
    waiting = {card.draft.kind for card in cards.list(CardStatus.OPEN)}
    assert waiting == {CardKind.FIX, CardKind.NEEDS_DATA}
    (in_repair,) = cards.list(CardStatus.IN_REPAIR)
    assert (datetime.fromisoformat(now).date() - cards.record(in_repair.id).approved_on).days >= 60
    verdicts = sorted(cards.record(card.id).result.verdict for card in cards.list(CardStatus.CLOSED))
    assert verdicts == [Verdict.HELPED, Verdict.NOT_ENOUGH_DATA]
    conn.close()


def test_the_demo_refuses_an_address_of_others():
    with pytest.raises(service.ConfigError):
        demo({"PLATNERZ_PUBLIC_URL": "https://panel.demo-shop.invalid"}, lambda: datetime.now(UTC))


def test_the_demo_runs_as_a_command(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "platnerz", "demo"],
        env=os.environ | {"PLATNERZ_PORT": str(port), "TMPDIR": str(tmp_path)},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        password = None
        for line in process.stdout:
            if line.startswith("Password: "):
                password = line.split()[1]
                break
        assert password
        with httpx.Client(base_url=f"http://localhost:{port}", trust_env=False, timeout=30) as browser:
            for _ in range(600):
                try:
                    page = browser.get("/login")
                    break
                except httpx.ConnectError:
                    time.sleep(0.1)
            assert "Demo: invented data" in page.text
            assert browser.get("/").status_code == 303
            token = page.text.split('name="csrf" value="')[1].split('"')[0]
            browser.post("/login", data={"csrf": token, "password": password})
            listed = browser.get("/").text
            assert listed.count('href="/cards/') == 5
            for word in ("Helped", "Not enough data", "In repair", "Cause not known yet", "days ago"):
                assert word in listed
        process.send_signal(signal.SIGTERM)
        rest = process.communicate(timeout=60)[0]
    finally:
        process.kill()
    assert process.returncode == 0, rest
    assert list(tmp_path.iterdir()) == []  # the database of the demo is gone
