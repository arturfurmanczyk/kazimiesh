"""How the workshop hands code to the tester: through two folders and nothing else.

`requests` is written only by the workshop, `results` only by the tester, so neither needs any right
on the files of the other. A request is a folder with a random name:

    requests/<id>/src/           the code
    requests/<id>/request.json   {"app": ..., "command": [...]}, {"app": ..., "check": [files]} or
                                 {"app": ..., "slow": [numbers of parts, as text; none: all]},
                                 put in place last
    results/<id>.taken           the tester has begun; {"timeout_s": ..., "runs": ..., "checks": ...,
                                 "slow": ...}
    results/<id>.json            {"exit_code": ..., "output": ..., "timed_out": ...}, or
                                 {"checks": [such results]} for the other two, or {"error": code}

The limits of time of an application, its checks and its slow tests stand only in the settings of the
tester, which tells them in `.taken`, so that the workshop waits as long as is needed.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from kazimiesh.workshop.runner import MAX_OUTPUT_BYTES, RunnerError, RunResult

MAX_RESULT_BYTES = 8 * MAX_OUTPUT_BYTES  # as JSON writes them
MAX_TIMEOUT_S = 3600  # of one run
MAX_CHECKS = 5  # also of the parts of the slow tests
_GRACE_S = 100  # of the tester beside the runs: to copy the code and to end a container
_ERRORS = ("app_unknown", "command_differs", "bad_request", "code_too_large", "tester_failed")


class SpoolRunner:
    """Implements `Runner` for one application by asking the tester."""

    def __init__(
        self, spool: Path, app_id: str, *, timeout_s: float = 700, take_s: float = 60, tick_s: float = 0.5,
        clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """`take_s` is how long the tester may need to begin. `timeout_s` is how long it may need to
        answer after that, when it does not say itself."""
        self._requests = Path(spool) / "requests"
        self._results = Path(spool) / "results"
        self._app_id = app_id
        self._timeout_s = timeout_s
        self._take_s = take_s
        self._tick_s = tick_s
        self._clock = clock
        self._sleep = sleep
        # How many the application has of each, once the tester told.
        self._checks: int | None = None
        self._slow: int | None = None

    def run(self, folder: Path, command: Sequence[str]) -> RunResult:
        return self._ask(folder, {"command": list(command)})

    def check(self, folder: Path, files: Sequence[str]) -> tuple[RunResult, ...]:
        """Run the application's checks on `files`; a result for each, none when it has no checks."""
        if self._checks == 0:
            return ()
        return self._ask(folder, {"check": list(files)})

    def slow(self, folder: Path, part: int | None = None) -> tuple[RunResult, ...]:
        """Run the slow tests, or one part of them. Give a result for each part up to the first that
        fails, none when the application has no slow tests."""
        if self._slow == 0:
            return ()
        results = self._ask(folder, {"slow": [] if part is None else [str(part)]})
        # A part that is missing did not pass.
        if all(r.exit_code == 0 and not r.timed_out for r in results) and len(results) != (self._slow if part is None else 1):
            raise RunnerError("tester_failed")
        return results

    def _ask(self, folder: Path, what: dict):
        name = uuid.uuid4().hex
        request = self._requests / name
        try:
            try:
                request.mkdir()
                os.chmod(request, 0o755)  # the tester is another user
                shutil.copytree(folder, request / "src", symlinks=True)
                draft = request / "request.part"
                draft.write_text(json.dumps({"app": self._app_id, **what}), encoding="utf-8")
                os.chmod(draft, 0o644)
                os.replace(draft, request / "request.json")
            except OSError:
                raise RunnerError("tester_unavailable") from None
            return self._wait(name, "command" not in what)
        finally:
            shutil.rmtree(request, ignore_errors=True)  # which also tells the tester that it is over

    def _wait(self, name: str, several: bool):
        asked = self._clock()
        taken: float | None = None
        limit: float | None = None  # as the tester told it
        while True:
            # Read first: the tester takes a request before it answers.
            if limit is None:
                limit = self._told(name)
            result = self._read(name, several)
            if result is not None:
                return result
            now = self._clock()
            if taken is None and (self._results / f"{name}.taken").exists():
                taken = now
            most = self._take_s if taken is None else (limit or self._timeout_s)
            if now - (asked if taken is None else taken) > most:
                raise RunnerError("tester_unavailable")
            self._sleep(self._tick_s)

    def _told(self, name: str) -> float | None:
        """Read what the tester wrote when it began: how long to wait, and what else the application has."""
        text = read_small(self._results / f"{name}.taken", 1000)
        if text is None:
            return None
        try:
            given = json.loads(text or "{}")
        except (ValueError, RecursionError):
            return None  # just being written
        if not isinstance(given, dict):
            return None
        checks = given.get("checks", 0)
        if type(checks) is int and 0 <= checks <= MAX_CHECKS:
            self._checks = checks
        slow = given.get("slow", 0)
        if type(slow) is int and 0 <= slow <= MAX_CHECKS:
            self._slow = slow
        timeout, runs = given.get("timeout_s"), given.get("runs")
        if type(timeout) is int and type(runs) is int and 1 <= timeout <= MAX_TIMEOUT_S and 1 <= runs <= MAX_CHECKS:
            return timeout * runs + _GRACE_S
        return None

    def _read(self, name: str, several: bool):
        text = read_small(self._results / f"{name}.json", MAX_RESULT_BYTES)
        if text is None:
            return None
        try:
            given = json.loads(text)
        except (ValueError, RecursionError):
            raise RunnerError("tester_failed") from None
        if isinstance(given, dict) and given.get("error") in _ERRORS:
            raise RunnerError(given["error"])
        if not several:
            return _result(given)
        if (not isinstance(given, dict) or given.keys() != {"checks"} or not isinstance(given["checks"], list)
                or len(given["checks"]) > MAX_CHECKS):
            raise RunnerError("tester_failed")
        return tuple(map(_result, given["checks"]))


def _result(given: object) -> RunResult:
    if (not isinstance(given, dict) or given.keys() != {"exit_code", "output", "timed_out"}
            or type(given["exit_code"]) is not int or not isinstance(given["output"], str)
            or type(given["timed_out"]) is not bool):
        raise RunnerError("tester_failed")
    return RunResult(given["exit_code"], given["output"][-MAX_OUTPUT_BYTES:], given["timed_out"])


def clear(spool: Path) -> None:
    """Remove the requests of a workshop that died. Only one workshop works at a time."""
    try:
        old = list((Path(spool) / "requests").iterdir())
    except OSError:
        return
    for folder in old:
        shutil.rmtree(folder, ignore_errors=True)


def read_small(path: Path, most_bytes: int) -> str | None:
    """Read a file that another user wrote: no link, no pipe, not without end. None: not there."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError:
        raise RunnerError("tester_failed") from None
    with os.fdopen(handle, "rb") as file:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise RunnerError("tester_failed")
        data = file.read(most_bytes + 1)
    if len(data) > most_bytes:
        raise RunnerError("tester_failed")
    return data.decode("utf-8", "replace")
