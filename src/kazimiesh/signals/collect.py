"""Download the export of an application over SSH and store it."""

import json
import os
import signal
import sqlite3
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from kazimiesh.core.contracts import SignalStore
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.export import Export, ExportError, parse_export
from kazimiesh.core.profiles import Profile
from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.growth.observations import MAX_OBSERVATIONS, SqliteObservations, accept

MAX_SIGNALS = 20_000  # rows of one export that are stored and ranked
# Refusals of an observation that take nothing away from the days of the export.
_NOTHING_LOST = ("duplicate", "outside_period")
# A line whose kind is not known may have been an observation.
_UNKNOWN_LINE = ("not_json", "line_too_long", "unknown_kind")


class FetchError(Exception):
    """The download failed; str() is the code and nothing the program wrote."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class CollectResult:
    error: str | None  # a code; None when the export was saved
    row_count: int = 0
    rejected: int = 0


def ssh_command(source: Source | None, key_file: Path, known_hosts: Path) -> list[str]:
    """The command that prints the export: the key on the server allows nothing else."""
    if source is None:
        raise ValueError("this application is not read over ssh")
    for name in (source.host, source.user):
        if name.startswith("-"):
            raise ValueError("a host or user cannot start with -")
    return [*ssh_options(key_file, known_hosts), "-p", str(source.port), "--", f"{source.user}@{source.host}"]


def ssh_options(key_file: Path, known_hosts: Path) -> list[str]:
    """ssh with this one key, and only to hosts that are known."""
    return [
        "ssh", "-T",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", f'UserKnownHostsFile="{_ssh_path(known_hosts)}"',
        "-o", "ConnectTimeout=20",
        "-i", _ssh_path(key_file),
    ]


def _ssh_path(path: Path) -> str:
    # ssh expands "%x" and "${NAME}" in these paths.
    text = path.as_posix()
    if '"' in text or "${" in text:
        raise ValueError("this path cannot be used with ssh")
    return text.replace("%", "%%")


def fetch(command: list[str], *, timeout_s: int = 300, max_bytes: int = 50_000_000) -> str:
    """Run the command and return its output, stopping it at either limit."""
    deadline = time.monotonic() + timeout_s
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,  # so that its own children can be stopped with it
        )
    except OSError:
        raise FetchError("not_started") from None

    chunks: list[bytes] = []
    too_large = threading.Event()

    def read() -> None:
        size = 0
        while chunk := process.stdout.read(65536):
            size += len(chunk)
            if size > max_bytes:
                too_large.set()
                _stop(process)
                return
            chunks.append(chunk)

    # A thread, because a read from a pipe cannot be given a time limit everywhere.
    reader = threading.Thread(target=read, daemon=True)
    try:
        reader.start()
        reader.join(max(0, deadline - time.monotonic()))
        if reader.is_alive():
            raise FetchError("timeout")
        if too_large.is_set():
            raise FetchError("too_large")
        try:
            status = process.wait(max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise FetchError("timeout") from None
    finally:
        if process.poll() is None or reader.is_alive():
            _stop(process)
        process.wait()
        reader.join(5)
        if not reader.is_alive():
            process.stdout.close()

    if status:
        raise FetchError(f"exit_{status}")
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        # "from None": the exception would keep the downloaded bytes.
        raise FetchError("not_utf8") from None


def _stop(process: subprocess.Popen) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    else:
        process.kill()


def collect(
    conn: sqlite3.Connection,
    app: AppSettings,
    store: SignalStore,
    fetch: Callable[[], str],
    now: datetime,
    *,
    clock: Callable[[], datetime] | None = None,
    profile: Profile | None = None,
) -> CollectResult:
    """Download and store one export. A failure is recorded too."""
    try:
        export = parse_export(fetch())
    except FetchError as error:
        return _failed(conn, app, now, error.code)
    except ExportError as error:
        return _failed(conn, app, now, str(error))
    # Ranking goes through every row for every possible problem.
    if len(export.rows) > MAX_SIGNALS:
        return _failed(conn, app, now, "too_many_signals")
    if export.header.service_name != app.id:
        return _failed(conn, app, now, "wrong_application")
    # Only full past days: a day ahead would move the window of the queue past every real day.
    # Against the time after the fetch: it may have begun before midnight and ended after it.
    fetched = now if clock is None else clock()
    if export.header.last_day >= fetched.astimezone(UTC).date():
        return _failed(conn, app, now, "future_period")
    # A broken export would replace good days with quiet ones. One without any row is quiet.
    # Version 2 may hold observations alone, and one bad one among them breaks nothing.
    if export.rejected and not export.rows and not (
            export.observations and all(rejected.observation for rejected in export.rejected)):
        reasons = Counter(rejected.reason for rejected in export.rejected)
        return _failed(conn, app, now, "all_rows_rejected", reasons)
    with transaction(conn):
        store.save(app.id, export, now)
        if export.observes:
            _observe(conn, app.id, export, profile)
    return CollectResult(None, len(export.rows), len(export.rejected))


def _observe(conn: sqlite3.Connection, app_id: str, export: Export, profile: Profile | None) -> None:
    """Keep the observations, and write what was refused to the fetch that was just saved."""
    lost = [rejected.reason for rejected in export.rejected
            if rejected.observation or rejected.reason in _UNKNOWN_LINE]
    refused = Counter(lost)
    if len(export.observations) > MAX_OBSERVATIONS:
        kept = []
        refused["too_many_observations"] += len(export.observations)
    else:
        kept, unknown = accept(app_id, profile, export.observations)
        refused += unknown
    # What a broken row was about is unknown, and days saved without it would read as days
    # without use. The same when no name was known. The stored days stay as they were.
    broken = any(reason not in _NOTHING_LOST for reason in lost)
    # Checks are not kept by anyone yet, so they say nothing against the counts of the same days.
    if profile is not None and not broken and (kept or not refused.keys() - {"not_kept_yet"}):
        header = export.header
        SqliteObservations(conn).save(app_id, "app", header.first_day, header.last_day, kept)
    if refused:
        conn.execute(
            "UPDATE fetches SET observations_refused = ? WHERE id = (SELECT max(id) FROM fetches WHERE app_id = ?)",
            (json.dumps(refused, sort_keys=True), app_id),
        )


def _failed(
    conn: sqlite3.Connection, app: AppSettings, now: datetime, code: str, reasons: Counter | None = None
) -> CollectResult:
    """Record the failure; `reasons` counts the reason codes of rejected rows."""
    with transaction(conn):
        conn.execute(
            "INSERT INTO fetches (app_id, fetched_at, row_count, rejected, error) VALUES (?, ?, 0, ?, ?)",
            (app.id, utc_text(now), json.dumps(reasons, sort_keys=True) if reasons else "[]", code),
        )
    return CollectResult(code, rejected=reasons.total() if reasons else 0)
