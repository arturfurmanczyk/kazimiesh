"""A configured service in a temporary folder, with invented secrets."""

import os
import socket
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from argon2 import PasswordHasher
from loop_helpers import copy_code

PASSWORD = "only-for-tests-marker"
HASH = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1).hash(PASSWORD)
SECRETS = {
    "MODEL_KEY": "marker-model-key",
    "PASSWORD_HASH": HASH,
    "SSH_KEY": "marker-ssh-key",
    "KNOWN_HOSTS": "marker-known-hosts",
    "TELEGRAM_TOKEN": "123456:marker-telegram-token",
}
SETTINGS = """\
apps:
  - id: demo-shop
    name: Demo shop
    source: {host: demo-shop.invalid, user: platnerz}
    code_path: app
"""


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def environment(folder: Path, **more) -> dict[str, str]:
    copy_code(folder / "app")
    (folder / "settings.yaml").write_text(SETTINGS, encoding="utf-8")
    env = {
        "PLATNERZ_SETTINGS": str(folder / "settings.yaml"),
        "PLATNERZ_DATABASE": str(folder / "platnerz.db"),
        "PLATNERZ_PUBLIC_URL": "https://panel.demo-shop.invalid",
    }
    for name, value in SECRETS.items():
        if name != "TELEGRAM_TOKEN":
            (folder / name).write_text(value + "\n", encoding="utf-8")
            env[f"PLATNERZ_{name}_FILE"] = str(folder / name)
    return env | more


def with_telegram(folder: Path, env: dict[str, str]) -> dict[str, str]:
    (folder / "TELEGRAM_TOKEN").write_text(SECRETS["TELEGRAM_TOKEN"], encoding="utf-8")
    return env | {"PLATNERZ_TELEGRAM_TOKEN_FILE": str(folder / "TELEGRAM_TOKEN"),
                  "PLATNERZ_TELEGRAM_CHAT_ID": "42"}


def start(command: list[str], env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "platnerz", *command],
        env=os.environ | env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def clock():
    return datetime.now(UTC)
