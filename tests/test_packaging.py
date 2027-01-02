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
        assert services[name]["environment"]["KAZIMIESH_LANGUAGE"] == "${KAZIMIESH_LANGUAGE:-en}"


def test_only_the_tester_reaches_docker_and_it_holds_nothing_else():
    main, loop, tester = (yaml.safe_load(read(name)) for name in ("compose.yaml", "compose.loop.yaml", "compose.tester.yaml"))
    for name in ("compose.yaml", "compose.loop.yaml"):
        assert "docker.sock" not in read(name) and "DOCKER_HOST" not in read(name)
    (service,) = tester["services"].values()
    assert service["network_mode"] == "none" and "secrets" not in service and "secrets" not in tester
    text = read("compose.tester.yaml")
    assert "/data" not in text and "KEY" not in text and "/config:" not in text
    dockerfile = read("Dockerfile")
    stage = dockerfile[dockerfile.index("AS tester"):dockerfile.index("AS runtime")]
    assert "docker-cli" in stage and "requirements" not in stage
    assert dockerfile.count("docker-cli") == 1 and dockerfile.rindex("FROM ") < dockerfile.index("AS runtime")
    # The keys to production and the key of the model are never in one container.
    live = main["services"]["service"]["secrets"]
    release = loop["services"]["releases"]["secrets"]
    assert set(live) & set(release) == {"known_hosts"} and "ports" not in loop["services"]["releases"]
    assert "secrets" not in loop["services"]["service"]


def test_only_the_release_part_sees_the_release_keys_of_each_application():
    main, loop = (yaml.safe_load(read(name)) for name in ("compose.yaml", "compose.loop.yaml"))
    releases = loop["services"]["releases"]
    folder = releases["environment"]["KAZIMIESH_RELEASE_KEYS_DIR"]
    assert f"${{KAZIMIESH_SECRETS_DIR:-./secrets}}/release_keys:{folder}:ro" in releases["volumes"]
    for name in ("compose.yaml", "compose.tester.yaml"):
        assert "release_keys" not in read(name)
    # A mount of all secrets would give this container the keys of the others.
    assert not any(volume.startswith("${KAZIMIESH_SECRETS_DIR:-./secrets}:") for volume in releases["volumes"])


def test_git_is_in_the_images_that_need_it():
    dockerfile = read("Dockerfile")
    assert "FROM with-git AS test" in dockerfile and "FROM with-git AS runtime" in dockerfile
