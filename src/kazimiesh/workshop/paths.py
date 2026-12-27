"""Which files a model may write. The paths and texts are the model's, so code decides.

A fix may not touch tests, and a test must be a new file: so nothing can weaken an existing test.
Files that steer git or the test run are never written.
"""

import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

from kazimiesh.diagnosis.code import Hiding, is_secret_name, is_unseen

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
    "pyproject.toml", "package.json", "noxfile.py", "*.pth",
    # And those of the checks of style and types.
    "ruff.toml", ".ruff.toml", "mypy.ini", ".mypy.ini", ".flake8", "pylintrc", ".pylintrc", ".eslintrc*",
    "eslint.config.*", ".eslintignore", ".prettierrc*", "prettier.config.*", ".prettierignore", "tsconfig*.json",
    "biome.json*", ".editorconfig",
)
# A folder or module of this name anywhere would replace the test tool or run before it.
_RUNNER_PACKAGES = {"pytest", "_pytest", "pluggy", "sitecustomize", "usercustomize"}
_METADATA = ("*.egg-info", "*.dist-info")  # can name a plugin that pytest loads by itself
# A first or second line that makes Python read the file in another way than it is shown.
_CODING = re.compile(r"[ \t\f]*#.*?coding[:=][ \t]*([-_.A-Za-z0-9]+)")


class Refused(ValueError):
    """The proposal is not accepted; str() is a reason code."""


@dataclass(frozen=True)
class RepoRules:
    """How an application is tested, and where its tests are."""

    # -I keeps the code's folder out of the path while Python and pytest start, so that no file there
    # can take the place of a module they need. pythonpath adds it afterwards, for the tests.
    command: tuple[str, ...] = (
        "python", "-I", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "pythonpath=.",
    )
    test_folders: tuple[str, ...] = ("tests",)
    test_names: tuple[str, ...] = ("test_*.py", "*_test.py")

    def in_tests(self, path: str) -> bool:
        return any(part in self.test_folders for part in path.split("/")[:-1])

    def is_test(self, path: str) -> bool:
        name = path.rpartition("/")[2]
        return self.in_tests(path) and self.named_as_test(name)

    def named_as_test(self, path: str) -> bool:
        name = path.rpartition("/")[2]
        return any(fnmatchcase(name, pattern) for pattern in self.test_names)


def check(files: Mapping[str, str], tests: Mapping[str, str], tree: Mapping[str, str], rules: RepoRules,
          hiding: Hiding = Hiding(), sizes: Mapping[str, int] | None = None,
          closed: Callable[[str], bool] = lambda path: False) -> None:
    """Accept the proposal or raise Refused. `tree` gives the git mode of every file at the base.
    `sizes` gives, for a file that was edited, the bytes that the model wrote; its limits are on those.
    `closed` says which paths take no change at all."""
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
        if hiding.hides(parts):
            raise Refused("hidden_path")
        if closed(path):
            raise Refused("closed_path")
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
        size = (sizes or {}).get(path, size)
        if _misleading(content):
            raise Refused("bad_content")
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise Refused("too_large")
    for path in files:
        if rules.in_tests(path) or rules.named_as_test(path):
            raise Refused("fix_in_tests")
    for path in tests:
        if not rules.is_test(path):
            raise Refused("not_a_test")
        if path in tree:
            raise Refused("test_exists")


def _misleading(content: str) -> bool:
    """Say whether the interpreter could read something else than a reviewer sees."""
    text = content.removeprefix("\ufeff").replace("\r\n", "\n")
    # A lone carriage return ends a line for Python; invisible and direction characters hide text.
    if any(char not in "\n\t" and (unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp") or is_unseen(char))
           for char in text):
        return True
    for line in text.split("\n")[:2]:
        coding = _CODING.match(line)
        if coding and coding[1].lower().replace("_", "-") not in ("utf-8", "utf8"):
            return True
    return False


def _parts(path: str) -> list[str]:
    if not path or len(path) > MAX_PATH_CHARS:
        raise Refused("bad_path")
    parts = path.split("/")
    for part in parts:
        lower = part.lower()
        if not _SEGMENT.fullmatch(part) or part in (".", "..") or part.endswith(".") or part.startswith("-") or _DEVICE.fullmatch(lower):
            raise Refused("bad_path")
    lowered = [part.lower() for part in parts]
    if any(fnmatchcase(part, pattern) for part in lowered for pattern in _PROTECTED_PARTS):
        raise Refused("protected_path")
    if any(fnmatchcase(lowered[-1], pattern) for pattern in _STEERING) or any(
        part.removesuffix(".py") in _RUNNER_PACKAGES for part in lowered
    ) or any(fnmatchcase(part, pattern) for part in lowered for pattern in _METADATA):
        raise Refused("protected_path")
    if is_secret_name(path):
        raise Refused("hidden_path")  # the old text would stand in the diff
    return parts
