"""python -m platnerz serve | night | week | hash-password | backup PATH | demo"""

import argparse
import getpass
import logging
import os
import sys
import warnings
from datetime import UTC, datetime
from pathlib import Path

from argon2 import PasswordHasher

from platnerz import service

_MIN_PASSWORD = 12


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m platnerz")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="run the panel and the schedule")
    commands.add_parser("night", help="collect and measure once")
    commands.add_parser("week", help="diagnose once")
    commands.add_parser("hash-password", help="make the password file of the panel")
    commands.add_parser("backup", help="copy the database").add_argument("path", type=Path)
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
        logging.getLogger("platnerz").error("%s failed: %s", arguments.command, type(error).__name__)
        return service.FAILED


def _clock() -> datetime:
    return datetime.now(UTC)


def _run(arguments: argparse.Namespace) -> int:
    command = arguments.command
    if command in ("night", "week"):
        # A job runs here, in the main thread, where a signal interrupts even a waiting call.
        service.stop_on_signals()
        try:
            return service.run_job(command, os.environ, _clock)
        except service.Interrupted:
            return service.OK
    if command == "serve":
        return service.serve(os.environ, _clock)
    if command == "backup":
        service.backup(service.database_path(os.environ), arguments.path)
        return service.OK
    if command == "hash-password":
        return _hash_password()
    from platnerz.demo.run import demo

    return demo(os.environ, _clock)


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
