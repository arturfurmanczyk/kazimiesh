import sys

import pytest

from kazimiesh.workshop.runner import MAX_OUTPUT_BYTES, ContainerRunner, Runner

FAKE_DOCKER = """
import sys, time
from pathlib import Path

log = Path(__file__).with_suffix(".log")
with log.open("a") as out:
    out.write(repr(sys.argv[1:]) + "\\n")
if sys.argv[1] == "kill":
    if Path(__file__).with_suffix(".stuck").exists():
        sys.exit(1)
    sys.exit(0)
if sys.argv[1] == "rm":
    sys.exit(0)
mode = sys.argv[-1]
if mode == "sleep":
    time.sleep(30)
if mode == "flood":
    sys.stdout.write("x" * 3_000_000 + "END")
if mode.isdigit():
    sys.exit(int(mode))
print("from the tests")
sys.exit(3 if mode == "fail" else 0)
"""


@pytest.fixture
def fake(tmp_path):
    script = tmp_path / "docker.py"
    script.write_text(FAKE_DOCKER)
    return (sys.executable, str(script))


@pytest.fixture
def stage(tmp_path):
    folder = tmp_path / "stage"
    folder.mkdir()
    return folder


def test_the_command_isolates_the_tests(stage, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-for-the-tests")
    runner = ContainerRunner("demo-image:1")
    command = runner.command(stage, ("python", "-m", "pytest"), "name-1")
    options = command[: command.index("demo-image:1")]
    pairs = set(zip(options, options[1:]))
    for expected in [
        ("--network", "none"), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
        ("--user", "10001:10001"), ("--pids-limit", "256"), ("--memory", "1g"), ("--memory-swap", "1g"),
        ("--cpus", "2"), ("--pull", "never"), ("--entrypoint", "sh"),
    ]:
        assert expected in pairs, expected
    assert "--read-only" in options
    mounts = [value for flag, value in pairs if flag in ("--mount", "-v", "--volume")]
    assert mounts == [f"type=bind,source={stage.resolve()},target=/src,readonly"]
    text = " ".join(command)
    assert "not-for-the-tests" not in text and "docker.sock" not in text and "--privileged" not in text
    assert command[-3:] == ["python", "-m", "pytest"]
    env = {v for f, v in pairs if f == "--env"}
    assert "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1" in env and not any(v.startswith("PYTHONPATH") for v in env)
    # The container ends by itself, also when the client is gone.
    assert "timeout -s KILL 630 " in command[command.index("demo-image:1") + 2]
    # A proxy of the docker client would be handed to the container, with its password.
    assert {"HTTP_PROXY=", "HTTPS_PROXY=", "http_proxy=", "https_proxy="} <= {v for f, v in pairs if f == "--env"}


@pytest.mark.parametrize("image", ["", "-v/:/host", "a b"])
def test_an_image_name_cannot_become_an_option(image):
    with pytest.raises(ValueError):
        ContainerRunner(image)


@pytest.mark.parametrize("user", ["0", "0:0", "root", "10001:0", ""])
def test_root_is_refused(user):
    with pytest.raises(ValueError):
        ContainerRunner("demo-image:1", user=user)


def test_the_result_is_the_exit_code(stage, fake):
    runner = ContainerRunner("demo-image:1", docker=fake)
    assert isinstance(runner, Runner)
    passed = runner.run(stage, ("ok",))
    failed = runner.run(stage, ("fail",))
    assert (passed.exit_code, passed.timed_out) == (0, False)
    assert failed.exit_code == 3 and "from the tests" in failed.output


def test_only_the_end_of_a_long_output_is_kept(stage, fake):
    result = ContainerRunner("demo-image:1", docker=fake).run(stage, ("flood",))
    assert len(result.output) <= MAX_OUTPUT_BYTES and "END" in result.output


def test_a_run_that_takes_too_long_is_killed(stage, fake, tmp_path):
    result = ContainerRunner("demo-image:1", docker=fake, timeout_s=1).run(stage, ("sleep",))
    assert result.timed_out and result.exit_code != 0
    assert "['kill', 'kazimiesh-test-" in (tmp_path / "docker.log").read_text()


def test_a_folder_that_would_change_the_mount_is_refused(tmp_path):
    with pytest.raises(ValueError):
        ContainerRunner("demo-image:1").command(tmp_path / "a,readonly=false", ("x",), "n")


def test_a_container_that_cannot_be_killed_is_removed(stage, fake, tmp_path):
    (tmp_path / "docker.stuck").write_text("")
    result = ContainerRunner("demo-image:1", docker=fake, timeout_s=1).run(stage, ("sleep",))
    assert result.timed_out
    assert "['rm', '-f', 'kazimiesh-test-" in (tmp_path / "docker.log").read_text()


@pytest.mark.parametrize("code", [125, 126, 127])
def test_a_number_that_docker_uses_too_is_passed_on(stage, fake, code):
    """The code under test may end with it, so only the workshop can say what it means."""
    assert ContainerRunner("demo-image:1", docker=fake).run(stage, (str(code),)).exit_code == code
