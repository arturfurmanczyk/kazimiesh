"""The Polish spelling of the name starts the same program."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def run(name, *arguments):
    return subprocess.run([sys.executable, "-m", name, *arguments], capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("arguments", [["--help"], ["backup", "--help"], ["no-such-command"], []])
def test_kazimierz_answers_as_kazimiesh(arguments):
    alias, real = run("kazimierz", *arguments), run("kazimiesh", *arguments)
    assert (alias.returncode, alias.stdout, alias.stderr) == (real.returncode, real.stdout, real.stderr)
    assert "python -m kazimiesh" in alias.stdout + alias.stderr


def test_the_status_of_a_command_is_passed_on():
    # Without settings a job ends with the status for a wrong configuration, not with 0.
    alias, real = run("kazimierz", "night"), run("kazimiesh", "night")
    assert alias.returncode == real.returncode != 0


def test_the_alias_is_in_the_runtime_image():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY src/kazimierz /app/src/kazimierz\n" in dockerfile[dockerfile.index("AS runtime"):]
    assert "!src/kazimierz\n" in (ROOT / ".dockerignore").read_text(encoding="utf-8")
