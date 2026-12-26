import os
import signal
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime

import httpx
import pytest

from kazimiesh import service
from kazimiesh.analytics.report import Filters, report
from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.types import CardKind, CardStatus, Decision, Verdict
from kazimiesh.demo.run import build, demo
from kazimiesh.signals.queue import SqliteQueue


@pytest.mark.parametrize("now", ["2026-03-10T09:00:00Z", "2027-01-01T00:00:00Z", "2026-12-24T23:59:59Z"])
def test_the_demo_shows_every_state(tmp_path, now):
    conn, settings, _ = build(tmp_path, datetime.fromisoformat(now))
    cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
    status = {card.id: card for card in cards.list()}
    assert len(status) == 6
    waiting = {card.draft.kind for card in cards.list(CardStatus.OPEN)}
    assert waiting == {CardKind.FIX, CardKind.NEEDS_DATA}
    taken_back, ready = cards.list(CardStatus.IN_REPAIR)
    assert (datetime.fromisoformat(now).date() - cards.record(taken_back.id).approved_on).days >= 60
    changes = SqliteChanges(conn)
    ((view,), (waits,)) = changes.of_card(taken_back.id), changes.of_card(ready.id)
    assert [str(step) for step, _ in view.steps] == ["merging", "merged", "deployed", "rolled_back"]
    assert view.code == "health_failed" and waits.decidable and waits.answer is None
    helped = next(c for c in cards.list(CardStatus.CLOSED) if cards.record(c.id).result.verdict == Verdict.HELPED)
    (view,) = changes.of_card(helped.id)
    assert [str(step) for step, _ in view.steps] == ["merging", "merged", "deployed", "healthy"]
    verdicts = sorted(cards.record(card.id).result.verdict for card in cards.list(CardStatus.CLOSED))
    assert verdicts == [Verdict.HELPED, Verdict.NOT_ENOUGH_DATA]
    conn.close()


def test_the_demo_refuses_an_address_of_others():
    with pytest.raises(service.ConfigError):
        demo({"KAZIMIESH_PUBLIC_URL": "https://panel.demo-shop.invalid"}, lambda: datetime.now(UTC))


def test_the_demo_runs_as_a_command(tmp_path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "kazimiesh", "demo"],
        env=os.environ | {"KAZIMIESH_PORT": str(port), "TMPDIR": str(tmp_path)},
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
            assert 'href="/projects/demo-shop"' in browser.get("/").text
            # The cards come before the queue; the runs further down link to them again.
            listed = browser.get("/projects/demo-shop").text.split('id="queue"')[0]
            assert listed.count('href="/cards/') == 6
            for word in ("Helped", "Not enough data", "In repair", "Cause not known yet", "Finished changes waiting"):
                assert word in listed
        process.send_signal(signal.SIGTERM)
        rest = process.communicate(timeout=60)[0]
    finally:
        process.kill()
    assert process.returncode == 0, rest
    assert list(tmp_path.iterdir()) == []  # the database of the demo is gone


def test_the_demo_in_polish(tmp_path):
    conn, settings, _ = build(tmp_path, datetime.fromisoformat("2026-12-24T12:00:00Z"), "pl")
    cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
    assert len(cards.list()) == 6
    for card in cards.list():
        draft = card.draft
        assert draft.language == "pl"
        assert draft.evidence.startswith("Pomiar od ") and "Pliki wskazane do tej zmiany:" in draft.fix
        for english in ("Measured", "Files named", "test for it", "Record "):
            assert english not in draft.evidence + draft.fix + (draft.cause or "")
    conn.close()


def test_a_yes_in_the_demo_goes_all_the_way(tmp_path):
    now = datetime.fromisoformat("2026-12-24T12:00:00Z")
    conn, settings, shop = build(tmp_path, now)
    cards = SqliteCards(conn, SqliteQueue(conn, settings), settings)
    changes = SqliteChanges(conn)
    search = next(c for c in cards.list(CardStatus.OPEN) if c.draft.kind == CardKind.FIX)
    cards.decide(search.id, Decision.YES, now)
    shop.repair(settings, conn, lambda: now)
    (view,) = changes.of_card(search.id)
    before = shop.server.running
    shop.release(settings, conn, lambda: now)
    assert shop.server.running == before  # nothing goes out without the second yes
    changes.approve("demo-shop", view.change.commit, now)
    shop.release(settings, conn, lambda: now)
    assert shop.server.running == view.change.commit == shop.main()
    assert cards.get(search.id).release_day == now.date()
    conn.close()


def test_the_demo_fills_the_screen_of_numbers(tmp_path):
    now = datetime.fromisoformat("2026-03-10T09:00:00Z")
    conn, _, _ = build(tmp_path, now)
    found = report(conn, Filters(), now, count_demo=True)
    assert found["accuracy"]["all"] == {"right": 2, "rated": 3, "share": None}
    assert found["accuracy"]["unknown"] == 1
    assert found["decisions"]["cards"] == 6 and found["verdicts"]["helped"] == 1
    assert found["costs"]["helped_usd"] > 0 and found["costs"]["card_usd"] > 0
    assert found["stops"]["without_card"] == {"refusal": 1, "too_small": 1}
    assert found["workshop"]["rollbacks"] == 1
    assert len(found["versions"]) == 2
    for version in found["versions"]:
        assert report(conn, Filters(version=version["version"]), now, count_demo=True)["decisions"]
    conn.close()
