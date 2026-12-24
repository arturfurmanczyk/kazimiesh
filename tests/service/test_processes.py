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

from platnerz import service
from platnerz.core.db import connect
from platnerz.core.export import parse_export
from platnerz.diagnosis.budget import Budget
from platnerz.diagnosis.model import Reply, Request, Usage
from platnerz.signals.store import SqliteSignals


def seed(tmp_path):
    """A database with stored searches that fail, so that a diagnosis has something to do."""
    conn = connect(tmp_path / "platnerz.db")
    now = clock()
    SqliteSignals(conn).save("demo-shop", parse_export(Shop().fetch(now.date())), now)
    return conn


def calls(conn):
    return conn.execute("SELECT output_tokens, cost_microusd FROM model_calls").fetchall()


def wait_for(condition, seconds=30):
    limit = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < limit, "waited too long"
        time.sleep(0.05)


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
        assert model.asked.wait(30), process.stdout.read()
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=30)[0]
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
    name = "claude-sonnet-5-6"

    def __init__(self, before_reply=True):
        self.before_reply = before_reply

    def turn(self, request):
        os.kill(os.getpid(), signal.SIGTERM)
        return Reply([], (), "end_turn", Usage(10, 10))


@pytest.fixture
def handlers():
    old = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGTERM, old[0])
    signal.signal(signal.SIGINT, old[1])


def test_a_signal_outside_a_call_does_not_cut_anything(handlers):
    stop = service.Stop(only_in_calls=True)
    stop.install()
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(0.01)
    assert stop.requested
    model = service.StoppableModel(KillingModel(), stop)
    with pytest.raises(service.ModelError, match="stopping") as error:
        model.turn(Request("", (), (), 10))
    assert not error.value.maybe_billed and error.value.service_down


def test_a_signal_during_a_call_is_booked_by_the_budget(tmp_path, handlers):
    conn = connect(tmp_path / "platnerz.db")
    stop = service.Stop(only_in_calls=True)
    stop.install()
    budget = Budget(conn, Decimal(10))
    with pytest.raises(service.Interrupted):
        budget.call(service.StoppableModel(KillingModel(), stop), Request("", (), (), 100),
                    prompt_tokens=1000, app_id="demo-shop", problem_id=None, now=clock())
    assert [row[0] for row in calls(conn)] == [100]
    os.kill(os.getpid(), signal.SIGTERM)  # a second one is ignored


def test_the_service_answers_and_stops_with_its_job(tmp_path):
    seed(tmp_path)
    model = SilentModelService()
    port = free_port()
    env = environment(tmp_path, ANTHROPIC_BASE_URL=model.url, NO_PROXY="*", PLATNERZ_PORT=str(port),
                      PLATNERZ_PUBLIC_URL=f"http://localhost:{port}")
    process = start(["serve"], env)
    try:
        # The night runs first, at once on a new service; then the diagnosis, which hangs.
        assert model.asked.wait(30)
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
            assert browser.get("/").status_code == 200
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=40)[0]
    finally:
        process.kill()
        model.server.close()
    assert process.returncode == 0, output
    conn = connect(tmp_path / "platnerz.db")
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
