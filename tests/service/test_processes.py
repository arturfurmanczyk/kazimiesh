"""Real processes and real signals. Nothing leaves this computer: the model is a local socket."""

import os
import signal
import socket
import sys
import threading
import time
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from loop_helpers import Shop
from service_helpers import PASSWORD, clock, environment, free_port, start

from kazimiesh import service
from kazimiesh.core.db import connect
from kazimiesh.core.export import parse_export
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.model import Request
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.signals.store import SqliteSignals


def seed(tmp_path):
    """A database with stored searches that fail, so that a diagnosis has something to do."""
    conn = connect(tmp_path / "kazimiesh.db")
    now = clock()
    SqliteSignals(conn).save("demo-shop", parse_export(Shop().fetch(now.date())), now)
    return conn


def calls(conn):
    return conn.execute("SELECT output_tokens, cost_microusd FROM model_calls").fetchall()


class SilentModelService:
    """Accepts a request and never answers it."""

    def __init__(self):
        self.server = socket.create_server(("127.0.0.1", 0))
        self.asked = threading.Event()
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        self.held = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        try:
            connection, _ = self.server.accept()
        except OSError:
            return
        self.held.append(connection)
        connection.recv(100)
        self.asked.set()


def test_sigterm_books_the_call_in_progress(tmp_path):
    conn = seed(tmp_path)
    model = SilentModelService()
    env = environment(tmp_path, ANTHROPIC_BASE_URL=model.url, NO_PROXY="*")
    process = start(["week"], env)
    try:
        assert model.asked.wait(120), process.stdout.read()
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=90)[0]
    finally:
        process.kill()
        model.server.close()
    assert process.returncode == 0, output
    ((output_tokens, cost),) = calls(conn)
    assert output_tokens == 8000 and cost > 0  # the highest it can have cost
    # Cut short, so it is made up after the next start.
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert "marker" not in output


class KillingModel:
    """Its call is interrupted by a real signal."""

    name = "claude-sonnet-5-6"

    def turn(self, request):
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(5)
        raise AssertionError("the signal did not interrupt")


@pytest.fixture
def handlers():
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGTERM, old[0])
    signal.signal(signal.SIGINT, old[1])


def test_the_signal_ends_a_call_as_systemexit_and_a_second_is_ignored(tmp_path, handlers):
    conn = connect(tmp_path / "kazimiesh.db")
    service.stop_on_signals()
    with pytest.raises(SystemExit):
        Budget(conn, Decimal(10)).call(KillingModel(), Request("", (), (), 100), prompt_tokens=1000,
                                       app_id="demo-shop", problem_id=None, now=clock())
    assert [row[0] for row in calls(conn)] == [100]
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(0.01)


def test_the_service_answers_and_stops_with_its_job(tmp_path):
    seed(tmp_path)
    model = SilentModelService()
    port = free_port()
    env = environment(tmp_path, ANTHROPIC_BASE_URL=model.url, NO_PROXY="*", KAZIMIESH_PORT=str(port),
                      KAZIMIESH_PUBLIC_URL=f"http://localhost:{port}")
    process = start(["serve"], env)
    try:
        # The night runs first, at once on a new service; then the diagnosis, which hangs.
        if not model.asked.wait(120):
            process.kill()
            raise AssertionError(process.communicate()[0])
        base = f"http://localhost:{port}"
        with httpx.Client(base_url=base, trust_env=False, timeout=5) as browser:
            assert browser.get("/health").json() == {"status": "ok"}
            refused = browser.get("/")
            assert refused.status_code == 303 and refused.headers["location"] == "/login"
            page = browser.get("/login")
            token = page.text.split('name="csrf" value="')[1].split('"')[0]
            signed = browser.post("/login", data={"csrf": token, "password": PASSWORD})
            assert signed.status_code == 303
            # The panel reads the database, while the diagnosis runs.
            home = browser.get("/")
            assert home.status_code == 200
            assert 'href="/projects/demo-shop"' in home.text
            assert "Demo shop" in browser.get("/projects/demo-shop").text
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=90)[0]
    finally:
        process.kill()
        model.server.close()
    assert process.returncode == 0, output
    conn = connect(tmp_path / "kazimiesh.db")
    assert len(calls(conn)) == 1, output
    assert [row["job"] for row in conn.execute("SELECT job FROM runs")] == ["night"]
    for secret in ("marker", PASSWORD, "argon2"):
        assert secret not in output


def test_a_job_that_fails_is_not_started_again_at_once(tmp_path):
    config = service.load_config(environment(tmp_path))
    started = []

    def command(job):
        started.append(job)
        return [sys.executable, "-c", "raise SystemExit(2)"]

    scheduler = service.Scheduler(config, command, clock)
    scheduler.run_due()
    scheduler.run_due()
    assert started == ["night", "week"]


# Ideas.

def an_idea(tmp_path):
    conn = seed(tmp_path)
    config = service.load_config(environment(tmp_path))
    return conn, SqliteIdeas(conn, config.settings).create("demo-shop", "Show examples.", clock()).id


def test_the_job_of_ideas_needs_no_model_key_when_no_idea_waits(tmp_path):
    env = environment(tmp_path)
    del env["KAZIMIESH_MODEL_KEY_FILE"]
    assert service.run_job("idea", env, clock) == service.OK


def test_the_job_of_ideas_needs_the_key_when_one_waits(tmp_path):
    an_idea(tmp_path)
    env = environment(tmp_path)
    del env["KAZIMIESH_MODEL_KEY_FILE"]
    with pytest.raises(service.ConfigError, match="MODEL_KEY"):
        service.run_job("idea", env, clock)


def test_the_job_of_ideas_drafts_the_one_that_waits(tmp_path, monkeypatch):
    conn, number = an_idea(tmp_path)
    asked = []
    monkeypatch.setattr(service, "draft_next", lambda settings, conn, model, clock: asked.append(model.name))
    assert service.run_job("idea", environment(tmp_path), clock) == service.OK
    assert asked == [service.load_config(environment(tmp_path)).settings.model]


def test_two_jobs_never_draft_at_once(tmp_path, monkeypatch):
    conn, _ = an_idea(tmp_path)
    monkeypatch.setattr(service, "draft_next", lambda *_: pytest.fail("drafted beside another run"))
    with service.run_lock(tmp_path / "kazimiesh.db"):
        assert service.run_job("idea", environment(tmp_path), clock) == service.BUSY


def test_the_job_of_ideas_is_due_while_one_waits(tmp_path):
    conn = seed(tmp_path)
    settings = service.load_config(environment(tmp_path)).settings
    assert not service.is_due(conn, "idea", settings, clock())
    SqliteIdeas(conn, settings).create("demo-shop", "Show examples.", clock())
    assert service.is_due(conn, "idea", settings, clock())
