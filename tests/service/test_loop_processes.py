"""The workshop, the release part and the messages as the service runs them."""

import json
import os
import signal
import threading
import time
from io import BytesIO

import pytest
from change_helpers import add_card, cards_of
from service_helpers import SETTINGS, clock, environment, start

from kazimiesh import service
from kazimiesh.changes.messages import Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.db import connect
from kazimiesh.demo.loop import Shop

KEYS = ("DEPLOY_KEY", "HEALTH_KEY", "ROLLBACK_KEY", "PUSH_KEY")
WORKSHOP = "    workshop: {enabled: true}\n"


def prepared(folder, *, settings="", spool=True, keys=False):
    env = environment(folder, KAZIMIESH_SPOOL_DIR=str(folder / "spool"), KAZIMIESH_RELEASE_DIR=str(folder / "release"))
    (folder / "settings.yaml").write_text(SETTINGS + settings, encoding="utf-8")
    if spool:
        for name in ("requests", "results"):
            (folder / "spool" / name).mkdir(parents=True)
    for name in KEYS if keys else ():
        (folder / name).write_text(f"marker-{name}\n")
        env[f"KAZIMIESH_{name}_FILE"] = str(folder / name)
    return env


def test_nothing_of_the_loop_runs_unless_it_is_switched_on(tmp_path):
    env = prepared(tmp_path, spool=False)
    conn = connect(tmp_path / "kazimiesh.db")
    add_card(conn)
    config = service.load_config(env)
    assert not service.is_due(conn, "repair", config.settings, clock())
    del env["KAZIMIESH_MODEL_KEY_FILE"]  # it is not even asked for
    assert service.run_job("repair", env, clock) == service.OK
    assert conn.execute("SELECT count(*) FROM repairs").fetchone()[0] == 0
    with pytest.raises(service.ConfigError, match="release"):
        service.run_releases(env, clock, threading.Event())


def test_a_workshop_that_is_on_needs_its_folder(tmp_path):
    with pytest.raises(service.ConfigError, match="KAZIMIESH_SPOOL_DIR"):
        service.serve(prepared(tmp_path, settings=WORKSHOP, spool=False), clock)


def test_the_workshop_shares_the_lock_of_the_diagnosis(tmp_path, monkeypatch):
    env = prepared(tmp_path, settings=WORKSHOP)
    conn = connect(tmp_path / "kazimiesh.db")
    add_card(conn)
    assert service.is_due(conn, "repair", service.load_config(env).settings, clock())
    seen = []
    monkeypatch.setattr(service, "repair_next", lambda *given: seen.append(given))
    with service.run_lock(tmp_path / "kazimiesh.db"):
        assert service.run_job("repair", env, clock) == service.BUSY
        assert service.run_job("week", env, clock) == service.BUSY
    assert seen == []
    assert service.run_job("repair", env, clock) == service.OK
    ((settings, _, author, reviewer, *_),) = seen
    assert author.name == settings.model and reviewer.name == settings.reviewer_model != author.name


def test_a_stopped_repair_leaves_nothing_behind_and_goes_on_later(tmp_path):
    """The real process, stopped while it waits for the tester. Nothing has been paid for by then."""
    env = prepared(tmp_path, settings=WORKSHOP)
    shop_folder = tmp_path / "shop"
    shop_folder.mkdir()
    Shop(shop_folder)
    (tmp_path / "settings.yaml").write_text(SETTINGS.replace("code_path: app", "code_path: shop/code") + WORKSHOP)
    conn = connect(tmp_path / "kazimiesh.db")
    add_card(conn)
    process = start(["repair"], env)
    requests = tmp_path / "spool" / "requests"
    try:
        deadline = time.monotonic() + 60
        while not list(requests.glob("*/request.json")):
            assert time.monotonic() < deadline and process.poll() is None, process.stdout.read()
            time.sleep(0.05)
        assert json.loads(next(requests.glob("*/request.json")).read_text())["app"] == "demo-shop"
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=60)[0]
    finally:
        process.kill()
    assert process.returncode == 0 and "marker" not in output, output
    assert list(requests.iterdir()) == [] and list((tmp_path / "work" / "demo-shop").iterdir()) == []
    assert conn.execute("SELECT count(*) FROM model_calls").fetchone()[0] == 0
    assert service.is_due(conn, "repair", service.load_config(env).settings, clock())


RELEASE = "    release: {{enabled: true, remote: '{remote}'}}\n"


def test_the_release_part_needs_four_different_keys(tmp_path):
    env = prepared(tmp_path, settings=RELEASE.format(remote="x"), keys=True)
    (tmp_path / "HEALTH_KEY").write_text("marker-DEPLOY_KEY")
    with pytest.raises(service.ConfigError, match="four different") as error:
        service.run_releases(env, clock, threading.Event())
    assert "marker" not in str(error.value)
    (tmp_path / "PUSH_KEY").unlink()
    with pytest.raises(service.ConfigError, match="KAZIMIESH_PUSH_KEY_FILE"):
        service.run_releases(env, clock, threading.Event())


FAKE_SSH = """#!/bin/sh
for word; do case "$word" in deploy|health|rollback) name="$word";; esac; last="$word"; done
echo "$name" >> {log}
case "$name" in
  deploy) echo "$last" > {running};;
  health) printf '{{"status": "ok", "version": "%s"}}\\n' "$(cat {running})";;
esac
"""


def test_the_release_part_as_a_process(tmp_path, monkeypatch):
    """Real process, real git and the real connector; only ssh is a script. It needs no model key."""
    shop_folder = tmp_path / "shop"
    shop_folder.mkdir()
    shop = Shop(shop_folder)
    release = RELEASE.format(remote=shop.shared)
    env = prepared(tmp_path, settings=release, keys=True)
    for name in ("MODEL_KEY", "SSH_KEY", "PASSWORD_HASH"):
        del env[f"KAZIMIESH_{name}_FILE"]
    tools = tmp_path / "bin"
    tools.mkdir()
    running, log = tmp_path / "running", tmp_path / "log"
    running.write_text(shop.main())
    (tools / "ssh").write_text(FAKE_SSH.format(running=running, log=log))
    (tools / "ssh").chmod(0o755)
    conn = connect(tmp_path / "kazimiesh.db")
    settings = service.load_config(env).settings
    from dataclasses import replace

    from kazimiesh.core.settings import WorkshopSettings
    from kazimiesh.demo.loop import COMMAND

    on = replace(settings, apps=(replace(settings.apps[0], code_path=str(shop.code),
                                         workshop=WorkshopSettings(enabled=True, command=COMMAND)),))
    card = add_card(conn, settings=on, now=clock())
    shop.repair(on, conn, clock)
    store = SqliteChanges(conn)
    change = store.of_card(card.id)[0].change
    store.approve("demo-shop", change.commit, clock())
    process = start(["releases"], env | {"PATH": f"{tools}:{os.environ['PATH']}"})
    try:
        deadline = time.monotonic() + 60
        while cards_of(conn).get(card.id).release_day is None:
            assert time.monotonic() < deadline and process.poll() is None
            time.sleep(0.1)
        with pytest.raises(service.Busy):  # no backup is put in place under it
            service.restore(tmp_path / "kazimiesh.db", BytesIO(b"x"), clock())
        process.send_signal(signal.SIGTERM)
        output = process.communicate(timeout=60)[0]
    finally:
        process.kill()
    assert process.returncode == 0 and "marker" not in output, output
    assert running.read_text().strip() == change.commit == shop.main()
    assert log.read_text().split() == ["health", "deploy", "health"]


def test_messages_are_sent_beside_the_jobs_until_they_arrive(tmp_path):
    conn = connect(tmp_path / "kazimiesh.db")
    add_card(conn)
    Messages(conn, clock).write("change 1", 1, "failed", "migration")
    arrived = threading.Event()
    answers = [False, RuntimeError("secret"), True]
    got = []

    class Phone:
        def event(self, event, url):
            got.append((event, url))
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if answer:
                arrived.set()
            return answer

    sender = service.Sender(tmp_path / "kazimiesh.db", Phone(), "https://panel.demo-shop.invalid", clock, tick_s=0.01)
    sender.start()
    assert arrived.wait(30)
    sender.stop()
    assert set(got) == {("failed", "https://panel.demo-shop.invalid/cards/1")} and len(got) == 3
