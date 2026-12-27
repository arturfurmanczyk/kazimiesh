"""The three commands that touch production, over SSH, each with its own key.

What the server promises (one forced command for each key):
- `deploy <commit>` starts exactly this commit and ends with 0 when it runs. For each commit it
  remembers the version that ran before it.
- `deploy <commit>` ends with 75 when it cannot start NOW and has changed NOTHING: the application is
  in the middle of work that must not be cut off, another deploy runs, the backup before the change did
  not succeed. "Nothing" means: the same version runs as before, with the same data and settings, no
  part of this deploy still runs or waits, and the commit is neither remembered nor refused later. It
  is ordered again after some minutes, as often as needed, and with the same key and words.
  Only an answer given before the first change may be 75. From the first change on, and whenever the
  server is not sure, every other number is right: that is a failure, `rollback` follows, and the
  commit never comes back. So does a lost connection, and a refusal that waiting does not cure, such
  as a commit that was refused for good or a change that the server never accepts. After a 75
  `health` is asked; unless it says "ok" with the version from before, it is a failure as well.
  75 means this only for `deploy`. The numbers 0 and 255 (which ssh uses) are never a refusal.
- `rollback <commit>` leaves this commit: it returns to the version that ran before it, also when
  the deploy was cut off halfway. When another version runs it changes nothing and ends with 0.
  So it may be repeated. After it, `deploy` of this commit is refused for good: an order that was
  under way when this service died may arrive late.
- `deploy` and `rollback` wait for each other on the server: a lost connection does not stop them.
- `health` waits until the application has started and prints one line:
  {"status": "ok" or "failing", "version": "<the full commit that runs>"}
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from kazimiesh.core.settings import Source
from kazimiesh.core.types import ConnectorCommand
from kazimiesh.signals.collect import FetchError, fetch, ssh_command

log = logging.getLogger(__name__)

COMMIT = re.compile(r"[0-9a-f]{40}")
_SECONDS = {ConnectorCommand.DEPLOY: 1800, ConnectorCommand.HEALTH: 180, ConnectorCommand.ROLLBACK: 1800}


class ConnectorError(Exception):
    """The command failed or its result is not known; str() is a code and no output."""


class NotNow(Exception):
    """The server put the deploy off and says that it changed nothing. Not a ConnectorError, so that
    it is never taken for a failure, nor a failure for it."""


_NOT_NOW = "exit_75"  # EX_TEMPFAIL of sysexits.h


@dataclass(frozen=True)
class Health:
    ok: bool
    version: str | None  # None: the answer was unclear


class SshConnector:
    def __init__(self, source: Source, keys: Mapping[ConnectorCommand, Path], known_hosts: Path, *,
                 run: Callable[..., str] = fetch) -> None:
        if set(keys) != set(_SECONDS) or len({path.resolve() for path in keys.values()}) != len(keys):
            raise ValueError("deploy, health and rollback need one key each")
        self._commands = {name: ssh_command(source, key, known_hosts) for name, key in keys.items()}
        self._run = run

    def deploy(self, commit: str) -> None:
        try:
            self._call(ConnectorCommand.DEPLOY, commit)
        except ConnectorError as error:
            if str(error) == _NOT_NOW:
                raise NotNow from None
            raise

    def rollback(self, commit: str) -> None:
        self._call(ConnectorCommand.ROLLBACK, commit)

    def health(self) -> Health:
        try:
            return _health(self._call(ConnectorCommand.HEALTH))
        except ConnectorError:
            return Health(False, None)

    def _call(self, name: ConnectorCommand, *commits: str) -> str:
        for commit in commits:
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
                raise ValueError("a full commit id is needed")
        try:
            output = self._run([*self._commands[name], str(name), *commits], timeout_s=_SECONDS[name])
        except FetchError as error:
            log.warning("connector_failed command=%s code=%s", name, error.code)
            raise ConnectorError(error.code) from None
        log.info("connector_done command=%s", name)
        return output


def _health(text: str) -> Health:
    try:
        pairs = json.loads(text, object_pairs_hook=list)
    except (ValueError, RecursionError):
        return Health(False, None)
    # As pairs, so that a repeated key is unclear and not the last one.
    if not isinstance(pairs, list) or len(pairs) != 2 or not all(isinstance(pair, tuple) for pair in pairs):
        return Health(False, None)
    answer = dict(pairs)
    status, version = answer.get("status"), answer.get("version")
    if status not in ("ok", "failing") or not isinstance(version, str) or not COMMIT.fullmatch(version):
        return Health(False, None)
    return Health(status == "ok", version)
