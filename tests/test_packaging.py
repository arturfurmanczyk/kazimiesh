"""What goes into the runtime image."""

import re
import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def locked(name):
    """Package -> its pinned version with hashes, and what needs it."""
    entries = {}
    for block in re.split(r"\n(?=[a-z0-9])", read(name)):
        found = re.match(r"([a-z0-9._-]+)==", block)
        if found:
            via = re.findall(r"#\s+(?:via\s+)?([a-z0-9][a-z0-9._-]*(?: \(pyproject\.toml\))?)$", block, re.M)
            pins = re.findall(r"^[a-z0-9._-]+==\S+|--hash=sha256:[0-9a-f]+", block, re.M)
            entries[found[1]] = (pins, set(via))
    return entries


def test_the_runtime_lock_holds_exactly_what_the_service_needs():
    full, runtime = locked("requirements-test.lock"), locked("requirements.lock")
    project = tomllib.loads(read("pyproject.toml"))["project"]
    needed = {name.lower() for name in project["dependencies"]}
    while True:
        more = {name for name, (_, via) in full.items() if via & needed} - needed
        if not more:
            break
        needed |= more
    assert set(runtime) == needed
    for name, (pins, _) in runtime.items():
        assert pins == full[name][0], name
    for test_only in ("pytest", "pytest-xdist", "pluggy", "iniconfig", "execnet"):
        assert test_only in full and test_only not in runtime


def test_only_the_test_stage_installs_the_test_packages():
    dockerfile = read("Dockerfile")
    test_stage = dockerfile[dockerfile.index("AS test"):dockerfile.index("AS runtime")]
    runtime = dockerfile[dockerfile.index("AS runtime"):]
    assert "requirements-test.lock" in test_stage
    assert dockerfile.count("requirements-test.lock") == test_stage.count("requirements-test.lock")
    assert 'find_spec(m) for m in ("pytest"' in runtime  # also checked when the image is built
    ignore = read(".dockerignore")
    assert "!requirements.lock\n" in ignore and "!requirements-test.lock\n" in ignore
    for script in ("scripts/test.py", "tests/web/demo_panel.py"):
        assert '"requirements-test.lock"' in read(script)  # a change of it builds a new image


def test_the_demo_gets_the_language():
    services = yaml.safe_load(read("compose.yaml"))["services"]
    for name in ("demo", "service"):
        assert services[name]["environment"]["PLATNERZ_LANGUAGE"] == "${PLATNERZ_LANGUAGE:-en}"
