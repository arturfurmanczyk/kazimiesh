"""The two sides of the spool together, without Docker."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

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


class Checker:
    """Answers each command by its first word."""

    def __init__(self):
        self.commands = []

    def run(self, folder, command):
        self.commands.append(tuple(command))
        return RunResult(1, "x" * 100_000, False) if command[0] == "types" else RunResult(0, "fine", False)


def checking(place, checks, timeout_s=600):
    place.container = Checker()
    made = process_of.load(json.dumps({"demo-shop": {
        "image": "demo-shop-test:1", "command": COMMAND, "checks": checks, "timeout_s": timeout_s}}))["demo-shop"]
    tester = process_of.Tester(place.spool, place.private,
                               {"demo-shop": process_of.Tested(place.container, COMMAND, made.checks, made.timeout_s)})
    tester.start()

    class Ticks:
        def __init__(self):
            self.runner = SpoolRunner(place.spool, "demo-shop", sleep=lambda _: tester.tick())

    return Ticks().runner


def test_the_checks_of_the_settings_run_on_the_changed_files(place):
    runner = checking(place, [{"command": ["lint", "--all"], "files": ["*.py"]}, {"command": ["types"]},
                              {"command": ["style"], "files": ["*.ts"]}])
    lint, types, style = runner.check(place.stage, ("shop/cart.py", "notes.md", "@odd.py"))
    assert place.container.commands == [("lint", "--all", "shop/cart.py", "./@odd.py"),
                                        ("types", "shop/cart.py", "notes.md", "./@odd.py")]
    assert (lint.exit_code, types.exit_code, style) == (0, 1, RunResult(0, "", False))
    assert lint.output == "$ lint --all shop/cart.py ./@odd.py\nfine"
    assert types.output.startswith("$ types ") and len(types.output) <= 20_000


@pytest.mark.parametrize("files", [("-x.py",), ("a b.py",), ("--config=x",)])
def test_a_check_takes_only_names_of_files(place, files):
    runner = checking(place, [{"command": ["lint"]}])
    with pytest.raises(RunnerError, match="bad_request"):
        runner.check(place.stage, files)
    assert place.container.commands == []


def test_an_application_without_checks_is_not_asked_for_them(place):
    runner = checking(place, [])
    assert runner.run(place.stage, COMMAND).exit_code == 0
    place.container.commands.clear()
    assert runner.check(place.stage, ("shop/cart.py",)) == () and place.container.commands == []


@pytest.mark.parametrize("checks", [
    "lint", [["lint"]], [{}], [{"command": []}], [{"command": "lint"}], [{"command": ["lint"], "files": "*.py"}],
    [{"command": ["lint"], "files": []}], [{"command": ["lint"], "more": 1}], [{"command": ["x"]}] * 6,
])
def test_unclear_checks_are_refused(checks):
    with pytest.raises(ValueError):
        process_of.load(json.dumps({"demo-shop": {"image": "x", "checks": checks}}))


@pytest.mark.parametrize("limit, checks, waited", [(1800, 0, 1900), (600, 3, 1800), (30, 0, 100)])
def test_the_workshop_waits_as_long_as_the_tester_may_need(place, limit, checks, waited):
    """A slow tester: it has taken the request and answers after `waited` seconds."""
    time = [0]
    answer = {"exit_code": 0, "output": "", "timed_out": False}

    def sleep(_):
        time[0] += 10
        for request in (place.spool / "requests").iterdir():
            taken = place.spool / "results" / f"{request.name}.taken"
            if not taken.exists():
                taken.write_text(json.dumps({"timeout_s": limit, "runs": max(checks, 1), "checks": checks}))
            elif time[0] >= waited:
                given = {"checks": [answer] * checks} if checks else answer
                (place.spool / "results" / f"{request.name}.json").write_text(json.dumps(given))

    runner = SpoolRunner(place.spool, "demo-shop", clock=lambda: time[0], sleep=sleep)
    if checks:
        assert len(runner.check(place.stage, ("shop/cart.py",))) == checks
    else:
        assert runner.run(place.stage, COMMAND).exit_code == 0


def test_the_limit_of_time_is_set_for_each_application_and_reaches_the_container():
    apps = process_of.load('{"a": {"image": "x", "timeout_s": 1800}, "b": {"image": "x"}}')
    assert (apps["a"].timeout_s, apps["b"].timeout_s) == (1800, 600)
    assert "timeout -s KILL 1830 " in apps["a"].runner.command(Path("."), ("x",), "n")[-3]
    with pytest.raises(ValueError):
        process_of.load('{"a": {"image": "x", "timeout_s": 3601}}')


def limits_of(**given):
    command = process_of.load(json.dumps({"a": {"image": "x"} | given}))["a"].runner.command(Path("."), ("x",), "n")
    found = {name: command[command.index(name) + 1] for name in ("--memory", "--memory-swap", "--cpus")}
    return *found.values(), next(word for word in command if word.startswith("/work:")).rpartition("size=")[2]


def test_without_limits_of_its_own_an_application_has_the_known_ones():
    assert limits_of() == ("1g", "1g", "2", "512m")


def test_memory_processors_and_space_are_set_for_each_application():
    assert limits_of(memory_mb=4096, cpus=4, work_mb=2048) == ("4096m", "4096m", "4", "2048m")
    assert limits_of(cpus=0.5) == ("1g", "1g", "0.5", "512m")
    assert limits_of(memory_mb=8192, cpus=8, work_mb=4096)[0] == "8192m"


@pytest.mark.parametrize("given", [
    {"memory_mb": 255}, {"memory_mb": 8193}, {"memory_mb": "4g"}, {"memory_mb": True}, {"memory_mb": 1024.5}, {"memory_mb": None},
    {"cpus": 0}, {"cpus": 0.4}, {"cpus": 8.1}, {"cpus": "2"}, {"cpus": True}, {"cpus": float("nan")}, {"cpus": -1},
    {"work_mb": 63}, {"work_mb": 4097, "memory_mb": 8192}, {"work_mb": 0},
    {"work_mb": 1024}, {"memory_mb": 512},  # the space is a part of the memory
    {"pids": 1000}, {"user": "0:0"},
])
def test_limits_outside_their_bounds_are_refused(given):
    with pytest.raises(ValueError):
        process_of.load(json.dumps({"a": {"image": "x"} | given}))

SLOW = {"commands": [["slow", "a"], ["slow", "b"], ["slow", "c"]], "timeout_s": 1200}


class Parts:
    """Fails for the parts that are named."""

    def __init__(self, *failing):
        self.failing, self.commands = failing, []

    def run(self, folder, command):
        assert (folder / "shop" / "cart.py").is_file()
        self.commands.append(tuple(command))
        return RunResult(int(command[-1] in self.failing), "x" * 100_000, False)


def slow_tests(place, slow, *failing):
    given = {"image": "demo-shop-test:1", "command": COMMAND, **({"slow": slow} if slow else {})}
    made = process_of.load(json.dumps({"demo-shop": given}))["demo-shop"]
    place.container = Parts(*failing)
    parts = made.slow and process_of.Slow(place.container, made.slow.commands, made.slow.timeout_s)
    tester = process_of.Tester(place.spool, place.private,
                               {"demo-shop": process_of.Tested(place.container, COMMAND, slow=parts)})
    tester.start()
    return SpoolRunner(place.spool, "demo-shop", sleep=lambda _: tester.tick())


def test_all_parts_of_the_slow_tests_run_and_the_first_failure_ends_them(place):
    assert [r.exit_code for r in slow_tests(place, SLOW).slow(place.stage)] == [0, 0, 0]
    assert place.container.commands == [("slow", "a"), ("slow", "b"), ("slow", "c")]
    results = slow_tests(place, SLOW, "b").slow(place.stage)
    assert [r.exit_code for r in results] == [0, 1] and len(place.container.commands) == 2
    assert sum(len(r.output) for r in results) <= 20_000


def test_one_part_of_the_slow_tests_can_run_alone(place):
    results = slow_tests(place, SLOW, "b").slow(place.stage, 1)
    assert [r.exit_code for r in results] == [1] and place.container.commands == [("slow", "b")]


@pytest.mark.parametrize("words", [["3"], ["-1"], ["0", "1"], ["slow"], [0]])
def test_only_a_known_part_of_the_slow_tests_runs(place, words):
    runner = slow_tests(place, SLOW)
    with pytest.raises(RunnerError, match="bad_request"):
        runner._ask(place.stage, {"slow": words})
    assert place.container.commands == []


def test_an_application_without_slow_tests_is_not_asked_for_them(place):
    runner = slow_tests(place, None)
    assert runner.slow(place.stage) == () and place.container.commands == []
    (place.spool / "requests").rmdir()  # a second request would fail
    assert runner.slow(place.stage) == ()


@pytest.mark.parametrize("slow", [
    "x", [], {}, {"commands": []}, {"commands": ["slow"]}, {"commands": [[]]}, {"commands": [["x"]] * 6},
    {"commands": [["x"]], "timeout_s": 3601}, {"commands": [["x"]], "timeout_s": True}, {"commands": [["x"]], "more": 1},
])
def test_unclear_slow_tests_are_refused(slow):
    with pytest.raises(ValueError):
        process_of.load(json.dumps({"demo-shop": {"image": "x", "slow": slow}}))


def test_the_slow_tests_have_a_limit_of_time_of_their_own():
    app = process_of.load(json.dumps({"demo-shop": {"image": "x", "timeout_s": 60, "memory_mb": 2048, "slow": SLOW}}))["demo-shop"]
    assert process_of._told(app, "slow") == {"timeout_s": 1200, "runs": 3, "checks": 0, "slow": 3}
    assert process_of._told(app, "command")["timeout_s"] == 60
    command = app.slow.runner.command(Path("/code"), ("slow",), "n")
    assert "2048m" in command and "--network" in command and "timeout -s KILL 1230" in " ".join(command)


def test_a_missing_part_of_the_slow_tests_is_never_a_pass(place, monkeypatch):
    runner = slow_tests(place, SLOW)
    fine = {"exit_code": 0, "output": "", "timed_out": False}
    monkeypatch.setattr(process_of.Tester, "_slow", lambda *_: [fine, fine])
    with pytest.raises(RunnerError, match="tester_failed"):
        runner.slow(place.stage)
