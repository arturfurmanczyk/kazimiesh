"""The tests find their helpers one way only, and a run cannot quietly lose tests."""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"


def sources():
    return {path: path.read_text(encoding="utf-8") for path in TESTS.rglob("*.py") if path != Path(__file__)}


def test_no_test_changes_the_path_or_imports_a_conftest():
    for path, text in sources().items():
        assert "sys." + "path" not in text, path
        assert not re.search(r"^\s*(from|import) conftest", text, re.M), path


def test_every_helper_has_its_own_name_on_the_configured_path():
    helpers = [p for p in TESTS.rglob("*.py") if not p.name.startswith("test_") and p.name != "conftest.py"]
    assert len({p.stem for p in helpers}) == len(helpers)
    configured = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    listed = set(configured["tool"]["pytest"]["ini_options"]["pythonpath"])
    needed = {p.parent.relative_to(ROOT).as_posix() for p in helpers if p.parent != TESTS}
    assert needed <= listed


def test_a_run_that_leaves_tests_out_is_not_green(tmp_path):
    shutil.copy(TESTS / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_two.py").write_text("def test_a():\n    pass\n\n\ndef test_b():\n    pass\n")
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", str(tmp_path),
               "--rootdir", str(tmp_path)]
    assert subprocess.run(command, capture_output=True).returncode == 0
    with (tmp_path / "conftest.py").open("a") as file:  # something stops after the first test
        file.write("\n\ndef pytest_runtestloop(session):\n"
                   "    item = session.items[0]\n"
                   "    item.config.hook.pytest_runtest_protocol(item=item, nextitem=None)\n"
                   "    return True\n")
    run = subprocess.run(command, capture_output=True, text=True)
    assert run.returncode == 1 and "1 of 2 collected tests did not run" in run.stdout


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a file that cannot be read")
def test_a_copy_that_fails_ends_the_run(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("run_tests", ROOT / "scripts" / "test.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    source = tmp_path / "source"
    source.mkdir()
    (source / "readable").write_text("x")
    command = script.copy_command(str(source), str(tmp_path / "good"))
    assert subprocess.run(["sh", "-c", command]).returncode == 0
    (source / "secret").write_text("x")
    (source / "secret").chmod(0)
    command = script.copy_command(str(source), str(tmp_path / "bad"))
    assert subprocess.run(["sh", "-c", command], capture_output=True).returncode != 0
