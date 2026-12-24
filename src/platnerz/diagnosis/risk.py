"""The risk of a fix, set by code. What the model says can only raise it."""

import posixpath
import re
from collections.abc import Iterable
from fnmatch import fnmatchcase

from platnerz.core.settings import AppSettings, is_sensitive
from platnerz.core.types import Risk
from platnerz.diagnosis.code import CodeReader

_ORDER = (Risk.LOW, Risk.MEDIUM, Risk.HIGH)

_PATH_LIKE = re.compile(r"[\w.@+\\/-]+")
_FILE_END = re.compile(
    r"\.(py|pyi|js|jsx|mjs|cjs|ts|tsx|vue|svelte|go|rb|php|java|kt|kts|scala|cs|fs|rs|c|h|cc|cpp|hpp|swift"
    r"|sql|ya?ml|json|toml|ini|cfg|conf|xml|html?|css|scss|sh|bash|ps1|bat|md|txt|env|lock|tf|gradle)$",
    re.IGNORECASE,
)
_TEST_FOLDERS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "testing"}
_TEST_NAMES = ("test_*", "tests.*", "test.*", "*_test.*", "*_tests.*", "*.test.*", "*.spec.*", "*_spec.*",
               "*test.java", "*tests.java", "*test.kt", "*test.cs", "*tests.cs", "*test.php", "conftest.py")


def decide_risk(
    app: AppSettings,
    reader: CodeReader,
    files: Iterable[str],
    texts: Iterable[str],
    *,
    changes_existing_test: bool,
    opinion: Risk,
) -> Risk:
    """`files` are the cause and all named files; files mentioned only in `texts` count as well."""
    if changes_existing_test:
        return Risk.HIGH
    named = {*files, *(path for text in texts for path in _paths_in(text))}
    for path, existing in reader.files_meant(named).items():
        # A hidden file is a secret; in a list that was cut anything could be there.
        if existing is None or _sensitive(path, app):
            return Risk.HIGH
        if any(_sensitive(file, app) or _is_test(file) for file in existing):
            return Risk.HIGH
    return max(Risk.LOW, opinion, key=_ORDER.index)


def _sensitive(path: str, app: AppSettings) -> bool:
    plain = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    return is_sensitive(path, app) or is_sensitive(plain, app)


def _is_test(path: str) -> bool:
    *folders, name = path.replace("\\", "/").lower().split("/")
    return not _TEST_FOLDERS.isdisjoint(folders) or any(fnmatchcase(name, p) for p in _TEST_NAMES)


def _paths_in(text: str) -> list[str]:
    words = (word.rstrip(".") for word in _PATH_LIKE.findall(text))
    return [word for word in words if "/" in word or "\\" in word or _FILE_END.search(word)]
