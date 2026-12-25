"""Which engine wrote a row. Taken from the files, so it is also known in an image without git."""

import hashlib
from functools import cache
from pathlib import Path

_PACKAGE = Path(__file__).parent.parent
_SOURCES = (".py", ".sql")


def fingerprint(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:12]


def of_folder(folder: Path) -> str:
    """The same code gives the same number, whatever the line ends of its checkout."""
    files = sorted(
        (path.relative_to(folder).as_posix(), path) for path in folder.rglob("*") if path.suffix in _SOURCES
    )
    return fingerprint(*(part for name, path in files
                         for part in (name, path.read_text(encoding="utf-8").replace("\r\n", "\n"))))


@cache
def engine_version() -> str:
    return of_folder(_PACKAGE)
