"""The two sides of the spool together, without Docker."""

import json
import os
import subprocess
import sys
import threading

import pytest

from kazimiesh.workshop import tester as process_of
from kazimiesh.workshop.runner import Runner, RunnerError, RunResult
from kazimiesh.workshop.spool import SpoolRunner, clear

COMMAND = ("python", "-m", "pytest")


class Container:
    def __init__(self, result=RunResult(1, "1 failed", False)):
        self.result = result
        self.seen = []

    def run(self, folder, command):
        self.seen.append((folder, tuple(command), sorted(p.name for p in folder.rglob("*"))))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture
def place(tmp_path):
    class Place:
        spool, private, stage = tmp_path / "spool", tmp_path / "private", tmp_path / "stage"
        container = Container()

        def tester(self):
            tester = process_of.Tester(self.spool, self.private, {"demo-shop": process_of.Tested(self.container, COMMAND)})
            tester.start()
            return tester

        def ask(self, command=(*COMMAND, "tests/test_new.py"), app="demo-shop", tester=None, before=lambda: None):
            """Each time the workshop would sleep, the tester works."""
            tester = tester or self.tester()

            def turn(_):
                before()
                tester.tick()

            return SpoolRunner(self.spool, app, sleep=turn).run(self.stage, command)

    for folder in (Place.spool / "requests", Place.spool / "results", Place.private, Place.stage / "shop"):
        folder.mkdir(parents=True)
    (Place.stage / "shop" / "cart.py").write_text("x = 1\n")
    return Place()


def test_the_result_comes_back_and_nothing_is_left(place):
    assert isinstance(SpoolRunner(place.spool, "demo-shop"), Runner)
    tester = place.tester()
    assert place.ask(tester=tester) == RunResult(1, "1 failed", False)
    ((folder, command, names),) = place.container.seen
    assert folder.parent == place.private and command == (*COMMAND, "tests/test_new.py") and names == ["cart.py", "shop"]
    assert list((place.spool / "requests").iterdir()) == [] and list(place.private.iterdir()) == []
    tester.tick()
    assert list((place.spool / "results").iterdir()) == []


@pytest.mark.parametrize("command, app, code", [
    (("sh", "-c", "id"), "demo-shop", "command_differs"),
    ((*COMMAND, "-p", "evil"), "demo-shop", "command_differs"),
    ((*COMMAND, "--rootdir=/"), "demo-shop", "command_differs"),
    (COMMAND[:2], "demo-shop", "command_differs"),
    (COMMAND, "another-app", "app_unknown"),
])
def test_only_the_tests_of_a_known_application_run(place, command, app, code):
    with pytest.raises(RunnerError, match=code):
        place.ask(command, app)
    assert place.container.seen == []


def test_a_container_that_does_not_start_is_no_test_result(place):
    place.container.result = FileNotFoundError("docker")
    with pytest.raises(RunnerError, match="tester_failed"):
        place.ask()


def test_without_a_tester_the_wait_ends(place):
    time = iter(range(0, 10_000, 10))
    runner = SpoolRunner(place.spool, "demo-shop", clock=lambda: next(time), sleep=lambda _: None)
    with pytest.raises(RunnerError, match="tester_unavailable"):
        runner.run(place.stage, COMMAND)
    assert list((place.spool / "requests").iterdir()) == []
    with pytest.raises(RunnerError, match="tester_unavailable"):
        SpoolRunner(place.spool / "nowhere", "demo-shop").run(place.stage, COMMAND)


def test_a_tester_that_died_does_the_request_again(place):
    name = "a" * 32
    request = place.spool / "requests" / name
    (request / "src").mkdir(parents=True)
    (request / "request.json").write_text(json.dumps({"app": "demo-shop", "command": COMMAND}))
    (place.spool / "results" / f"{name}.taken").write_text("")
    (place.private / name).mkdir()
    place.tester().tick()
    assert len(place.container.seen) == 1 and (place.spool / "results" / f"{name}.json").exists()
    clear(place.spool)
    assert list((place.spool / "requests").iterdir()) == []


@pytest.mark.parametrize("answer", [
    "", "[]", "{}", '{"exit_code": true, "output": "", "timed_out": false}', '{"exit_code": 0, "output": ""}',
    '{"exit_code": 0, "output": "", "timed_out": false, "more": 1}', '{"error": "something else"}', "x" * 200_000,
])
def test_an_answer_in_another_form_is_never_a_pass(place, answer):
    def forge():
        for request in (place.spool / "requests").iterdir():
            (place.spool / "results" / f"{request.name}.json").write_text(answer)

    class Silent:
        def tick(self): ...

    with pytest.raises(RunnerError, match="tester_failed"):
        place.ask(tester=Silent(), before=forge)


@pytest.mark.skipif(os.name != "posix", reason="links need rights on Windows")
def test_links_and_pipes_do_not_lead_out(place, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("secret")
    (place.stage / "link.py").symlink_to(secret)
    process_of.copy_code(place.stage, tmp_path / "copy")
    assert (tmp_path / "copy" / "link.py").is_symlink()  # as a link, which leads nowhere in the container
    os.mkfifo(place.stage / "pipe")
    with pytest.raises(process_of.Refused):
        process_of.copy_code(place.stage, tmp_path / "copy2")
    (tmp_path / "whole").symlink_to(place.stage)
    with pytest.raises(process_of.Refused):
        process_of.copy_code(tmp_path / "whole", tmp_path / "copy3")
    name = "b" * 32
    (place.spool / "requests" / name / "src").mkdir(parents=True)
    (place.spool / "requests" / name / "request.json").symlink_to(secret)
    place.tester().tick()
    assert json.loads((place.spool / "results" / f"{name}.json").read_text()) == {"error": "bad_request"}


@pytest.mark.parametrize("text", ["", "[]", "{}", '{"a": {}}', '{"a": {"image": "x", "volume": "/"}}', '{"a": {"image": "-v"}}',
                                  '{"a": {"image": "x", "command": "sh"}}', '{"a": {"image": "x", "timeout_s": 0}}'])
def test_unclear_settings_are_refused(text):
    with pytest.raises(ValueError):
        process_of.load(text)
    assert process_of.load('{"demo-shop": {"image": "demo-shop-test:1"}}')["demo-shop"].command[:3] == ("python", "-I", "-m")


def test_it_runs_as_a_process_without_any_package(place, tmp_path):
    settings = tmp_path / "tester.json"
    settings.write_text(json.dumps({"demo-shop": {"image": "demo-shop-test:1", "command": COMMAND}}))
    (tmp_path / "bin").mkdir()
    docker = tmp_path / "bin" / "docker"
    docker.write_text("#!/bin/sh\necho \"$#\"; exit 5\n")
    docker.chmod(0o755)
    source = os.path.dirname(os.path.dirname(os.path.dirname(sys.modules["kazimiesh.workshop.tester"].__file__)))
    process = subprocess.Popen(
        [sys.executable, "-S", "-m", "kazimiesh.workshop.tester"],  # -S: no installed packages
        env={"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "PYTHONPATH": source, "KAZIMIESH_SPOOL_DIR": str(place.spool),
             "KAZIMIESH_TESTER_DIR": str(place.private), "KAZIMIESH_TESTER_SETTINGS": str(settings)},
        stderr=subprocess.PIPE, text=True)
    guard = threading.Timer(60, process.kill)
    guard.start()
    try:
        assert SpoolRunner(place.spool, "demo-shop", take_s=30, tick_s=0.05).run(place.stage, COMMAND).exit_code == 5
        process.terminate()
        assert process.wait(30) == 0
    finally:
        guard.cancel()
        process.kill()
        process.stderr.close()
