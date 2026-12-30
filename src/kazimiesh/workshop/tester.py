"""`python -m kazimiesh.workshop.tester`: the only process that may start containers.

It has one narrow task: run the tests of a known application on code that the workshop hands over.
It holds no key, no database and no network. Which image runs, and with which command, stands in its
own settings file; a request only names the application and new test files. It uses nothing but
Python's own library, so that its image holds nothing else.

Settings, as JSON: {"my-app": {"image": "my-app-test:1", "command": ["python", ...], "timeout_s": 600,
"checks": [{"command": ["python", "-I", "-m", "ruff", "check"], "files": ["*.py"]}]}}.
Only `image` is required. `timeout_s` is for one run, of the tests or of one check. `memory_mb` (256 to
8192, else 1024), `cpus` (0.5 to 8, else 2) and `work_mb` (64 to 4096, else 512) are the most that one
container may take. `work_mb` is the space for the code and what the tests write; it lies in memory, so
it has to be smaller than `memory_mb`. One container runs at a time.

`checks` are for style, format and types. Each runs in the same kind of container as the tests, with
the changed files whose name fits `files` (every changed file without it) after its command, and fails
with any other number than 0. So a formatter must only check, and a tool must be in the image. Start a
Python tool with -I, so that no file of the application takes its place.

`slow` is for tests that `command` leaves out because they take long: {"commands": [["my-tests", "slow"]],
"timeout_s": 1800}. Each command, at most 5, is a part and runs in a container of its own, the same
kind as the other tests; `timeout_s` is for one part. The parts run one after another up to the first that fails.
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
from fnmatch import fnmatchcase
from pathlib import Path

from kazimiesh.workshop.paths import RepoRules
from kazimiesh.workshop.runner import MAX_OUTPUT_BYTES, ContainerRunner, Runner, RunnerError
from kazimiesh.workshop.spool import MAX_CHECKS, MAX_TIMEOUT_S, read_small

MAX_FILES = 50_000
MAX_CODE_BYTES = 500_000_000
_MAX_REQUEST_BYTES = 20_000
_REQUEST = re.compile(r"[0-9a-f]{32}")
_TEST = re.compile(r"[A-Za-z0-9_.@+()\[\]][A-Za-z0-9_.@+()\[\]/-]{0,199}")
_TICK_S = 0.5
_KEYS = ("image", "command", "timeout_s", "checks", "slow", "memory_mb", "cpus", "work_mb")
_log = logging.getLogger("kazimiesh.tester")


class Refused(Exception):
    """The request is not carried out; str() is a code."""


@dataclass(frozen=True)
class Check:
    command: tuple[str, ...]
    files: tuple[str, ...] = ("*",)  # patterns for the name of a file


@dataclass(frozen=True)
class Slow:
    runner: Runner
    commands: tuple[tuple[str, ...], ...]
    timeout_s: int  # of one command, as the runner has it


@dataclass(frozen=True)
class Tested:
    runner: Runner
    command: tuple[str, ...]
    checks: tuple[Check, ...] = ()
    timeout_s: int = 600  # as the runner has it
    slow: Slow | None = None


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
        refused = app = kind = None
        words: Sequence[str] = ()
        try:
            app, kind, words = self._request(name)
        except Refused as error:
            refused = str(error)
        except Exception as error:
            refused = "tester_failed"
            _log.error("request not read: %s", type(error).__name__)
        self._write(f"{name}.taken", "" if app is None else json.dumps(_told(app, kind)))
        folder = self._private / name
        try:
            if refused:
                raise Refused(refused)
            source = self._requests / name / "src"
            if kind == "command":
                answer = self._run(app.runner, source, folder, words)
                _log.info("tests done: exit %d", answer["exit_code"])
            elif kind == "slow":
                answer = {"checks": self._slow(app.slow, source, folder, words)}
                _log.info("slow tests done: %d parts", len(answer["checks"]))
            else:
                answer = {"checks": [self._check(app, check, source, folder, words) for check in app.checks]}
                _log.info("checks done: %d failed", sum(r["exit_code"] != 0 for r in answer["checks"]))
        except Refused as error:
            answer = {"error": str(error)}
            _log.warning("request refused: %s", error)
        except Exception as error:
            answer = {"error": "tester_failed"}
            _log.error("tests not run: %s", type(error).__name__)
        finally:
            _remove(folder)
        self._write(f"{name}.json", json.dumps(answer))

    def _slow(self, slow: Slow | None, source: Path, folder: Path, parts: Sequence[str]) -> list[dict]:
        answers: list[dict] = []
        commands = () if slow is None else slow.commands
        for command in [commands[int(part)] for part in parts] or commands:
            answer = self._run(slow.runner, source, folder, command)
            answer["output"] = answer["output"][-(MAX_OUTPUT_BYTES // len(commands)):]
            answers.append(answer)
            if answer["exit_code"] != 0 or answer["timed_out"]:
                break
        return answers

    def _run(self, runner: Runner, source: Path, folder: Path, command: Sequence[str]) -> dict:
        """Run one command on a fresh copy of the code."""
        _remove(folder)
        copy_code(source, folder)
        result = runner.run(folder, command)
        return {"exit_code": result.exit_code, "output": result.output, "timed_out": result.timed_out}

    def _check(self, app: Tested, check: Check, source: Path, folder: Path, files: Sequence[str]) -> dict:
        names = [
            # "@" at the start would be read as a file of arguments by some tools.
            f"./{path}" if path.startswith("@") else path for path in files
            if any(fnmatchcase(path.rpartition("/")[2], pattern) for pattern in check.files)
        ]
        if not names:
            return {"exit_code": 0, "output": "", "timed_out": False}
        command = (*check.command, *names)
        answer = self._run(app.runner, source, folder, command)
        head = f"$ {' '.join(command)}"[:500]
        room = MAX_OUTPUT_BYTES // len(app.checks) - len(head) - 1
        answer["output"] = f"{head}\n{answer['output'][-room:]}"
        return answer

    def _request(self, name: str) -> tuple[Tested, str, Sequence[str]]:
        """Give the application, the kind of the request, and the command of the tests, the files to
        check or the parts of the slow tests."""
        try:
            given = json.loads(read_small(self._requests / name / "request.json", _MAX_REQUEST_BYTES) or "")
        except (ValueError, RecursionError, RunnerError):
            raise Refused("bad_request") from None
        kind = next((k for k in ("command", "check", "slow") if isinstance(given, dict) and given.keys() == {"app", k}), None)
        if (kind is None or not isinstance(given["app"], str) or not isinstance(given[kind], list)
                or not all(isinstance(word, str) for word in given[kind])):
            raise Refused("bad_request")
        app = self._apps.get(given["app"])
        if app is None:
            raise Refused("app_unknown")
        words = tuple(given[kind])
        if kind == "check":
            if not all(_TEST.fullmatch(word) for word in words):
                raise Refused("bad_request")
            return app, kind, words
        if kind == "slow":
            parts = 0 if app.slow is None else len(app.slow.commands)
            if words and words not in [(str(part),) for part in range(parts)]:
                raise Refused("bad_request")
            return app, kind, words
        fixed = len(app.command)
        if words[:fixed] != app.command or not all(_TEST.fullmatch(word) for word in words[fixed:]):
            raise Refused("command_differs")
        return app, kind, words

    def _write(self, name: str, text: str) -> None:
        draft = self._results / f"{name}.part"
        draft.write_text(text, encoding="utf-8")
        os.chmod(draft, 0o644)  # the workshop is another user
        os.replace(draft, self._results / name)


def _told(app: Tested, kind: str) -> dict[str, int]:
    """What the workshop has to know to wait long enough, and to ask only for what there is."""
    slow = 0 if app.slow is None else len(app.slow.commands)
    timeout, runs = app.timeout_s, 1
    if kind == "check":
        runs = max(len(app.checks), 1)
    elif kind == "slow" and app.slow is not None:
        timeout, runs = app.slow.timeout_s, slow
    return {"timeout_s": timeout, "runs": runs, "checks": len(app.checks), "slow": slow}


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
        if not isinstance(given, dict) or not {"image"} <= given.keys() <= set(_KEYS):
            raise ValueError(f"an application has image, and may have {', '.join(_KEYS[1:])}")
        command = given.get("command", list(RepoRules().command))
        timeout = given.get("timeout_s", 600)
        if not _words(command):
            raise ValueError("command: expected a list of words")
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_S:
            raise ValueError(f"timeout_s: expected 1 to {MAX_TIMEOUT_S}")
        if not isinstance(given["image"], str):
            raise ValueError("image: expected text")
        apps[app_id] = Tested(ContainerRunner(given["image"], timeout_s=timeout, **_limits(given)), tuple(command),
                              _checks(given.get("checks", [])), timeout, _slow(given))
    return apps


def _limits(given: Mapping[str, object]) -> dict[str, str]:
    """What one container may take, in the words of docker; nothing for what the runner has by itself."""
    limits = {}
    for key, name, least, most in (("memory_mb", "memory", 256, 8192), ("work_mb", "work_size", 64, 4096)):
        if key in given:
            if type(given[key]) is not int or not least <= given[key] <= most:
                raise ValueError(f"{key}: expected a whole number from {least} to {most}")
            limits[name] = f"{given[key]}m"
    if given.get("work_mb", 512) >= given.get("memory_mb", 1024):
        raise ValueError("work_mb: expected less than memory_mb, for it is a part of it")
    if "cpus" in given:
        if type(given["cpus"]) not in (int, float) or not 0.5 <= given["cpus"] <= 8:
            raise ValueError("cpus: expected a number from 0.5 to 8")
        limits["cpus"] = str(given["cpus"])
    return limits


def _checks(given: object) -> tuple[Check, ...]:
    if not isinstance(given, list) or len(given) > MAX_CHECKS:
        raise ValueError(f"checks: expected a list of at most {MAX_CHECKS}")
    checks = []
    for check in given:
        if not isinstance(check, dict) or not {"command"} <= check.keys() <= {"command", "files"}:
            raise ValueError("a check has command, and may have files")
        command, files = check["command"], check.get("files", ["*"])
        if not _words(command) or not _words(files):
            raise ValueError("a check: command and files are lists of words")
        checks.append(Check(tuple(command), tuple(files)))
    return tuple(checks)


def _slow(given: Mapping[str, object]) -> Slow | None:
    if "slow" not in given:
        return None
    slow = given["slow"]
    if not isinstance(slow, dict) or not {"commands"} <= slow.keys() <= {"commands", "timeout_s"}:
        raise ValueError("slow has commands, and may have timeout_s")
    commands, timeout = slow["commands"], slow.get("timeout_s", 1800)
    if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_CHECKS or not all(map(_words, commands)):
        raise ValueError(f"slow: commands is a list of 1 to {MAX_CHECKS} lists of words")
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"slow: timeout_s: expected 1 to {MAX_TIMEOUT_S}")
    runner = ContainerRunner(given["image"], timeout_s=timeout, **_limits(given))
    return Slow(runner, tuple(map(tuple, commands)), timeout)


def _words(given: object) -> bool:
    return isinstance(given, list) and bool(given) and all(isinstance(word, str) and word for word in given)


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
