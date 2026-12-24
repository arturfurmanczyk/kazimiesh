"""Which files a model may write. The paths and texts are the model's, so code decides.

A fix may not touch tests, and a test must be a new file: so nothing can weaken an existing test.
Files that steer git or the test run are never written.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

MAX_FILES = 10  # of the fix and the tests together
MAX_FILE_BYTES = 200_000
MAX_TOTAL_BYTES = 400_000
MAX_PATH_CHARS = 200

_SEGMENT = re.compile(r"[A-Za-z0-9_.@+()\[\]-]+")
_DEVICE = re.compile(r"(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?")
# Compared with every part of a path, in lower case.
_PROTECTED_PARTS = (".git*", ".husky", ".pre-commit*")
# Files that decide which tests run and how; a change to one could make a failing run pass.
_STEERING = (
    "conftest.py", "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml", "tox.ini", "setup.cfg",
    "pyproject.toml", "package.json", "noxfile.py", "sitecustomize.py", "usercustomize.py", "*.pth",
)
_RUNNER_PACKAGES = {"pytest", "_pytest", "pluggy"}  # a folder or module of this name would replace it
# Text that is shown in another order than it is read by the interpreter.
_HIDDEN_ORDER = re.compile("[\x00‪-‮⁦-⁩]")
_MIGRATION = ("*migration*", "*migrate*", "*alembic/versions/*", "*.sql")


class Refused(ValueError):
    """The proposal is not accepted; str() is a reason code."""


@dataclass(frozen=True)
class RepoRules:
    """How an application is tested, and where its tests are."""

    command: tuple[str, ...] = ("python", "-m", "pytest", "-q", "-p", "no:cacheprovider")
    test_folders: tuple[str, ...] = ("tests",)
    test_names: tuple[str, ...] = ("test_*.py", "*_test.py")

    def in_tests(self, path: str) -> bool:
        return any(part in self.test_folders for part in path.split("/")[:-1])

    def is_test(self, path: str) -> bool:
        name = path.rpartition("/")[2]
        return self.in_tests(path) and any(fnmatchcase(name, pattern) for pattern in self.test_names)


def is_migration(path: str) -> bool:
    return any(fnmatchcase(path.lower(), pattern) for pattern in _MIGRATION)


def check(files: Mapping[str, str], tests: Mapping[str, str], tree: Mapping[str, str], rules: RepoRules) -> None:
    """Accept the proposal or raise Refused. `tree` gives the git mode of every file at the base."""
    if not files:
        raise Refused("nothing_to_fix")
    if not tests:
        raise Refused("no_test")
    if len(files) + len(tests) > MAX_FILES:
        raise Refused("too_many_files")
    folders: dict[str, str] = {}  # lower case -> the name as it is
    for path in tree:
        parts = path.split("/")
        for end in range(1, len(parts) + 1):
            name = "/".join(parts[:end])
            folders[name.lower()] = name
    total = 0
    written: dict[str, str] = {}
    for path, content in [*files.items(), *tests.items()]:
        parts = _parts(path)
        for end in range(1, len(parts) + 1):
            name = "/".join(parts[:end])
            existing = folders.get(name.lower()) or written.get(name.lower())
            if existing is not None and existing != name:
                raise Refused("other_case")
            mode = tree.get(name)
            if mode in ("120000", "160000"):
                raise Refused("link_or_submodule")
            if mode is not None and end < len(parts):
                raise Refused("not_a_file")
            written[name.lower()] = name
        if path not in tree and any(other.startswith(path + "/") for other in (*tree, *files, *tests)):
            raise Refused("not_a_file")
        try:
            size = len(content.encode("utf-8"))
        except UnicodeEncodeError:
            raise Refused("bad_content") from None
        if _HIDDEN_ORDER.search(content):
            raise Refused("bad_content")
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise Refused("too_large")
    for path in files:
        if rules.in_tests(path):
            raise Refused("fix_in_tests")
    for path in tests:
        if not rules.is_test(path):
            raise Refused("not_a_test")
        if path in tree:
            raise Refused("test_exists")


def _parts(path: str) -> list[str]:
    if not path or len(path) > MAX_PATH_CHARS:
        raise Refused("bad_path")
    parts = path.split("/")
    for part in parts:
        lower = part.lower()
        if not _SEGMENT.fullmatch(part) or part in (".", "..") or part.endswith(".") or _DEVICE.fullmatch(lower):
            raise Refused("bad_path")
    lowered = [part.lower() for part in parts]
    if any(fnmatchcase(part, pattern) for part in lowered for pattern in _PROTECTED_PARTS):
        raise Refused("protected_path")
    if any(fnmatchcase(lowered[-1], pattern) for pattern in _STEERING) or any(
        part.removesuffix(".py") in _RUNNER_PACKAGES for part in lowered
    ):
        raise Refused("protected_path")
    return parts
