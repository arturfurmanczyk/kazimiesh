"""`python -m kazimiesh.workshop.tester`: the only process that may start containers.

It has one narrow task: run the tests of a known application on code that the workshop hands over.
It holds no key, no database and no network. Which image runs, and with which command, stands in its
own settings file; a request only names the application and new test files. It uses nothing but
Python's own library, so that its image holds nothing else.

Settings, as JSON: {"my-app": {"image": "my-app-test:1", "command": ["python", ...], "timeout_s": 600}}.
`command` and `timeout_s` may be left out.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import stat
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from kazimiesh.workshop.paths import RepoRules
from kazimiesh.workshop.runner import ContainerRunner, Runner, RunnerError
from kazimiesh.workshop.spool import read_small

MAX_FILES = 50_000
MAX_CODE_BYTES = 500_000_000
MAX_TIMEOUT_S = 600  # the workshop waits a little longer than this
_MAX_REQUEST_BYTES = 20_000
_REQUEST = re.compile(r"[0-9a-f]{32}")
_TEST = re.compile(r"[A-Za-z0-9_.@+()\[\]][A-Za-z0-9_.@+()\[\]/-]{0,199}")
_TICK_S = 0.5
_log = logging.getLogger("kazimiesh.tester")


class Refused(Exception):
    """The request is not carried out; str() is a code."""


@dataclass(frozen=True)
class Tested:
    runner: Runner
    command: tuple[str, ...]


class Tester:
    def __init__(self, spool: Path, private: Path, apps: Mapping[str, Tested]) -> None:
        """`private` is written only here: what is mounted into a container cannot be exchanged."""
        self._requests = Path(spool) / "requests"
        self._results = Path(spool) / "results"
        self._private = Path(private)
        self._apps = apps

    def start(self) -> None:
        """Forget what an earlier process began; a request that still waits is done again."""
        for old in self._private.iterdir():
            _remove(old)
        for old in self._results.iterdir():
            _remove(old)

    def tick(self) -> None:
        """Do every waiting request and remove the results nobody waits for."""
        waiting = {entry.name for entry in os.scandir(self._requests) if _REQUEST.fullmatch(entry.name)}
        for old in list(self._results.iterdir()):
            if old.name.partition(".")[0] not in waiting:
                _remove(old)
        for name in sorted(waiting):
            if not (self._results / f"{name}.taken").exists() and self._ready(name):
                self._do(name)

    def _ready(self, name: str) -> bool:
        return os.path.lexists(self._requests / name / "request.json")

    def _do(self, name: str) -> None:
        self._write(f"{name}.taken", "")
        folder = self._private / name
        try:
            app, command = self._request(name)
            copy_code(self._requests / name / "src", folder)
            result = app.runner.run(folder, command)
            answer = {"exit_code": result.exit_code, "output": result.output, "timed_out": result.timed_out}
            _log.info("tests done: exit %d", result.exit_code)
        except Refused as error:
            answer = {"error": str(error)}
            _log.warning("request refused: %s", error)
        except Exception as error:
            answer = {"error": "tester_failed"}
            _log.error("tests not run: %s", type(error).__name__)
        finally:
            _remove(folder)
        self._write(f"{name}.json", json.dumps(answer))

    def _request(self, name: str) -> tuple[Tested, Sequence[str]]:
        try:
            given = json.loads(read_small(self._requests / name / "request.json", _MAX_REQUEST_BYTES) or "")
        except (ValueError, RecursionError, RunnerError):
            raise Refused("bad_request") from None
        if (not isinstance(given, dict) or given.keys() != {"app", "command"} or not isinstance(given["app"], str)
                or not isinstance(given["command"], list) or not all(isinstance(w, str) for w in given["command"])):
            raise Refused("bad_request")
        app = self._apps.get(given["app"])
        if app is None:
            raise Refused("app_unknown")
        command = tuple(given["command"])
        fixed = len(app.command)
        if command[:fixed] != app.command or not all(_TEST.fullmatch(word) for word in command[fixed:]):
            raise Refused("command_differs")
        return app, command

    def _write(self, name: str, text: str) -> None:
        draft = self._results / f"{name}.part"
        draft.write_text(text, encoding="utf-8")
        os.chmod(draft, 0o644)  # the workshop is another user
        os.replace(draft, self._results / name)


def copy_code(source: Path, target: Path) -> None:
    """Copy files and links, never what a link points to, and refuse anything else or too much."""
    left_files, left_bytes = MAX_FILES, MAX_CODE_BYTES

    def copy(source: str, target: str) -> None:
        nonlocal left_files, left_bytes
        os.mkdir(target, 0o755)
        os.chmod(target, 0o755)  # whatever the umask is: the tests run as another user
        with os.scandir(source) as entries:
            for entry in entries:
                left_files -= 1
                if left_files < 0:
                    raise Refused("code_too_large")
                there = os.path.join(target, entry.name)
                if entry.is_symlink():
                    os.symlink(os.readlink(entry.path), there)
                elif entry.is_dir(follow_symlinks=False):
                    copy(entry.path, there)
                else:
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(entry.path, flags | getattr(os, "O_BINARY", 0)), "rb") as file:
                        found = os.fstat(file.fileno())
                        if not stat.S_ISREG(found.st_mode):
                            raise Refused("bad_request")
                        with open(there, "xb") as out:
                            while chunk := file.read(1 << 20):
                                left_bytes -= len(chunk)
                                if left_bytes < 0:
                                    raise Refused("code_too_large")
                                out.write(chunk)
                    os.chmod(there, 0o755 if found.st_mode & 0o100 else 0o644)

    try:
        if os.path.islink(source):
            raise Refused("bad_request")
        copy(str(source), str(target))
    except (OSError, RecursionError):
        raise Refused("bad_request") from None


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def load(text: str) -> dict[str, Tested]:
    """Read the settings, or raise ValueError with a message that quotes nothing."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("not valid JSON") from None
    if not isinstance(data, dict) or not data:
        raise ValueError("expected one entry for each application")
    apps = {}
    for app_id, given in data.items():
        if not isinstance(given, dict) or not {"image"} <= given.keys() <= {"image", "command", "timeout_s"}:
            raise ValueError("an application has image, and may have command and timeout_s")
        command = given.get("command", list(RepoRules().command))
        timeout = given.get("timeout_s", 600)
        if not isinstance(command, list) or not command or not all(isinstance(w, str) and w for w in command):
            raise ValueError("command: expected a list of words")
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_S:
            raise ValueError(f"timeout_s: expected 1 to {MAX_TIMEOUT_S}")
        if not isinstance(given["image"], str):
            raise ValueError("image: expected text")
        apps[app_id] = Tested(ContainerRunner(given["image"], timeout_s=timeout), tuple(command))
    return apps


def main(env: Mapping[str, str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    spool = Path(env.get("KAZIMIESH_SPOOL_DIR") or "/spool")
    try:
        private = Path(env["KAZIMIESH_TESTER_DIR"])
        apps = load(Path(env.get("KAZIMIESH_TESTER_SETTINGS") or "/config/tester.json").read_text(encoding="utf-8"))
        tester = Tester(spool, private, apps)
        tester.start()
    except KeyError:
        print("error: KAZIMIESH_TESTER_DIR is not set", file=sys.stderr)
        return 2
    except (OSError, UnicodeDecodeError):
        print("error: the settings of the tester or one of its folders cannot be used", file=sys.stderr)
        return 2
    except ValueError as error:
        print(f"error: KAZIMIESH_TESTER_SETTINGS: {error}", file=sys.stderr)
        return 2
    stopping = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda signum, frame: stopping.set())
    _log.info("ready for %d applications", len(apps))
    while not stopping.wait(_TICK_S):
        try:
            tester.tick()
        except OSError as error:
            _log.error("folders not readable: %s", type(error).__name__)
            stopping.wait(10)
    return 0


if __name__ == "__main__":
    sys.exit(main(os.environ))
