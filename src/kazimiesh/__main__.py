"""python -m kazimiesh serve | releases | night | week | repair | idea | hash-password | export | backup PATH | restore < PATH | demo"""

import argparse
import getpass
import logging
import os
import signal
import sys
import threading
import warnings
from datetime import UTC, datetime
from pathlib import Path

from argon2 import PasswordHasher

from kazimiesh import service

_MIN_PASSWORD = 12


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m kazimiesh")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the panel and the schedule")
    commands.add_parser("night", help="collect and measure once")
    commands.add_parser("week", help="diagnose once")
    commands.add_parser("repair", help="let the workshop work on one approved card")
    commands.add_parser("idea", help="let the model draft the card of one new idea")
    commands.add_parser("releases", help="run the release part, which holds the keys to production")
    commands.add_parser("hash-password", help="make the password file of the panel")
    commands.add_parser("export", help="print what this program counts about itself")
    commands.add_parser("backup", help="copy the database").add_argument("path", type=Path)
    commands.add_parser("restore", help="put a backup, given on standard input, in place of the database")
    commands.add_parser("demo", help="open a panel with invented data")
    arguments = parser.parse_args(argv)

    service.setup_logging()
    try:
        return _run(arguments)
    except (service.ConfigError, service.SettingsError, service.DatabaseError) as error:
        print(f"error: {error}", file=sys.stderr)
        return service.WRONG_CONFIGURATION
    except KeyboardInterrupt:
        return service.FAILED
    except Exception as error:
        # Only the type: the message of an unknown error may contain anything.
        logging.getLogger("kazimiesh").error("%s failed: %s", arguments.command, type(error).__name__)
        return service.FAILED


def _clock() -> datetime:
    return datetime.now(UTC)


def _run(arguments: argparse.Namespace) -> int:
    command = arguments.command
    if command in service.JOBS:
        # A job runs here, in the main thread, where a signal interrupts even a waiting call.
        service.stop_on_signals()
        try:
            return service.run_job(command, os.environ, _clock)
        except service.Interrupted:
            return service.OK
    if command == "releases":
        # A release under way is finished first; what a hard stop cuts off is taken up after the start.
        stopping = threading.Event()
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, lambda signum, frame: stopping.set())
        return service.run_releases(os.environ, _clock, stopping)
    if command == "serve":
        return service.serve(os.environ, _clock)
    if command == "export":
        return service.print_export(os.environ, _clock)
    if command == "backup":
        service.backup(service.database_path(os.environ), arguments.path)
        return service.OK
    if command == "restore":
        return _restore()
    if command == "hash-password":
        return _hash_password()
    from kazimiesh.demo.run import demo

    return demo(os.environ, _clock)


def _restore() -> int:
    if sys.stdin.isatty():
        print("error: give the backup on standard input: restore < backup.db", file=sys.stderr)
        return service.WRONG_CONFIGURATION
    try:
        kept = service.restore(service.database_path(os.environ), sys.stdin.buffer, _clock())
    except service.Busy:
        print("error: the database is in use; stop the service and the releases first", file=sys.stderr)
        return service.BUSY
    print("restored" if kept is None else f"restored; the database that was there is now {kept.name}")
    return service.OK


def _hash_password() -> int:
    try:
        # Without a terminal getpass would read the password in the open; then it is refused.
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return _ask_and_hash()
    except getpass.GetPassWarning:
        print("error: run this in a terminal, where the password is not shown", file=sys.stderr)
        return service.WRONG_CONFIGURATION


def _ask_and_hash() -> int:
    first = getpass.getpass("New password: ")
    if len(first) < _MIN_PASSWORD:
        print(f"error: use at least {_MIN_PASSWORD} characters", file=sys.stderr)
        return service.WRONG_CONFIGURATION
    if getpass.getpass("The same again: ") != first:
        print("error: the two are different", file=sys.stderr)
        return service.WRONG_CONFIGURATION
    print(PasswordHasher().hash(first))
    return service.OK


if __name__ == "__main__":
    sys.exit(main())
