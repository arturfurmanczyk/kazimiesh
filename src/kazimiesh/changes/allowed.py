"""What may change in an idea that nobody looked at before it started.

A list of what is allowed, not of what is forbidden: there are too many ways for a page to send
something out or to hide something. Whatever is not surely one of these asks the owner.
"""

from __future__ import annotations

import html
import re
import unicodedata
from pathlib import Path, PurePosixPath

_PAGES = (".html", ".htm", ".jinja", ".jinja2", ".j2", ".twig", ".mustache", ".hbs")
STYLES = (".css", ".scss", ".sass", ".less")
_TEXTS = (".po", ".pot", ".ftl", ".strings", ".md", ".txt")

_TAG = re.compile(
    r"</?(?:p|span|strong|em|b|i|h[1-6]|ul|ol|li|br|div)"
    r"(?:\s+(?:class|id)\s*=\s*(?:\"[\w -]*\"|'[\w -]*'))*\s*/?>", re.IGNORECASE)
_ADDRESS = re.compile(r"//|http|www\.|mailto:|tel:|javascript:|vbscript:|data:", re.IGNORECASE)
# What code, template syntax and markup are made of, and prose can do without.
_CODE = re.compile(r"[<>{}\[\]()=;`$\\|@]")

_PROPERTY = re.compile(
    r"color|background-color|(?:margin|padding)(?:-(?:top|right|bottom|left))?|gap|border(?:-[a-z]+)*"
    r"|text-align|font-weight|line-height|(?:max-|min-)?(?:width|height)|(?:flex|grid|align|justify)(?:-[a-z]+)*")
_SIZE = re.compile(r"(?:max-|min-)?(?:width|height)|line-height|(?:flex|grid)(?:-[a-z]+)*")
_VALUE = re.compile(r"[A-Za-z0-9 #.,%+*/()!'\"_-]*")
_FUNCTIONS = frozenset({"rgb", "rgba", "hsl", "hsla", "calc", "var", "min", "max", "clamp"})
_NUMBER = re.compile(r"(?<![\w#.-])(-?(?:\d+(?:\.\d*)?|\.\d+))")
_CLEAR = re.compile(r"transparent|(?:rgb|hsl)a?\([^)]*[,/]\s*0*\.?0+%?\s*\)|#(?:[0-9a-f]{3}0|[0-9a-f]{6}00)(?![0-9a-f])",
                    re.IGNORECASE)
_FAR = 1000  # a length from which a thing may well be moved off the screen

# A multi-line tag, comment or piece of template code would make of a plain line a part of it.
_CUT = re.compile(r"<[A-Za-z/!?%][^<>]*\n|<!--(?:(?!-->).)*\n"
                  r"|\{%(?:(?!%\}).)*\n|\{\{(?:(?!\}\}).)*\n|\{#(?:(?!#\}).)*\n", re.DOTALL)
_CODE_BLOCK = re.compile(r"<\s*(?:script|style)", re.IGNORECASE)

_PO = re.compile(r"(?:(?:msgid|msgid_plural|msgctxt|msgstr(?:\[\d\])?)\s+)?\"(.*)\"")
_STRINGS = re.compile(r"\"(.*?)\"\s*=\s*\"(.*)\"\s*;")
_FTL = re.compile(r"[\w.-]+\s*=(.*)")

_LOCALE_FOLDERS = frozenset({"locale", "locales", "i18n", "lang", "translations"})
_LANGUAGE = re.compile(r"(?:en|pl)(?:[_-][A-Za-z]{2})?")


def changed(patch: str) -> list[tuple[str | None, str]]:
    """Give every added and removed line with the path of its file; None: the patch does not say."""
    lines, path, header = [], None, False
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            path, header = None, True
        elif line.startswith("@@"):
            header = False
        elif header:
            if line.startswith(("--- a/", "+++ b/")):
                path = line[6:].rstrip("\t")
        elif line.startswith(("+", "-")):
            lines.append((path, line))
    return lines


def plain_change(patch: str, clone: Path) -> bool:
    """Whether every added and removed line is surely only words or looks."""
    pages = set()
    for path, line in changed(patch):
        if path is None or not _plain_line(path, line[1:].removesuffix("\r")):
            return False
        if path.lower().endswith(_PAGES):
            pages.add(path)
    return all(_whole(clone / path) for path in pages)


def known_language(path: str) -> bool:
    """False for a translation into a language other than those of the panel: the owner may not read it."""
    file = PurePosixPath(path)
    folders = {part.lower() for part in file.parts[:-1]}
    if not (folders & _LOCALE_FOLDERS or file.suffix.lower() in (".po", ".pot", ".ftl", ".strings")):
        return True
    names = [*file.parts[:-1], file.stem, *file.stem.split("."), re.split(r"[._]", file.stem)[-1]]
    return any(_LANGUAGE.fullmatch(name) for name in names)


def _whole(page: Path) -> bool:
    """Whether a line of this page can be read on its own: no code in it, no tag or comment cut in two."""
    try:
        if page.is_symlink():
            return False
        text = page.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except FileNotFoundError:
        return True  # removed as a whole, and every line of it was judged
    except (OSError, UnicodeDecodeError):
        return False
    return not _CODE_BLOCK.search(text) and not _CUT.search(text)


def _plain_line(path: str, line: str) -> bool:
    if not line.strip():
        return True
    read = unicodedata.normalize("NFKC", html.unescape(line))
    if "�" in read or not all(c.isprintable() or c in " \t\xa0" for c in read):
        return False
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in STYLES:
        return _plain_style(read)
    if suffix in _PAGES:
        return not read.lstrip().startswith(("%", "#")) and _plain_words(read)
    if suffix not in _TEXTS:
        return False
    if suffix in (".po", ".pot"):
        found = _PO.fullmatch(read.strip())
        parts = found and found.groups()
    elif suffix == ".strings":
        found = _STRINGS.fullmatch(read.strip())
        parts = found and found.groups()
    elif suffix == ".ftl":
        found = _FTL.fullmatch(read.rstrip())
        parts = found.groups() if found else (read,)
    else:
        parts = (read,)
    return parts is not None and all(_plain_words(part) for part in parts)


def _plain_words(text: str) -> bool:
    return not _ADDRESS.search(text) and not _CODE.search(_TAG.sub("", text))


def _plain_style(line: str) -> bool:
    return all(_plain_declaration(part.strip()) for part in line.split(";") if part.strip())


def _plain_declaration(declaration: str) -> bool:
    name, colon, value = declaration.partition(":")
    name, value = name.strip().lower(), value.strip()
    if not (colon and value and _PROPERTY.fullmatch(name) and _VALUE.fullmatch(value)) or "//" in value:
        return False
    if "/*" in value or "*/" in value:
        return False
    if any(found.lower() not in _FUNCTIONS for found in re.findall(r"([A-Za-z-]*)\(", value)):
        return False
    if _CLEAR.search(value):
        return False
    numbers = [float(found) for found in _NUMBER.findall(value)]
    if any(abs(number) >= _FAR for number in numbers if not name.endswith("color") and name != "font-weight"):
        return False
    if _SIZE.fullmatch(name) and any(number <= 0 for number in numbers):
        return False
    return not (name.startswith("margin") and any(number < 0 for number in numbers))
