"""The running service: configuration, one run at a time, the schedule, the panel and backups.

Everything comes from environment variables and files. Secrets are read only from the files
named by `KAZIMIESH_*_FILE` variables; no message ever repeats what is in them.
"""

import logging
import os
import shlex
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

from kazimiesh import source
from kazimiesh.analytics.report import report
from kazimiesh.cards.store import SqliteCards, load_problem
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.changes.messages import Messages
from kazimiesh.core.db import (
    CONVERTIBLE,
    SCHEMA_VERSION,
    DatabaseError,
    connect,
    read_utc,
    transaction,
    utc_text,
)
from kazimiesh.core.own import code_folder
from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.settings import AppSettings, Settings, SettingsError, from_openrouter, load_settings
from kazimiesh.core.types import ConnectorCommand
from kazimiesh.core.words import LANGUAGES
from kazimiesh.diagnosis.model import ClaudeModel, OpenRouterModel, UnknownModel
from kazimiesh.growth.jobs import draft_next, next_idea
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.nightly import BUDGET_STOPS, latest_slot, night, week
from kazimiesh.notify.telegram import Telegram
from kazimiesh.release.connector import SshConnector
from kazimiesh.release.repository import GitRepository
from kazimiesh.releases import ReleasePart
from kazimiesh.repairs import has_work, repair_next
from kazimiesh.signals.collect import FetchError, fetch, ssh_command, ssh_options
from kazimiesh.signals.own import CountErrors, OwnErrors
from kazimiesh.signals.own import export as own_export
from kazimiesh.signals.queue import SqliteQueue
from kazimiesh.web.app import WebConfig, create_app
from kazimiesh.web.projects import Projects
from kazimiesh.workshop import spool

_log = logging.getLogger(__name__)

JOBS = ("night", "week", "repair", "idea")  # in the order in which they run when several are due
OK, FAILED, WRONG_CONFIGURATION, BUSY = 0, 1, 2, 3

_TICK_S = 30
_MESSAGES_S = 60
_MOST_WAIT_S = 3600  # between two tries to send a message
_RELEASES_S = 60
_AFTER_FAILURE = timedelta(hours=1)
_OPENROUTER = "https://openrouter.ai/api"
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
    return Path(env.get("KAZIMIESH_DATABASE") or "/data/kazimiesh.db")


def _profiles(folder: Path) -> dict[str, str]:
    """The text of each profile, by the id of its project.

    A profile can only make the rules stricter, so one that is passed over in silence loses them:
    only a folder that is not there means that there are none."""
    unread = ConfigError("KAZIMIESH_SETTINGS: a profile beside the settings file cannot be read")
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return {}
    except OSError:
        raise unread from None
    misnamed = next((name for name in names if name.lower().endswith(".yml")), None)
    if misnamed is not None:
        raise ConfigError(f"KAZIMIESH_SETTINGS: profiles/{misnamed}: the name of a profile has to end in .yaml")
    try:
        return {name.removesuffix(".yaml"): (folder / name).read_text(encoding="utf-8")
                for name in names if name.endswith(".yaml")}
    except (OSError, UnicodeDecodeError):
        raise unread from None


def load_config(env: Mapping[str, str]) -> Config:
    """Read the settings file and the profiles beside it, and make the code paths absolute."""
    path = Path(env.get("KAZIMIESH_SETTINGS") or "/config/settings.yaml").absolute()
    try:
        settings = load_settings(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        raise ConfigError("KAZIMIESH_SETTINGS: the settings file cannot be read") from None
    settings = with_profiles(settings, _profiles(path.parent / "profiles"))
    apps = tuple(
        replace(app, code_path=str(
            code_folder() if app.own else database_path(env).absolute().parent / "code" / app.id if app.code_remote
            # Joined with the folder of the settings, an empty path would let a model read them.
            else path.parent / app.code_path if app.code_path else ""
        )) for app in settings.apps
    )
    return Config(replace(settings, apps=apps, language=language(env)), database_path(env))


def _count_errors(config: Config, clock: Callable[[], datetime]) -> OwnErrors | None:
    """When Kazimiesh watches itself: count from now on what this process logs as an error."""
    root = logging.getLogger()
    for old in [handler for handler in root.handlers if isinstance(handler, CountErrors)]:
        root.removeHandler(old)
    if config.settings.own_app is None:
        return None
    errors = OwnErrors(config.database, clock)
    root.addHandler(CountErrors(errors))
    return errors


@contextmanager
def _noted(errors: OwnErrors | None, name: str) -> Iterator[None]:
    """Note a start and an orderly end, so that an end that nobody ordered can be counted."""
    if errors is not None:
        errors.started(name)
    try:
        yield
    except SystemExit:  # asked to stop
        if errors is not None:
            errors.stopped(name)
        raise
    if errors is not None:
        errors.stopped(name)


def print_export(env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Print what Kazimiesh counts about itself: numbers and codes, no name of an application."""
    config = load_config(env)
    app = config.settings.own_app
    if app is None:
        raise ConfigError("export: no application of the settings has own: true")
    if not config.database.is_file():
        raise ConfigError("KAZIMIESH_DATABASE: there is no database")
    sys.stdout.write(_own_export(config, app, clock))
    return OK


def _own_export(config: Config, app: AppSettings, clock: Callable[[], datetime]) -> str:
    conn = connect(config.database)
    try:
        return own_export(conn, OwnErrors(config.database, clock), app.id, clock())
    except (sqlite3.Error, OSError):
        raise FetchError("not_read") from None
    finally:
        conn.close()


def work_root(env: Mapping[str, str]) -> Path:
    """Where the clones of the workshop are; the release part reads them at the same path."""
    return Path(env.get("KAZIMIESH_WORK_DIR") or database_path(env).parent / "work").resolve()


def spool_root(env: Mapping[str, str]) -> Path:
    return Path(env.get("KAZIMIESH_SPOOL_DIR") or "/spool")


def language(env: Mapping[str, str]) -> str:
    """The owner's language: of new cards and of the Telegram message."""
    value = env.get("KAZIMIESH_LANGUAGE") or "en"
    if value not in LANGUAGES:
        raise ConfigError("KAZIMIESH_LANGUAGE: expected en or pl")
    return value


def secret(env: Mapping[str, str], name: str) -> str:
    """Read the file named by KAZIMIESH_<name>_FILE."""
    variable = f"KAZIMIESH_{name}_FILE"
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
    address = env.get("KAZIMIESH_PUBLIC_URL", "")
    parts = urlsplit(address)
    if parts.scheme == "https" and parts.hostname:
        return address
    if parts.scheme == "http" and parts.hostname == "localhost":
        return address
    raise ConfigError("KAZIMIESH_PUBLIC_URL: expected an https address, or http://localhost")


def notifier(env: Mapping[str, str]) -> Telegram | None:
    """Telegram, or None when it is not set up. An empty token file means not set up."""
    path = env.get("KAZIMIESH_TELEGRAM_TOKEN_FILE")
    chat = env.get("KAZIMIESH_TELEGRAM_CHAT_ID", "").strip()
    try:
        empty = bool(path) and not Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        empty = False  # secret() says what is wrong
    if (not path or empty) and not chat:
        return None
    if not path or empty or not chat:
        raise ConfigError("Telegram needs both KAZIMIESH_TELEGRAM_TOKEN_FILE and KAZIMIESH_TELEGRAM_CHAT_ID")
    chosen = language(env)
    try:
        return Telegram(secret(env, "TELEGRAM_TOKEN"), chat, httpx.Client(), language=chosen)
    except ValueError:
        raise ConfigError("KAZIMIESH_TELEGRAM_TOKEN_FILE: this is not a Telegram token") from None


@contextmanager
def ssh_files(env: Mapping[str, str], *names: str) -> Iterator[tuple[Path, ...]]:
    """Give the keys and known_hosts. A key is copied so that only this user may read it:
    ssh refuses other keys, and a mounted secret keeps the rights it has on the host."""
    keys = {name.lower(): secret(env, name) for name in names or ("SSH_KEY",)}
    with _key_copies(env, keys) as (copies, known_hosts):
        yield (*copies.values(), known_hosts)


@contextmanager
def _key_copies(env: Mapping[str, str], keys: Mapping[str, str]) -> Iterator[tuple[dict[str, Path], Path]]:
    """The same for keys that are read already: the copies by their names, and known_hosts."""
    secret(env, "KNOWN_HOSTS")
    with tempfile.TemporaryDirectory(prefix="kazimiesh-") as folder:
        copies = {name: _private(Path(folder) / name, key) for name, key in keys.items()}
        yield copies, Path(env["KAZIMIESH_KNOWN_HOSTS_FILE"]).absolute()


def _private(path: Path, key: str) -> Path:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w",
                   encoding="utf-8", newline="\n") as file:
        file.write(key.replace("\r\n", "\n") + "\n")  # ssh needs the last line end
    return path


def code_key(env: Mapping[str, str], app: AppSettings) -> str:
    """Read the key that may read the application's repository: the file with its id as name."""
    folder = env.get("KAZIMIESH_CODE_KEYS_DIR")
    if not folder:
        raise ConfigError("KAZIMIESH_CODE_KEYS_DIR is not set")
    try:
        key = (Path(folder) / app.id).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        key = ""
    if not key:
        raise ConfigError(f"KAZIMIESH_CODE_KEYS_DIR: no key for the application {app.id}")
    return key


def _code_updater(env: Mapping[str, str], known_hosts: Path) -> Callable[[AppSettings, str | None], None]:
    def update(app: AppSettings, version: str | None) -> None:
        try:
            text = code_key(env, app)
        except ConfigError:
            raise source.CopyError("no_key") from None
        with tempfile.TemporaryDirectory(prefix="kazimiesh-") as folder:
            key = _private(Path(folder) / "code", text)
            ssh = shlex.join(ssh_options(key, known_hosts))
            if source.update(Path(app.code_path), app.code_remote, version, app.code_tag, ssh, branch=app.code_branch):
                _log.info("code updated: app %s", app.id)

    return update


def run_lock(database: Path):
    """Let one run at a time work on a database."""
    return _lock(f"{database}.lock")


def serving_lock(database: Path):
    """Held by the service as long as it runs."""
    return _lock(f"{database}.serving")


def releasing_lock(database: Path):
    """Held by the release part as long as it runs."""
    return _lock(f"{database}.releasing")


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
    """Run one job under the lock; `night` and `week` are written down as having run."""
    config = load_config(env)
    _count_errors(config, clock)
    if job == "repair":
        return _run_repair(config, env, clock)
    if job == "idea":
        return _run_idea(config, env, clock)
    telegram = notifier(env)
    address = public_url(env) if telegram else ""
    if job == "week":
        (model,) = _models(config.settings, env, model=config.settings.model)
    with ssh_files(env) if job == "night" else nullcontext() as files:
        try:
            with run_lock(config.database):
                conn = connect(config.database)
                try:
                    started = _start(conn, job, clock())
                    failure = None
                    try:
                        if job == "night":
                            night(config.settings, conn, _fetcher(config, clock, *files), clock(),
                                  notifier=telegram, panel_url=address, clock=clock,
                                  update_code=_code_updater(env, files[-1]),
                                  marks_of=lambda app, version: source.marked_cards(Path(app.code_path), app.id, version),
                                  idea_marks_of=lambda app, version: source.marked_ideas(Path(app.code_path), app.id,
                                                                                         version))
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


def _models(settings: Settings, env: Mapping[str, str], **names: str) -> tuple[ClaudeModel, ...]:
    """Make the named models. Only the keys that they need are read."""
    models = []
    for setting, name in names.items():
        if from_openrouter(name):
            # The key goes in a header of its own; one for Anthropic is never sent there.
            client = anthropic.Anthropic(auth_token=secret(env, "OPENROUTER_KEY"), base_url=_OPENROUTER)
            models.append(OpenRouterModel(name, client, *settings.openrouter_prices[name]))
            continue
        try:
            models.append(ClaudeModel(name, anthropic.Anthropic(api_key=secret(env, "MODEL_KEY"))))
        except UnknownModel:
            raise ConfigError(f"{setting}: this model has no known price") from None
    return tuple(models)


def _workshop_models(settings: Settings, env: Mapping[str, str]) -> tuple[ClaudeModel, ...]:
    return _models(settings, env, author_model=settings.author_model or settings.model,
                   reviewer_model=settings.reviewer_model)


def _idea_author(settings: Settings, env: Mapping[str, str]) -> ClaudeModel | None:
    """The model that writes the changes of ideas; None where no idea is built."""
    if not any(app.workshop.enabled and app.release.enabled for app in settings.apps):
        return None
    (model,) = _models(settings, env, idea_author_model=settings.idea_author_model or settings.model)
    return model


def _run_repair(config: Config, env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Let the workshop work on one card, under the same lock and limit as the diagnosis."""
    settings, folder = config.settings, spool_root(env)
    if not any(app.workshop.enabled for app in settings.apps):
        _log.info("repair: the workshop is switched off")
        return OK
    author, reviewer = _workshop_models(settings, env)
    idea_author = _idea_author(settings, env)
    try:
        with run_lock(config.database):
            spool.clear(folder)
            conn = connect(config.database)
            try:
                repair_next(settings, conn, author, reviewer, lambda app: spool.SpoolRunner(folder, app.id),
                            work_root(env), clock, idea_author)
            finally:
                conn.close()
    except Busy:
        _log.warning("repair not started: another run is working")
        return BUSY
    except Interrupted:
        _log.warning("repair stopped")
    return OK


def _run_idea(config: Config, env: Mapping[str, str], clock: Callable[[], datetime]) -> int:
    """Draft the card of one idea, under the same lock and limit as the diagnosis."""
    try:
        with run_lock(config.database):
            conn = connect(config.database)
            try:
                if next_idea(conn, config.settings, clock()) is None:
                    return OK  # and no key is read
                (model,) = _models(config.settings, env, model=config.settings.model)
                draft_next(config.settings, conn, model, clock)
            finally:
                conn.close()
    except Busy:
        _log.warning("idea not started: another run is working")
        return BUSY
    except Interrupted:
        _log.warning("idea stopped")
    return OK


_RELEASE_KEYS = ("DEPLOY_KEY", "HEALTH_KEY", "ROLLBACK_KEY", "PUSH_KEY")


def _release_keys(env: Mapping[str, str], apps: list[AppSettings]) -> dict[str, dict[str, str]]:
    """Read the four keys of each application, by its id and the name of the key.

    An application has them in a folder of its own, or else in the four single files, which can serve
    only one. One without usable keys is left out and logged, so that the others go on."""
    folder = env.get("KAZIMIESH_RELEASE_KEYS_DIR")
    own = {app.id for app in apps if folder and _there(Path(folder) / app.id)}
    single = [app.id for app in apps if app.id not in own]
    unclear = single if len(single) > 1 else []  # nobody can say whose the single files are
    if unclear:
        _log.error("releases stopped: apps %s have no folder of keys, and the single key files serve only one "
                   "application; give each a folder with its id in KAZIMIESH_RELEASE_KEYS_DIR", ", ".join(unclear))
    found = {}
    for app in apps:
        if app.id in unclear:
            continue
        try:
            if app.id in own:
                keys = {name: _app_key(Path(folder), app.id, name.lower()) for name in _RELEASE_KEYS}
            else:
                keys = {name: secret(env, name) for name in _RELEASE_KEYS}
        except ConfigError as error:
            if not own:  # the single files alone: there is nothing else to go on with
                raise
            _log.warning("releases stopped: app %s, %s", app.id, error)
            continue
        keys = {name: key.replace("\r\n", "\n") for name, key in keys.items()}  # as it reaches ssh
        if len(set(keys.values())) != len(keys):
            raise ConfigError(f"app {app.id}: the keys for deploy, health, rollback and push must be "
                              "four different ones")
        for other, theirs in found.items():
            if set(keys.values()) & set(theirs.values()):
                raise ConfigError(f"the applications {other} and {app.id} share a release key; each needs its own")
        found[app.id] = keys
        if app.id not in own:
            _log.info("releases: app %s uses the single key files", app.id)
    return found


def _there(path: Path) -> bool:
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:  # taken for absent, it would hand the application the single files
        raise ConfigError("KAZIMIESH_RELEASE_KEYS_DIR: the folder cannot be read") from None
    return True


def _app_key(folder: Path, app_id: str, name: str) -> str:
    try:
        key = (folder / app_id / name).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ConfigError(f"{app_id}/{name} is missing") from None
    except (OSError, UnicodeDecodeError):
        raise ConfigError(f"{app_id}/{name} cannot be read") from None
    if not key:
        raise ConfigError(f"{app_id}/{name} is empty")
    return key


def run_releases(env: Mapping[str, str], clock: Callable[[], datetime], stopping: threading.Event,
                 *, tick_s: float = _RELEASES_S) -> int:
    """The release part: a process of its own, the only one that holds the keys to production.

    A pass is never cut short by a request to stop: `stopping` is asked between two changes."""
    config = load_config(env)
    errors = _count_errors(config, clock)
    if not any(app.release.remote for app in config.settings.apps):
        raise ConfigError("release: no application has a remote")
    apps = [app for app in config.settings.apps if app.release.remote and not app.own]
    keys = _release_keys(env, apps)
    without_keys = frozenset(app.id for app in apps if app.id not in keys)
    home = Path(env.get("KAZIMIESH_RELEASE_DIR") or "/release").absolute()
    try:
        (home / "locks").mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ConfigError("KAZIMIESH_RELEASE_DIR: the folder cannot be written") from None
    copied = {f"{app_id}.{name.lower()}": key for app_id, own in keys.items() for name, key in own.items()}
    with _key_copies(env, copied) as (copies, known_hosts):
        def repository_of(app: AppSettings, clone: Path) -> GitRepository:
            ssh = shlex.join(ssh_options(copies[f"{app.id}.push_key"], known_hosts))  # git adds the address
            return GitRepository.create(home / f"{app.id}.git", remote=app.release.remote, workshop=clone,
                                        branch=app.release.branch, ssh=ssh)

        def connector_of(app: AppSettings) -> SshConnector:
            commands = (ConnectorCommand.DEPLOY, ConnectorCommand.HEALTH, ConnectorCommand.ROLLBACK)
            return SshConnector(app.release.server or app.source,
                                {command: copies[f"{app.id}.{command}_key"] for command in commands}, known_hosts)

        try:
            with releasing_lock(config.database), _noted(errors, "releases"):
                conn = connect(config.database)
                try:
                    part = ReleasePart(config.settings, conn, repository_of, connector_of, home / "locks", clock,
                                       without_keys=without_keys)
                    while not stopping.is_set():
                        part.run(stopping.is_set)
                        stopping.wait(tick_s)
                finally:
                    conn.close()
        except Busy:
            raise ConfigError("KAZIMIESH_DATABASE: another release part is working on this database") from None
    return OK


def _fetcher(config: Config, clock: Callable[[], datetime], key: Path, known_hosts: Path):
    def of(app: AppSettings) -> Callable[[], str]:
        if app.own:  # it lies here already: no key and no way to the server are needed
            return lambda: _own_export(config, app, clock)
        return lambda: fetch(ssh_command(app.source, key, known_hosts))
    return of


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
    known = {"counted": False}  # the table of the runs has it
    if failure in BUDGET_STOPS:
        _log.error("%s stopped by the budget: %s; after raising the limit run: python -m kazimiesh week",
                   job, failure, extra=known)
    elif len(_tries(conn, job, settings, now)) < MOST_TRIES:
        _log.warning("%s not done: %s; tried again in an hour", job, failure)
    else:
        _log.error("%s not done: %s; given up until the next time after %d tries", job, failure, MOST_TRIES,
                   extra=known)


def _forget(conn: sqlite3.Connection, run_id: int) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))


def _tries(conn: sqlite3.Connection, job: str, settings: Settings, now: datetime) -> list[sqlite3.Row]:
    """The runs for the last slot, the newest first."""
    return conn.execute(
        "SELECT started_at, finished_at, failure FROM runs"
        " WHERE job = ? AND started_at >= ? AND started_at <= ? ORDER BY started_at DESC",
        (job, utc_text(latest_slot(job, settings, now)), utc_text(now)),
    ).fetchall()


def is_due(conn: sqlite3.Connection, job: str, settings: Settings, now: datetime) -> bool:
    """Whether the job has something to do. The workshop looks at the cards and `idea` at the ideas; the
    others are due when they are not done for their last slot. However many slots were missed, one run makes
    them up. A run that was killed or could not do its work is tried again after an hour."""
    if job == "repair":
        return has_work(conn, settings, now)
    if job == "idea":
        return next_idea(conn, settings, now) is not None
    tries = _tries(conn, job, settings, now)
    if not tries:
        return True
    if tries[0]["failure"] in BUDGET_STOPS:
        return False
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
                _log.error("%s ended with status %d", job, status, extra={"counted": status != FAILED})
                self._paused[job] = self._clock() + _AFTER_FAILURE


class Sender:
    """Sends the stored messages, beside the jobs, which may take hours."""

    def __init__(self, database: Path, telegram: Telegram | None, address: str, clock: Callable[[], datetime],
                 *, tick_s: float = _MESSAGES_S) -> None:
        self._database = database
        self._telegram = telegram
        self._address = address
        self._clock = clock
        self._tick_s = tick_s
        self._stopping = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="messages", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()

    def _loop(self) -> None:
        wait = self._tick_s
        while not self._stopping.is_set():
            sent = False
            try:
                conn = connect(self._database)
                try:
                    sent = Messages(conn, self._clock).send(self._telegram, self._address)
                finally:
                    conn.close()
            except Exception as error:
                _log.error("messages failed: %s", type(error).__name__)
            # A service that is down is asked less and less often.
            wait = self._tick_s if sent else min(2 * wait, _MOST_WAIT_S)
            self._stopping.wait(wait)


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
    _models(config.settings, env, model=config.settings.model)
    secret(env, "SSH_KEY")
    secret(env, "KNOWN_HOSTS")
    for app in config.settings.apps:
        if app.code_remote:
            code_key(env, app)
    telegram = notifier(env)
    if any(app.workshop.enabled for app in config.settings.apps):
        _workshop_models(config.settings, env)
        _idea_author(config.settings, env)
        if not (spool_root(env) / "requests").is_dir():
            raise ConfigError("KAZIMIESH_SPOOL_DIR: the workshop is on, and this folder has no folder requests")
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
        with serving_lock(config.database), _noted(_count_errors(config, clock), "service"):
            _serve(config, env, web, clock, telegram)
    except Busy:
        raise ConfigError("KAZIMIESH_DATABASE: another service is working on this database") from None
    return OK


def _serve(config: Config, env: Mapping[str, str], web: WebConfig, clock: Callable[[], datetime],
           telegram: Telegram | None) -> None:
    conn = connect(config.database)  # in this thread, which also runs the event loop
    cards = SqliteCards(conn, SqliteQueue(conn, config.settings), config.settings)
    app = create_app(cards, web, clock, problem_of=partial(load_problem, conn),
                     desk=ChangeDesk(conn, config.settings), analytics=lambda filters: report(conn, filters, clock()),
                     projects=Projects(conn, config.settings), ideas=SqliteIdeas(conn, config.settings))
    sender = Sender(config.database, telegram, web.public_url, clock)
    scheduler = Scheduler(config, lambda job: [sys.executable, "-m", "kazimiesh", job], clock)
    # Also after the server has given the signals back, which it raises once more.
    signal.signal(signal.SIGTERM, lambda signum, frame: scheduler.stop())
    scheduler.start()
    sender.start()
    try:
        run_server(app, env, scheduler)
    except KeyboardInterrupt:
        pass
    finally:
        sender.stop()
        scheduler.stop()
        scheduler.join()
        conn.close()


def run_server(app, env: Mapping[str, str], scheduler: Scheduler | None = None) -> None:
    options = uvicorn.Config(
        app,
        host=env.get("KAZIMIESH_BIND") or "127.0.0.1",
        port=int(env.get("KAZIMIESH_PORT") or 8000),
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
        raise ConfigError("KAZIMIESH_DATABASE: there is no database")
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
    with serving_lock(database), releasing_lock(database), run_lock(database):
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
    if version != SCHEMA_VERSION and version not in CONVERTIBLE:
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
    logging.getLogger("kazimiesh").setLevel(logging.INFO)
    # At lower levels these log requests: addresses with tokens, and texts sent to the model.
    for name in ("anthropic", "httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)

