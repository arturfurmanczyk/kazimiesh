"""Read-only access to a copy of an application's code.

The paths come from a model that has read untrusted text, and the files are other people's.
Nothing here runs a program, follows a link or leaves the root folder. Errors carry only a code.
"""

import os
import re
import stat
import time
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
MAX_SECONDS = 10  # for one list or search; what was found until then is given as incomplete

# Compared in lower case with every part of a path, so a hidden folder hides all that is in it.
_HIDDEN = (
    ".git", ".hg", ".svn", ".ssh", ".gnupg", ".aws", ".docker", ".kube",
    ".env*", "*.env", "*.env.*",
    "*.pem", "*.key", "*.crt", "*.cer", "*.der", "*.csr", "*.p7b", "*.p8", "*.p12", "*.pfx",
    "*.jks", "*.keystore", "*.kdbx", "*.ppk", "*.gpg", "*.asc",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*",
    ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".htpasswd", ".git-credentials",
    "credentials", "credentials.*", "secrets.y*ml", "secrets.json", "secrets.toml",
)
# Not secret, only other people's libraries: left out of lists and searches, but readable.
_SKIPPED_FOLDERS = {"node_modules", "__pycache__", ".venv", "venv"}
_KEY_HEADER = re.compile(rb"-----BEGIN [A-Z0-9 ]{0,30}PRIVATE KEY(?: BLOCK)?-----")
_KEY_WINDOW = 1000
_KEY_FIELDS = re.compile(rb"(?:Proc-Type|DEK-Info|Version|Comment|Hash|Charset):[^\n\"']*")
_KEY_FILLER = re.compile(rb"[^A-Za-z0-9.,:;=_\[\]{}<>!?&%@-]+")
_KEY_BODY = re.compile(rb"[A-Za-z0-9]{40,}")

# The name of a new file must be plain: no other alphabets that look like Latin, no patterns.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_.@+-]*[A-Za-z0-9_]")
_LINE_NUMBER = re.compile(r"(?::[0-9]+){1,2}\Z")


@dataclass(frozen=True)
class Hiding:
    """What no model may see: the names of secrets, and what the owner hides in the settings."""

    hidden: tuple[str, ...] = ()  # patterns for a path from the root; what is below is hidden too
    shown: tuple[str, ...] = ()   # full paths of ordinary code with the name of a secret
    visible: tuple[str, ...] = ()  # when given, only these paths and what is below them are not hidden

    @classmethod
    def of(cls, app) -> "Hiding":
        """Take it from the settings of an application."""
        return cls(app.hidden_paths, app.shown_paths, app.visible_paths)

    def _patterns(self) -> list[str]:
        """Only * and ? are signs: folders are really called [name]. "**/" may also stand for no folder."""
        given = [pattern.lower().replace("[", "[[]") for pattern in self.hidden]
        return given + [pattern.replace("**/", "") for pattern in given if "**/" in pattern]

    def hides(self, parts: list[str], *, folder: bool = False) -> bool:
        """`folder` is for a folder, which is also open when it is on the way to a visible path."""
        path = "/".join(parts)
        if self.visible and not any(
            _is_below(path, visible) or (folder and (not path or _is_below(visible, path))) for visible in self.visible
        ):
            return True
        return self.hides_name(parts)

    def hides_name(self, parts: list[str]) -> bool:
        """The same without the visible paths, for a name that may not be a whole path."""
        path = "/".join(parts).lower()
        if self.hidden:
            ends = [n for n, char in enumerate(path) if char == "/"] + [len(path)]
            if any(fnmatchcase(path[:end], pattern) for pattern in self._patterns() for end in ends):
                return True
        # A folder on the way to a shown file is open; the other files in it are still judged by name.
        if any(f"{shown.lower()}/".startswith(f"{path}/") for shown in self.shown):
            return False
        return _is_hidden(parts)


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


# Letters and signs that count as printable but show nothing, some of them allowed inside a name.
_UNSEEN = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0e\uffa0\U0001d173-\U0001d17a"
    "\U000e0000-\U000e0fff]"
)
_EMOJI_SIGN = "\ufe0f"  # stands after many an emoji in honest text


def is_unseen(char: str) -> bool:
    return _UNSEEN.match(char) is not None


def is_secret_name(path: str) -> bool:
    """Say whether a file is a secret by its name, so that no model may see it."""
    return _is_hidden(_split(path))


def visible(text: str, *, emoji: bool = True) -> str:
    """Write control, invisible and direction characters as escapes, so that nothing can hide.

    `emoji` leaves the unseen sign that follows many of them."""
    return "".join(
        char if char == "\t" or (char.isprintable() and not is_unseen(char) and (emoji or char != _EMOJI_SIGN)) else f"\\u{ord(char):04x}" for char in text
    )


def canonical(path: str) -> str:
    """Write a path the one way that CodeReader uses in its results."""
    return "/".join(_split(path))


def without_line(path: str) -> str:
    """Take the line number from the end of a place such as shop/cart.py:7."""
    return _LINE_NUMBER.sub("", path)


class FileIndex:
    """The files of an application, found by names that people and models write loosely."""

    def __init__(self, files: list[str], more: bool, hiding: Hiding = Hiding()):
        self._hiding = hiding
        self._files = files
        self._more = more
        self._by_path: dict[str, list[str]] = {}
        self._by_name: dict[str, list[str]] = {}
        self._by_stem: dict[str, list[str]] = {}
        self._folders: dict[str, list[str]] = {}
        self._folders_by_name: dict[str, set[str]] = {}
        for file in files:
            path = file.casefold()
            folder, _, name = path.rpartition("/")
            self._by_path.setdefault(path, []).append(file)
            self._by_name.setdefault(name, []).append(file)
            self._by_stem.setdefault(name.rpartition(".")[0] or name, []).append(file)
            while folder:
                self._folders.setdefault(folder, []).append(file)
                self._folders_by_name.setdefault(folder.rpartition("/")[2], set()).add(folder)
                folder = folder.rpartition("/")[0]

    def meant(self, path: str) -> list[str] | None:
        """Give the files that a path, a folder or a pattern may mean.

        The full name of a file or folder means just that; otherwise everything fits that has the same
        end. None: this cannot be told, because the path is hidden or there are too many files."""
        parts = [p.casefold() for p in _split(without_line(path.strip(" \t`'\""))) if p != ".."]
        wanted = "/".join(parts)
        if not wanted:
            return []
        if self._hiding.hides_name(parts):
            return None
        exact = self._by_path.get(wanted) or self._folders.get(wanted)
        if exact:
            return exact
        if self._more:
            return None
        if any(char in wanted for char in "*?["):
            found = [f for f in self._files if fnmatchcase("/" + f.casefold(), "*/" + wanted)]
            if found:
                return found
        found = [f for f in self._by_name.get(parts[-1], ()) if _same_end(f.casefold(), wanted)]
        found += [*self._without_ending(wanted), *self._in_folder(wanted)]
        visible = self._hiding.visible
        if not found and visible and "." in parts[-1] and not any(_is_below(wanted, v.casefold()) for v in visible):
            return None  # it may be a file that is not shown
        return found

    def module(self, name: str) -> list[str] | None:
        """Give the files that a name in code such as shop.auth.check or self.auth may come from.

        None: this cannot be told, because there are too many files."""
        if self._more:
            return None
        parts = name.casefold().split(".")
        found: list[str] = []
        for start in range(len(parts)):
            for end in range(len(parts), start, -1):
                wanted = "/".join(parts[start:end])
                here = self._without_ending(wanted) or self._in_folder(wanted)
                if here:
                    found.extend(here)
                    break
        return found

    def _without_ending(self, wanted: str) -> list[str]:
        files = self._by_stem.get(wanted.rpartition("/")[2], ())
        return [f for f in files if _same_end(f.casefold().rpartition(".")[0], wanted)]

    def _in_folder(self, wanted: str) -> list[str]:
        folders = self._folders_by_name.get(wanted.rpartition("/")[2], ())
        return [f for folder in folders if _same_end(folder, wanted) for f in self._folders[folder]]


class CodeReader:
    """Reads the files under one root folder and shows everything except links, secrets and large files.

    Known limit: secrets are recognised by the names of files and by the form of private keys. A
    password or token written in an ordinary source file is shown, and so is sent to the model."""

    def __init__(self, root: Path, hiding: Hiding = Hiding()):
        self._hiding = hiding
        if not Path(root).is_absolute():
            raise CodeError("root_not_absolute")
        try:
            self._root = Path(root).resolve(strict=True)
        except OSError:
            raise CodeError("root_missing") from None
        if not self._root.is_dir():
            raise CodeError("root_not_a_folder")

    def list_files(self, pattern: str) -> FileList:
        paths, more = self._matching(pattern, time.monotonic() + MAX_SECONDS)
        return FileList(tuple(paths[:MAX_LISTED]), more or len(paths) > MAX_LISTED)

    def read(self, path: str, first_line: int, last_line: int) -> Excerpt:
        name, _ = self._find(path)
        if not name:
            raise CodeError("not_a_file")
        lines, _ = self._lines(name.split("/"))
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
        deadline = time.monotonic() + MAX_SECONDS
        paths, more = self._matching(pattern, deadline)
        hits: list[Hit] = []
        room = MAX_SEARCH_BYTES
        for path in paths:
            if time.monotonic() > deadline:
                return SearchResult(tuple(hits), True)
            try:
                # The list has just been made and has no links; opening checks this once more.
                lines, size = self._lines(path.split("/"))
            except CodeError:
                continue
            room -= size
            for number, line in enumerate(lines, 1):
                if text in line:
                    if len(hits) == MAX_HITS:
                        return SearchResult(tuple(hits), True)
                    hits.append(Hit(path, number, _clip(line)))
            if room < 0:
                return SearchResult(tuple(hits), True)
        return SearchResult(tuple(hits), more)

    def index(self) -> FileIndex:
        return FileIndex(*self._files(time.monotonic() + MAX_SECONDS), self._hiding)

    def files_meant(self, paths: Iterable[str]) -> dict[str, list[str] | None]:
        """Give for each loosely written path the files it may mean, as FileIndex.meant does."""
        index = self.index()
        return {path: index.meant(path) for path in paths}

    def place(self, path: str) -> str:
        """Say what a path of a planned change is: an existing "file", a "new" one in an existing
        folder, or a "hidden" one, which may exist or not. Raises CodeError for anything else."""
        try:
            _, full = self._find(path)
        except CodeError as error:
            parts = _split(path)
            if str(error) == "hidden" and all(map(_PLAIN_NAME.fullmatch, parts)):
                return "hidden"
            if str(error) != "not_found" or not _PLAIN_NAME.fullmatch(parts[-1]):
                raise
            _, folder = self._find("/".join(parts[:-1]))
            try:
                names = os.listdir(folder)
            except OSError:
                raise CodeError("not_found") from None
            if parts[-1].casefold() in map(str.casefold, names):
                raise CodeError("other_name") from None
            if self._hiding.hides(parts):
                return "hidden"
            return "new"
        if not os.path.isfile(full):
            raise CodeError("not_a_file")
        return "file"

    def _find(self, path: str) -> tuple[str, str]:
        if path.startswith(("/", "\\")) or PureWindowsPath(path).drive:
            raise CodeError("outside")
        parts = _split(path)
        if ".." in parts:
            raise CodeError("outside")
        if self._hiding.hides(parts, folder=True):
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
        if self._hiding.hides(parts, folder=os.path.isdir(full)):
            raise CodeError("hidden")
        return "/".join(parts), full

    def _lines(self, parts: list[str]) -> tuple[list[str], int]:
        """Give the lines of a file and its size."""
        try:
            data = _read_bytes(str(self._root), parts)
        except OSError:
            raise CodeError("unreadable") from None
        if b"\0" in data:
            raise CodeError("not_text")
        if holds_private_key(data):
            raise CodeError("hidden")
        # Only "\n" ends a line, as in the traces that give line numbers.
        lines = data.decode("utf-8-sig", errors="replace").split("\n")
        if lines[-1] == "":
            lines.pop()
        return [line.removesuffix("\r") for line in lines], len(data)

    def _matching(self, pattern: str, deadline: float) -> tuple[list[str], bool]:
        if not pattern or len(pattern) > MAX_QUERY_CHARS:
            raise CodeError("bad_pattern")
        pattern = pattern.replace("\\", "/").removeprefix("./")
        short = pattern.replace("**/", "")  # "**/" may also stand for no folder
        paths, more = self._files(deadline)
        return [p for p in paths if fnmatchcase(p, pattern) or fnmatchcase(p, short)], more

    def _files(self, deadline: float) -> tuple[list[str], bool]:
        """Give the visible files in order, and whether a limit cut the list."""
        found: list[str] = []
        folders: list[list[str]] = [[]]
        entries = 0
        while folders:
            folder = folders.pop()
            if time.monotonic() > deadline:
                return sorted(found), True
            try:
                names = _list_folder(str(self._root), folder)
            except OSError:
                continue
            for name, is_folder in names:
                entries += 1
                if entries > MAX_ENTRIES:
                    return sorted(found), True
                # A name is untrusted text too, and must mean the same file when it comes back.
                if not name.isprintable() or "\\" in name or self._hiding.hides([*folder, name], folder=is_folder):
                    continue
                if not is_folder:
                    found.append("/".join([*folder, name]))
                elif name not in _SKIPPED_FOLDERS:
                    folders.append([*folder, name])
        return sorted(found), False


def _split(path: str) -> list[str]:
    return [part for part in path.replace("\\", "/").split("/") if part not in ("", ".")]


def _is_below(path: str, folder: str) -> bool:
    """Whether a path is this folder or something in it."""
    return f"{path}/".startswith(f"{folder}/")


def _same_end(one: str, other: str) -> bool:
    return ("/" + one).endswith("/" + other) or ("/" + other).endswith("/" + one)


def _is_hidden(parts: list[str]) -> bool:
    return any(fnmatchcase(part.lower(), pattern) for part in parts for pattern in _HIDDEN)


def _is_link(full: str) -> bool:
    return os.path.islink(full) or os.path.isjunction(full)


def holds_private_key(data: bytes) -> bool:
    """Find a real key, also indented, inside a string or split over quoted lines. Code that only
    mentions the header is not a key."""
    for header in _KEY_HEADER.finditer(data):
        body = data[header.end() : header.end() + _KEY_WINDOW]
        body = body.replace(b"\\n", b"\n").replace(b"\\r", b"\n")
        body = _KEY_FILLER.sub(b"", _KEY_FIELDS.sub(b"", body))
        for run in _KEY_BODY.findall(body):
            if re.search(rb"[0-9]", run) and re.search(rb"[A-Z]", run) and re.search(rb"[a-z]", run):
                return True
    return False


# Between a check and the opening another process could put a link in place of a folder. Where the
# system can open a file relative to an open folder, every part is opened by itself without following
# links. Elsewhere, on Windows, the real path of what was opened is compared with the expected one.
_BY_PARTS = os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW")


def _open_by_parts(root: str, parts: list[str], *, folder: bool) -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    current = os.open(root, flags | os.O_DIRECTORY)
    for number, part in enumerate(parts, 1):
        is_folder = folder or number < len(parts)
        try:
            following = os.open(part, flags | (os.O_DIRECTORY if is_folder else 0), dir_fd=current)
        finally:
            os.close(current)
        current = following
    return current


def _list_folder(root: str, parts: list[str]) -> list[tuple[str, bool]]:
    """Give the names in a folder in order, each with whether it is a folder. Links are left out."""
    full = os.path.join(root, *parts)
    if _BY_PARTS:
        opened = _open_by_parts(root, parts, folder=True)
        try:
            with os.scandir(opened) as entries:
                return _kinds(entries)
        finally:
            os.close(opened)
    if os.path.normcase(os.path.realpath(full, strict=True)) != os.path.normcase(full):
        raise OSError("not the expected folder")
    with os.scandir(full) as entries:
        return _kinds(entries)


def _kinds(entries: Iterable[os.DirEntry]) -> list[tuple[str, bool]]:
    found = []
    for entry in entries:
        try:
            if entry.is_symlink() or entry.is_junction():
                continue
            if entry.is_dir(follow_symlinks=False):
                found.append((entry.name, True))
            elif entry.is_file(follow_symlinks=False):
                found.append((entry.name, False))
        except OSError:
            continue
    return sorted(found)


def _read_bytes(root: str, parts: list[str]) -> bytes:
    if _BY_PARTS:
        opened = _open_by_parts(root, parts, folder=False)
    else:
        full = os.path.join(root, *parts)
        if not stat.S_ISREG(os.lstat(full).st_mode):
            raise CodeError("not_a_file")
        opened = os.open(full, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        if not _BY_PARTS and os.path.normcase(_real_path(opened)) != os.path.normcase(full):
            raise CodeError("link")
        status = os.fstat(opened)
        if not stat.S_ISREG(status.st_mode):
            raise CodeError("not_a_file")
    except BaseException:
        os.close(opened)
        raise
    with os.fdopen(opened, "rb") as file:
        data = b"" if status.st_size > MAX_FILE_BYTES else file.read(MAX_FILE_BYTES + 1)
    if max(status.st_size, len(data)) > MAX_FILE_BYTES:
        raise CodeError("too_large")
    return data


def _real_path(opened: int) -> str:
    """Return the path that Windows gives for an open file."""
    import ctypes
    import msvcrt

    ask = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
    ask.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32)
    ask.restype = ctypes.c_uint32
    buffer = ctypes.create_unicode_buffer(32_768)
    if not 0 < ask(msvcrt.get_osfhandle(opened), buffer, len(buffer), 0) < len(buffer):
        raise OSError("the real path is unknown")
    path = buffer.value
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path.removeprefix("\\\\?\\")


def _clip(line: str) -> str:
    text = visible(line[:MAX_LINE_CHARS])
    if len(line) > MAX_LINE_CHARS or len(text) > MAX_LINE_CHARS:
        return text[:MAX_LINE_CHARS] + " [cut]"
    return text
