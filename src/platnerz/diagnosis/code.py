"""Read-only access to a copy of an application's code.

The paths come from a model that has read untrusted text, and the files are other people's.
Nothing here runs a program, follows a link or leaves the root folder. Errors carry only a code.
"""

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

MAX_FILE_BYTES = 1_000_000
MAX_LINES = 400
MAX_LINE_CHARS = 500
MAX_READ_CHARS = 40_000
MAX_HITS = 100
MAX_LISTED = 500
MAX_ENTRIES = 50_000
MAX_SEARCH_BYTES = 50_000_000
MAX_QUERY_CHARS = 200

# Compared in lower case with every part of a path, so a hidden folder hides all that is in it.
_HIDDEN = (
    ".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".docker", ".kube",
    ".env*", "*.env",
    "*.pem", "*.key", "*.crt", "*.cer", "*.der", "*.csr", "*.p7b", "*.p8", "*.p12", "*.pfx",
    "*.jks", "*.keystore", "*.kdbx", "*.ppk", "*.gpg", "*.asc",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd", ".git-credentials",
    "credentials", "credentials.*", "secrets.y*ml", "secrets.json", "secrets.toml",
)
# Not secret, only other people's libraries: left out of lists and searches, but readable.
_SKIPPED_FOLDERS = {"node_modules", "__pycache__", ".venv", "venv"}
# A real key, not just code that mentions the header; "\\n" is a line end inside a string.
_PRIVATE_KEY = re.compile(rb"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----(?:\s|\\n|\\r){0,8}[A-Za-z0-9+/=]{40}")


class CodeError(ValueError):
    """The request is refused; str() is a reason code."""


@dataclass(frozen=True)
class FileList:
    paths: tuple[str, ...]
    more: bool


@dataclass(frozen=True)
class Excerpt:
    path: str  # the one canonical name of the file
    first_line: int
    lines: tuple[str, ...]  # only what is really shown; may end before the requested line
    total: int


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    text: str


@dataclass(frozen=True)
class SearchResult:
    hits: tuple[Hit, ...]
    more: bool


def visible(text: str) -> str:
    """Write control, invisible and direction characters as escapes, so that nothing can hide."""
    return "".join(
        char if char == "\t" or char.isprintable() else f"\\u{ord(char):04x}" for char in text
    )


def canonical(path: str) -> str:
    """Write a path the one way that CodeReader uses in its results."""
    return "/".join(_split(path))


class CodeReader:
    """Reads the files under one root folder and shows everything except links, secrets and large files.

    Known limit: secrets are recognised by the names of files and by the form of private keys. A
    password or token written in an ordinary source file is shown, and so is sent to the model."""

    def __init__(self, root: Path):
        if not Path(root).is_absolute():
            raise CodeError("root_not_absolute")
        try:
            self._root = Path(root).resolve(strict=True)
        except OSError:
            raise CodeError("root_missing") from None
        if not self._root.is_dir():
            raise CodeError("root_not_a_folder")

    def list_files(self, pattern: str) -> FileList:
        paths, more = self._matching(pattern)
        return FileList(tuple(paths[:MAX_LISTED]), more or len(paths) > MAX_LISTED)

    def read(self, path: str, first_line: int, last_line: int) -> Excerpt:
        name, full = self._find(path)
        lines = self._lines(full)
        if not 1 <= first_line <= last_line or first_line > len(lines):
            raise CodeError("bad_range")
        shown: list[str] = []
        room = MAX_READ_CHARS
        for line in lines[first_line - 1 : min(last_line, first_line - 1 + MAX_LINES)]:
            text = _clip(line)
            room -= len(text)
            if room < 0:
                break
            shown.append(text)
        return Excerpt(name, first_line, tuple(shown), len(lines))

    def search(self, text: str, pattern: str) -> SearchResult:
        """Find a literal text; there are no regular expressions, which could be made to run for ever."""
        if not text.strip() or len(text) > MAX_QUERY_CHARS or "\n" in text or "\r" in text:
            raise CodeError("bad_text")
        paths, more = self._matching(pattern)
        hits: list[Hit] = []
        room = MAX_SEARCH_BYTES
        for path in paths:
            try:
                name, full = self._find(path)
                room -= os.lstat(full).st_size
                if room < 0:
                    return SearchResult(tuple(hits), True)
                lines = self._lines(full)
            except (CodeError, OSError):
                continue
            for number, line in enumerate(lines, 1):
                if text in line:
                    if len(hits) == MAX_HITS:
                        return SearchResult(tuple(hits), True)
                    hits.append(Hit(name, number, _clip(line)))
        return SearchResult(tuple(hits), more)

    def files_meant(self, paths: Iterable[str]) -> dict[str, list[str] | None]:
        """Give for each loosely written path the files it may mean.

        A path with the full name of a file means that file; otherwise every file fits that has the
        same end. None: this cannot be told, because the path is hidden or there are too many files."""
        files, more = self._files()
        by_path: dict[str, list[str]] = {}
        by_name: dict[str, list[str]] = {}
        for file in files:
            by_path.setdefault(file.casefold(), []).append(file)
            by_name.setdefault(file.casefold().rpartition("/")[2], []).append(file)
        meant: dict[str, list[str] | None] = {}
        for path in paths:
            parts = [part.casefold() for part in _split(path) if part != ".."]
            wanted = "/".join(parts)
            found = by_path.get(wanted) or [
                file for file in by_name.get(parts[-1] if parts else "", [])
                if _same_end(file.casefold(), wanted)
            ]
            meant[path] = None if _is_hidden(parts) or (more and not found) else found
        return meant

    def _find(self, path: str) -> tuple[str, str]:
        if path.startswith(("/", "\\")) or PureWindowsPath(path).drive:
            raise CodeError("outside")
        parts = _split(path)
        if ".." in parts:
            raise CodeError("outside")
        if _is_hidden(parts):
            raise CodeError("hidden")
        full = str(self._root)
        for part in parts:
            # The name must be in the folder exactly as written. This refuses the other names that
            # Windows accepts for a file: short names, final dots and spaces, data streams.
            try:
                names = os.listdir(full)
            except OSError:
                raise CodeError("not_found") from None
            if part not in names:
                raise CodeError("not_found")
            full = os.path.join(full, part)
            if _is_link(full):
                raise CodeError("link")
        return "/".join(parts), full

    def _lines(self, full: str) -> list[str]:
        try:
            data = _read_bytes(full)
        except OSError:
            raise CodeError("unreadable") from None
        if b"\0" in data:
            raise CodeError("not_text")
        if _PRIVATE_KEY.search(data):
            raise CodeError("hidden")
        # Only "\n" ends a line, as in the traces that give line numbers.
        lines = data.decode("utf-8-sig", errors="replace").split("\n")
        if lines[-1] == "":
            lines.pop()
        return [line.removesuffix("\r") for line in lines]

    def _matching(self, pattern: str) -> tuple[list[str], bool]:
        if not pattern or len(pattern) > MAX_QUERY_CHARS:
            raise CodeError("bad_pattern")
        pattern = pattern.replace("\\", "/").removeprefix("./")
        short = pattern.replace("**/", "")  # "**/" may also stand for no folder
        paths, more = self._files()
        return [p for p in paths if fnmatchcase(p, pattern) or fnmatchcase(p, short)], more

    def _files(self) -> tuple[list[str], bool]:
        """Give the visible files in order, and whether the limit cut the list."""
        found: list[str] = []
        folders = [""]
        entries = 0
        while folders:
            folder = folders.pop()
            try:
                names = sorted(os.listdir(os.path.join(self._root, folder)))
            except OSError:
                continue
            for name in names:
                entries += 1
                if entries > MAX_ENTRIES:
                    return sorted(found), True
                # A name is untrusted text too, and must mean the same file when it comes back.
                if not name.isprintable() or "\\" in name or _is_hidden([name]):
                    continue
                path = f"{folder}/{name}" if folder else name
                full = os.path.join(self._root, path)
                try:
                    mode = os.lstat(full).st_mode
                except OSError:
                    continue
                if _is_link(full):
                    continue
                if stat.S_ISDIR(mode):
                    if name not in _SKIPPED_FOLDERS:
                        folders.append(path)
                elif stat.S_ISREG(mode):
                    found.append(path)
        return sorted(found), False


def _split(path: str) -> list[str]:
    return [part for part in path.replace("\\", "/").split("/") if part not in ("", ".")]


def _same_end(one: str, other: str) -> bool:
    return ("/" + one).endswith("/" + other) or ("/" + other).endswith("/" + one)


def _is_hidden(parts: list[str]) -> bool:
    return any(fnmatchcase(part.lower(), pattern) for part in parts for pattern in _HIDDEN)


def _is_link(full: str) -> bool:
    return os.path.islink(full) or os.path.isjunction(full)


def _read_bytes(full: str) -> bytes:
    before = os.lstat(full)
    if not stat.S_ISREG(before.st_mode):
        raise CodeError("not_a_file")
    if before.st_size > MAX_FILE_BYTES:
        raise CodeError("too_large")
    flags = os.O_RDONLY
    for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, name, 0)
    with os.fdopen(os.open(full, flags), "rb") as file:
        # The file that was checked must be the file that was opened.
        if not os.path.samestat(before, os.fstat(file.fileno())):
            raise CodeError("link")
        data = file.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise CodeError("too_large")
    return data


def _clip(line: str) -> str:
    text = visible(line[:MAX_LINE_CHARS])
    if len(line) > MAX_LINE_CHARS or len(text) > MAX_LINE_CHARS:
        return text[:MAX_LINE_CHARS] + " [cut]"
    return text
