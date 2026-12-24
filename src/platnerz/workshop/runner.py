"""Runs the tests of code that a model wrote, which is code nobody has read.

The container has no network, no secrets, no Docker socket and nothing of the host but a read-only
export of the code, which it copies into memory and works on there. Only the exit code is a result.
"""

import os
import re
import subprocess
import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

MAX_OUTPUT_BYTES = 20_000
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*")
_USER = re.compile(r"[1-9][0-9]*:[1-9][0-9]*")
# What the docker client itself may need. None of it is passed into the container.
_CLIENT_ENV = ("PATH", "PATHEXT", "SYSTEMROOT", "HOME", "USERPROFILE", "DOCKER_HOST", "DOCKER_CONTEXT",
               "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "XDG_RUNTIME_DIR")
_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY")
# The limit inside holds also when the client, or this process, is gone.
_SCRIPT = 'cp -R /src/. /work/ && exec timeout -s KILL {seconds} "$@"'
_GRACE_S = 30


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    output: str  # the end of it; written by the code under test, so only data
    timed_out: bool = False


class RunnerError(RuntimeError):
    """The tests could not be run at all; str() is a reason code."""


@runtime_checkable
class Runner(Protocol):
    def run(self, folder: Path, command: Sequence[str]) -> RunResult:
        """Run `command` on a copy of `folder`, which is not changed."""
        ...


class ContainerRunner:
    """The image must have the application's test tools, sh, cp and timeout."""

    def __init__(
        self, image: str, *, timeout_s: float = 600, memory: str = "1g", cpus: str = "2", pids: int = 256,
        work_size: str = "512m", user: str = "10001:10001", docker: Sequence[str] = ("docker",),
    ):
        if not _IMAGE.fullmatch(image):
            raise ValueError("not an image name")
        if not _USER.fullmatch(user):
            raise ValueError("the tests run as a numbered user and group other than root")
        self._image = image
        self._timeout = timeout_s
        self._memory = memory
        self._cpus = cpus
        self._pids = pids
        self._work_size = work_size
        self._user = user
        self._docker = tuple(docker)

    def command(self, folder: Path, command: Sequence[str], name: str) -> list[str]:
        source = str(Path(folder).resolve())
        if "," in source or '"' in source:
            raise ValueError("this folder cannot be mounted")
        # Without autoload an installed package cannot become a plugin by a file in the code.
        env = ["HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1"]
        env += [f"{proxy}=" for upper in _PROXIES for proxy in (upper, upper.lower())]
        options = [
            "run", "--rm", "--name", name, "--pull", "never", "--init", "--log-driver", "none",
            "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--user", self._user,
            "--pids-limit", str(self._pids), "--memory", self._memory, "--memory-swap", self._memory,
            "--cpus", self._cpus, "--ulimit", "nofile=4096:4096",
            "--tmpfs", f"/work:rw,exec,nosuid,nodev,mode=1777,size={self._work_size}",
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
            "--mount", f"type=bind,source={source},target=/src,readonly",
            "--workdir", "/work",
        ]
        for value in env:
            options += ["--env", value]
        script = _SCRIPT.format(seconds=int(self._timeout) + _GRACE_S)
        return [*self._docker, *options, "--entrypoint", "sh", self._image, "-c", script, "sh", *command]

    def run(self, folder: Path, command: Sequence[str]) -> RunResult:
        name = f"platnerz-test-{uuid.uuid4().hex}"
        env = {key: value for key, value in os.environ.items() if key.upper() in _CLIENT_ENV}
        tail = bytearray()
        process = subprocess.Popen(
            self.command(folder, command, name), env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )

        def read() -> None:
            # Never more than the end of it in memory, however much the code prints.
            while chunk := process.stdout.read1(65536):
                tail.extend(chunk)
                del tail[:-MAX_OUTPUT_BYTES]

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        timed_out = False
        try:
            process.wait(self._timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            if process.poll() is None:
                # The client's end does not end the container.
                self._end(name, env)
                process.kill()
                process.wait()
        reader.join(10)
        process.stdout.close()
        text = bytes(tail).decode("utf-8", "replace")[-MAX_OUTPUT_BYTES:]
        # Docker's own numbers: the engine, the image or the command is at fault, not the tests.
        if not timed_out and process.returncode in (125, 126, 127):
            raise RunnerError("tester_failed")
        return RunResult(process.returncode, text, timed_out)

    def _end(self, name: str, env: dict) -> None:
        for arguments in (("kill", name), ("rm", "-f", name)):
            try:
                done = subprocess.run([*self._docker, *arguments], env=env, capture_output=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if done.returncode == 0:
                return
