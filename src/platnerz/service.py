"""The running service: configuration, one run at a time, the schedule, the panel and backups.

Everything comes from environment variables and files. Secrets are read only from the files
named by `PLATNERZ_*_FILE` variables; no message ever repeats what is in them.
"""

import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

import anthropic
import httpx
import uvicorn

from platnerz.cards.store import SqliteCards, load_problem
from platnerz.core.db import (
    SCHEMA_VERSION,
    DatabaseError,
    connect,
    read_utc,
    transaction,
    utc_text,
)
from platnerz.core.settings import Settings, SettingsError, load_settings
from platnerz.core.words import LANGUAGES
from platnerz.diagnosis.model import ClaudeModel, UnknownModel
from platnerz.nightly import night, week
from platnerz.notify.telegram import Telegram
from platnerz.signals.collect import fetch, ssh_command
from platnerz.signals.queue import SqliteQueue
from platnerz.web.app import WebConfig, create_app

_log = logging.getLogger(__name__)

JOBS = ("night", "week")  # in the order in which they run when both are due
OK, FAILED, WRONG_CONFIGURATION, BUSY = 0, 1, 2, 3

_TICK_S = 30
_AFTER_FAILURE = timedelta(hours=1)
MOST_TRIES = 24  # of one job for one slot
_STOP_WAIT_S = 45  # less than the stop_grace_period of compose.yaml


class ConfigError(Exception):
    """The service cannot start; the message names the variable and never a value."""


class Busy(Exception):
    """Another run holds the database."""


@dataclass(frozen=True)
class Config:
    settings: Settings
    database: Path


def database_path(env: Mapping[str, str]) -> Path:
    return Path(env.get("PLATNERZ_DATABASE") or "/data/platnerz.db")


def load_config(env: Mapping[str, str]) -> Config:
    """Read the settings file and make the code paths absolute."""
    path = Path(env.get("PLATNERZ_SETTINGS") or "/config/settings.yaml").absolute()
    try:
        settings = load_settings(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        raise ConfigError("PLATNERZ_SETTINGS: the settings file cannot be read") from None
    apps = tuple(
        replace(app, code_path=str(path.parent / app.code_path)) for app in settings.apps
    )
    return Config(replace(settings, apps=apps, language=language(env)), database_path(env))


def language(env: Mapping[str, str]) -> str:
    """The owner's language: of new cards and of the Telegram message."""
    value = env.get("PLATNERZ_LANGUAGE") or "en"
    if value not in LANGUAGES:
        raise ConfigError("PLATNERZ_LANGUAGE: expected en or pl")
    return value


def secret(env: Mapping[str, str], name: str) -> str:
    """Read the file named by PLATNERZ_<name>_FILE."""
    variable = f"PLATNERZ_{name}_FILE"
    if not env.get(variable):
        raise ConfigError(f"{variable} is not set")
    try:
        value = Path(env[variable]).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise ConfigError(f"{variable}: the file cannot be read") from None
    if not value:
        raise ConfigError(f"{variable}: the file is empty")
    return value


def public_url(env: Mapping[str, str]) -> str:
    """The address the owner opens. Plain http only on the own computer."""
    address = env.get("PLATNERZ_PUBLIC_URL", "")
    parts = urlsplit(address)
    if parts.scheme == "https" and parts.hostname:
        return address
    if parts.scheme == "http" and parts.hostname == "localhost":
        return address
    raise ConfigError("PLATNERZ_PUBLIC_URL: expected an https address, or http://localhost")


def notifier(env: Mapping[str, str]) -> Telegram | None:
    """Telegram, or None when it is not set up. An empty token file means not set up."""
    path = env.get("PLATNERZ_TELEGRAM_TOKEN_FILE")
    chat = env.get("PLATNERZ_TELEGRAM_CHAT_ID", "").strip()
    try:
        empty = bool(path) and not Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        empty = False  # secret() says what is wrong
    if (not path or empty) and not chat:
        return None
    if not path or empty or not chat:
        raise ConfigError("Telegram needs both PLATNERZ_TELEGRAM_TOKEN_FILE and PLATNERZ_TELEGRAM_CHAT_ID")
    chosen = language(env)
    try:
        return Telegram(secret(env, "TELEGRAM_TOKEN"), chat, httpx.Client(), language=chosen)
    except ValueError:
        raise ConfigError("PLATNERZ_TELEGRAM_TOKEN_FILE: this is not a Telegram token") from None


@contextmanager
def ssh_files(env: Mapping[str, str]) -> Iterator[tuple[Path, Path]]:
    """Give the key and known_hosts. The key is copied so that only this user may read it:
    ssh refuses other keys, and a mounted secret keeps the rights it has on the host."""
    key = secret(env, "SSH_KEY")
    secret(env, "KNOWN_HOSTS")
    with tempfile.TemporaryDirectory(prefix="platnerz-") as folder:
        copy = Path(folder) / "key"
        with os.fdopen(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                       encoding="utf-8", newline="\n") as file:
            file.write(key.replace("\r\n", "\n") + "\n")  # ssh needs the last line end
        yield copy, Path(env["PLATNERZ_KNOWN_HOSTS_FILE"]).absolute()


def run_lock(database: Path):
    """Let one run at a time work on a database."""
    return _lock(f"{database}.lock")


def serving_lock(database: Path):
    """Held by the service as long as it runs."""
    return _lock(f"{database}.serving")


@contextmanager
def _lock(path: str) -> Iterator[None]:
    """Hold a file, or raise Busy. The system frees it when the process ends, however it ends."""
    import fcntl  # the service runs on Linux; other commands work everywhere

    # A file of its own: locking the database file itself would disturb the locks of SQLite.
    handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy from None
        yield
    finally:
        os.close(handle)


class Interrupted(SystemExit):
    """The process was asked to stop. A SystemExit, so that no part takes it for a failure,
    and so that the budget books a model call that is under way before the process ends."""


def stop_on_signals() -> None:
    """Turn the first SIGTERM or Ctrl+C into Interrupted; a second must not cut off the booking."""
    asked = []

    def handle(signum: int, frame: object) -> None:
        if not asked:
            asked.append(signum)
            raise Interrupted(OK)

    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)


def run_job(job: str, env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Run `night` or `week` once, under the lock, and write down that it ran."""
    config = load_config(env)
    telegram = notifier(env)
    address = public_url(env) if telegram else ""
    if job == "week":
        key = secret(env, "MODEL_KEY")
        try:
            model = ClaudeModel(config.settings.model, anthropic.Anthropic(api_key=key))
        except UnknownModel:
            raise ConfigError("model: this model has no known price") from None
    with ssh_files(env) if job == "night" else nullcontext() as files:
        try:
            with run_lock(config.database):
                conn = connect(config.database)
                try:
                    started = _start(conn, job, clock())
                    failure = None
                    try:
                        if job == "night":
                            night(config.settings, conn, _fetcher(*files), clock(),
                                  notifier=telegram, panel_url=address, clock=clock)
                        else:
                            failure = week(config.settings, conn, model, clock(),
                                           notifier=telegram, panel_url=address).failure
                    except Interrupted:
                        _forget(conn, started)  # cut short: it is made up after the next start
                        raise
                    _finish(conn, started, clock(), failure)
                    if failure:
                        _report(conn, job, config.settings, clock(), failure)
                        return FAILED
                finally:
                    conn.close()
        except Busy:
            _log.warning("%s not started: another run is working", job)
            return BUSY
        except Interrupted:
            _log.warning("%s stopped", job)
    return OK


def _fetcher(key: Path, known_hosts: Path):
    return lambda app: lambda: fetch(ssh_command(app.source, key, known_hosts))


def _start(conn: sqlite3.Connection, job: str, now: datetime) -> int:
    with transaction(conn):
        return conn.execute(
            "INSERT INTO runs (job, started_at) VALUES (?, ?)", (job, utc_text(now))
        ).lastrowid


def _finish(conn: sqlite3.Connection, run_id: int, now: datetime, failure: str | None = None) -> None:
    with transaction(conn):
        conn.execute(
            "UPDATE runs SET finished_at = ?, failure = ? WHERE id = ?", (utc_text(now), failure, run_id)
        )


def _report(conn: sqlite3.Connection, job: str, settings: Settings, now: datetime, failure: str) -> None:
    if len(_tries(conn, job, settings, now)) < MOST_TRIES:
        _log.warning("%s not done: %s; tried again in an hour", job, failure)
    else:
        _log.error("%s not done: %s; given up until the next time after %d tries", job, failure, MOST_TRIES)


def _forget(conn: sqlite3.Connection, run_id: int) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))


def latest_slot(job: str, settings: Settings, now: datetime) -> datetime:
    """The last time, not after `now`, at which the job was to start."""
    now = now.astimezone(UTC)
    hour = settings.night_at if job == "night" else settings.diagnosis_at
    slot = datetime.combine(now.date(), hour, UTC)
    step = timedelta(days=1)
    if job == "week":
        step = timedelta(days=7)
        slot -= timedelta(days=(now.weekday() - settings.diagnosis_day) % 7)
    return slot if slot <= now else slot - step


def _tries(conn: sqlite3.Connection, job: str, settings: Settings, now: datetime) -> list[sqlite3.Row]:
    """The runs for the last slot, the newest first."""
    return conn.execute(
        "SELECT started_at, finished_at, failure FROM runs"
        " WHERE job = ? AND started_at >= ? AND started_at <= ? ORDER BY started_at DESC",
        (job, utc_text(latest_slot(job, settings, now)), utc_text(now)),
    ).fetchall()


def is_due(conn: sqlite3.Connection, job: str, settings: Settings, now: datetime) -> bool:
    """Whether the job is not done for its last slot. However many slots were missed, one run makes
    them up. A run that was killed or could not do its work is tried again after an hour."""
    tries = _tries(conn, job, settings, now)
    if not tries:
        return True
    if any(run["finished_at"] and not run["failure"] for run in tries) or len(tries) >= MOST_TRIES:
        return False
    return now - read_utc(tries[0]["started_at"]) >= _AFTER_FAILURE


class Scheduler:
    """Starts each due job as a process of its own, so that the panel keeps answering and
    the job runs in a main thread, where it can be interrupted."""

    def __init__(
        self,
        config: Config,
        command: Callable[[str], list[str]],
        clock: Callable[[], datetime],
        *,
        tick_s: float = _TICK_S,
    ) -> None:
        self._config = config
        self._command = command
        self._clock = clock
        self._tick_s = tick_s
        self._stopping = threading.Event()
        self._child: subprocess.Popen | None = None
        self._paused: dict[str, datetime] = {}
        self._thread = threading.Thread(target=self._loop, name="schedule", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        """Start nothing more and pass the request to stop on to the running job."""
        self._stopping.set()
        child = self._child
        if child is not None and child.poll() is None:
            child.terminate()

    def join(self) -> None:
        self._thread.join(_STOP_WAIT_S)
        child = self._child
        if child is not None and child.poll() is None:
            child.kill()

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                self.run_due()
            except Exception as error:
                _log.error("schedule failed: %s", type(error).__name__)
            self._stopping.wait(self._tick_s)

    def run_due(self) -> None:
        for job in JOBS:
            now = self._clock()
            if self._stopping.is_set() or now < self._paused.get(job, now):
                continue
            conn = connect(self._config.database)
            try:
                due = is_due(conn, job, self._config.settings, now)
            finally:
                conn.close()
            if not due:
                continue
            _log.info("%s starts", job)
            self._child = subprocess.Popen(self._command(job))
            if self._stopping.is_set():
                self._child.terminate()  # asked to stop while it was starting
            status = self._child.wait()
            if status not in (OK, BUSY) and not self._stopping.is_set():
                _log.error("%s ended with status %d", job, status)
                self._paused[job] = self._clock() + _AFTER_FAILURE


class _Server(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, scheduler: Scheduler) -> None:
        super().__init__(config)
        self._scheduler = scheduler

    def handle_exit(self, sig: int, frame: object) -> None:
        self._scheduler.stop()  # at once: the job may need the whole grace period
        super().handle_exit(sig, frame)


def serve(env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Run the panel and the schedule until the process is asked to stop."""
    config = load_config(env)
    address = public_url(env)
    # Everything is checked now, not at night.
    password_hash = secret(env, "PASSWORD_HASH")
    secret(env, "MODEL_KEY")
    secret(env, "SSH_KEY")
    secret(env, "KNOWN_HOSTS")
    notifier(env)
    try:
        ClaudeModel(config.settings.model, anthropic.Anthropic(api_key="not-used"))
    except UnknownModel:
        raise ConfigError("model: this model has no known price") from None
    try:
        web = WebConfig(
            password_hash,
            address,
            secure_cookies=urlsplit(address).scheme == "https",
            trusted_proxy=env.get("TRUSTED_PROXY") or None,
        )
    except ValueError as error:
        raise ConfigError(str(error)) from None
    if web.secure_cookies and web.trusted_proxy is None:
        _log.warning("TRUSTED_PROXY is not set: behind a proxy all visitors share one limit on"
                     " wrong passwords, so a stranger can keep you out")

    try:
        with serving_lock(config.database):
            _serve(config, env, web, clock)
    except Busy:
        raise ConfigError("PLATNERZ_DATABASE: another service is working on this database") from None
    return OK


def _serve(config: Config, env: Mapping[str, str], web: WebConfig, clock: Callable[[], datetime]) -> None:
    conn = connect(config.database)  # in this thread, which also runs the event loop
    cards = SqliteCards(conn, SqliteQueue(conn, config.settings), config.settings)
    app = create_app(cards, web, clock, problem_of=partial(load_problem, conn))
    scheduler = Scheduler(config, lambda job: [sys.executable, "-m", "platnerz", job], clock)
    # Also after the server has given the signals back, which it raises once more.
    signal.signal(signal.SIGTERM, lambda signum, frame: scheduler.stop())
    scheduler.start()
    try:
        run_server(app, env, scheduler)
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.stop()
        scheduler.join()
        conn.close()


def run_server(app, env: Mapping[str, str], scheduler: Scheduler | None = None) -> None:
    options = uvicorn.Config(
        app,
        host=env.get("PLATNERZ_BIND") or "127.0.0.1",
        port=int(env.get("PLATNERZ_PORT") or 8000),
        log_config=None,
        log_level="warning",
        access_log=False,
        proxy_headers=False,  # the panel reads the header itself, and only from TRUSTED_PROXY
        server_header=False,
        timeout_graceful_shutdown=10,
    )
    server = uvicorn.Server(options) if scheduler is None else _Server(options, scheduler)
    server.run()


def backup(database: Path, target: Path) -> None:
    """Copy the database with SQLite's own backup, which is safe while the service runs."""
    if not database.is_file():
        raise ConfigError("PLATNERZ_DATABASE: there is no database")
    if target.exists():
        raise ConfigError("backup: the file exists already; choose another name")
    partial_copy = target.with_name(target.name + ".part")
    try:
        os.close(os.open(partial_copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        raise ConfigError("backup: the file cannot be written") from None
    try:
        source = sqlite3.connect(database)
        copy = sqlite3.connect(partial_copy)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()
        os.replace(partial_copy, target)
    finally:
        partial_copy.unlink(missing_ok=True)


def restore(database: Path, source: BinaryIO, now: datetime) -> Path | None:
    """Put a backup in place of the database; return where the old one was kept.

    Raise Busy while the service or a job works on the database. Nothing is changed until the
    new file is written and checked.
    """
    with serving_lock(database), run_lock(database):
        new = database.with_name(database.name + ".restore")
        _remove(new)  # left by a restore that was cut off
        try:
            with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                shutil.copyfileobj(source, file)
                file.flush()
                os.fsync(file.fileno())
            _check(new)
            kept = _keep(database, now)
            # The log of the old database must not be read into the new one.
            for suffix in ("-wal", "-shm"):
                database.with_name(database.name + suffix).unlink(missing_ok=True)
            os.replace(new, database)
        finally:
            _remove(new)
    return kept


def _check(path: Path) -> None:
    if not path.stat().st_size:
        raise ConfigError("restore: the input is empty")
    conn = sqlite3.connect(path)
    try:
        sound = [row[0] for row in conn.execute("PRAGMA integrity_check")] == ["ok"]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError:
        sound, version = False, None
    finally:
        conn.close()
    if not sound:
        raise ConfigError("restore: the integrity check failed: the input is damaged or not a database")
    if version != SCHEMA_VERSION:
        raise ConfigError(f"restore: the input has schema version {version}, expected {SCHEMA_VERSION}")


def _keep(database: Path, now: datetime) -> Path | None:
    """Put a copy of the database beside it."""
    if not database.is_file():
        return None
    name = f"{database.name}.before-restore-{now.astimezone(UTC):%Y%m%dT%H%M%SZ}"
    kept, number = database.with_name(name), 1
    while kept.exists():
        number += 1
        kept = database.with_name(f"{name}-{number}")
    try:
        backup(database, kept)  # one file that holds also what was only in the log
    except sqlite3.DatabaseError:
        # Too damaged to be read: keep its files as they are.
        for suffix in ("-wal", "-shm", ""):
            part = database.with_name(database.name + suffix)
            if part.exists():
                os.replace(part, kept.with_name(kept.name + suffix))
    return kept


def _remove(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def setup_logging() -> None:
    """Codes and counts of our own; of the libraries only warnings, which carry no content."""
    logging.basicConfig(
        level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True
    )
    logging.getLogger("platnerz").setLevel(logging.INFO)
    # At lower levels these log requests: addresses with tokens, and texts sent to the model.
    for name in ("anthropic", "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)

