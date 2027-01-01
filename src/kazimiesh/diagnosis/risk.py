"""The risk of a fix, set by code. What the model says can only raise it."""

import posixpath
import re
import unicodedata
from collections.abc import Iterable
from fnmatch import fnmatchcase

from kazimiesh.core.settings import AppSettings, is_closed, is_sensitive
from kazimiesh.core.types import Risk
from kazimiesh.diagnosis.code import CodeReader, without_line

_ORDER = (Risk.LOW, Risk.MEDIUM, Risk.HIGH)

_WORD = re.compile(r"[\w.@+\\/-]+")
_ESCAPE = re.compile(r"\\u[0-9a-f]{4,6}")
_PLAIN_PATH = re.compile(r"[A-Za-z0-9_.@+\\/-]+")
_FILE_END = re.compile(
    r"\.(py|pyi|js|jsx|mjs|cjs|ts|tsx|vue|svelte|go|rb|php|java|kt|kts|scala|cs|fs|rs|c|h|cc|cpp|hpp|swift"
    r"|sql|ya?ml|json|toml|ini|cfg|conf|xml|html?|css|scss|sh|bash|ps1|bat|md|txt|env|lock|tf|gradle)$",
    re.IGNORECASE,
)
# Polish text puts an ending on a file name, as in "checkout.py-owym".
_ENDING = re.compile(r"(.*\.[A-Za-z0-9]+)-[a-ząćęłńóśźż]+")
# Taken away before a word of Polish text is checked for being plain: what is left must still be
# ordinary characters, so a letter of another alphabet is still found.
_POLISH = str.maketrans("", "", "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
# Words about what must not go wrong quietly: money, people, permissions, the law and deleting. Only for
# ideas, whose texts are all there is to judge before anything is built. Polish words change their ends,
# so these are stems; each must start a word, and short ones name their ends, or "ustawienia" would
# read as a law and "centrum" as a price. Written without Polish letters, as people often type.
_SENSITIVE_WORDS = re.compile(r"(?<![a-z0-9])(?:" + "|".join((
    # prices and payments
    r"pric(?:e|es|ed|ing|elist)(?![a-z])", r"discount", r"refund", r"invoic", r"billing", r"subscri(?:be|ption)",
    r"pay(?:s|ment|ments|ing|able|out|outs|wall)?(?![a-z])", r"paid(?![a-z])", r"charg(?:e|es|ed|ing)(?![a-z])",
    r"fees?(?![a-z])", r"vat(?![a-z])", r"tax(?:es)?(?![a-z])", r"currency", r"credit card",
    r"cen(?:a|y|e|ie|om|ami|ach|nik[a-z]*|ow[a-z]*)?(?![a-z])", r"(?:prze|wy)cen", r"rabat", r"platn",
    r"(?:o|za|wy|do|przed|prze)plat", r"(?:za|o|wy|do)?plac(?:ic|i|isz|imy|icie|ony|one|enie|a[cm])(?![a-z])",
    r"(?:za|o|wy|do)plac(?![a-z])", r"faktur", r"przelew", r"pieniad", r"pieniedz", r"abonament", r"subskrypcj", r"prowizj", r"podat(?:ek|k)",
    # personal data, consent and permissions
    r"personal (?:data|information|details)", r"e-?mail address", r"home address", r"phone number", r"gdpr",
    r"priva(?:cy|te data)", r"password", r"consent", r"cookie", r"permission", r"privilege", r"authori[sz]",
    r"access rights?(?![a-z])", r"user roles?(?![a-z])", r"admin(?:istrator)?s?(?![a-z])",
    r"dan(?:e|ych|ymi) (?:osob|klient|uzytkownik)", r"rodo(?![a-z])", r"prywatnos", r"pesel", r"hasl",
    r"numer[a-z]* telefon", r"zgod(?:a|y|e|ie|om|ami|ach)?(?![a-z])", r"ciastecz", r"uprawni", r"pozwoleni",
    r"administrator",
    # legal texts
    r"legal", r"terms of (?:use|service)", r"terms and conditions", r"licen[cs]", r"warranty", r"disclaimer",
    r"liabilit", r"contract(?:s)?(?![a-z])", r"regulamin", r"prawn(?:y|a|e|ych|ym|ymi|ie|ik[a-z]*|icz[a-z]*)?(?![a-z])",
    r"ustaw(?:a|y|ie|e|om|ami|ach)(?![a-z])", r"licencj", r"gwarancj", r"umow(?:a|y|e|ie|om|ami|ach)(?![a-z])",
    # deleting
    r"delet", r"remov(?:e|es|ed|ing|al)(?![a-z])", r"eras(?:e|es|ed|ing|ure)(?![a-z])", r"purg", r"wipe",
    r"usun", r"usuw", r"(?:s)?kasow", r"wymaz",
)) + ")")
_NO_POLISH = str.maketrans("ąćęłńóśźż", "acelnoszz")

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
    language: str = "en",
) -> Risk:
    """`files` are the cause and all named files; files mentioned only in `texts` count as well.

    Names may be written loosely, by mistake or on purpose. In doubt the risk is high."""
    if changes_existing_test:
        return Risk.HIGH
    index = reader.index()
    existing: set[str] = set()
    for path in {*files, *_paths_in(texts)}:
        path = without_line(path.strip(" \t`'\""))
        found = index.meant(path)
        # None: a hidden file is a secret, and in a list that was cut anything could be there.
        if found is None or _sensitive(path, app):
            return Risk.HIGH
        # A name of no file must be the plain name of a new one, or it hides what is meant.
        if not found and not _PLAIN_PATH.fullmatch(path) and not _prose(path, language):
            return Risk.HIGH
        existing.update(found)
    for name in _names_in(texts):
        found = index.module(name)
        # Letters of another alphabet may look like the Latin ones of a real name.
        if found is None or not (name.isascii() or (not found and _prose(name, language))):
            return Risk.HIGH
        existing.update(found)
    if any(is_test(file) or _sensitive(file, app) for file in existing):
        return Risk.HIGH
    return max(Risk.LOW, opinion, key=_ORDER.index)


def names_sensitive_words(texts: Iterable[str]) -> bool:
    """Whether a text speaks of something whose change is never a low risk."""
    for text in texts:
        plain = "".join(c for c in unicodedata.normalize("NFC", text) if c.isprintable() or c.isspace())
        if _SENSITIVE_WORDS.search(" ".join(plain.lower().translate(_NO_POLISH).split())):
            return True
    return False


def names_guarded(app: AppSettings, files: Iterable[str], texts: Iterable[str]) -> bool:
    """Whether a file, or a path written in a text, is sensitive or closed. Needs no code to look at, and
    so tells less than `decide_risk`: only what is named as a path."""
    paths = {without_line(path.strip(" \t`'\"")) for path in (*files, *_paths_in(texts))}
    return any(_sensitive(path, app) or is_closed(path, app) for path in paths if path)


def files_named(reader: CodeReader, texts: Iterable[str]) -> set[str] | None:
    """The files that texts name, however loosely; None when this cannot be told."""
    index, named = reader.index(), set()
    for found in (*map(index.meant, _paths_in(texts)), *map(index.module, _names_in(texts))):
        if found is None:
            return None
        named.update(found)
    return named


def _prose(word: str, language: str) -> bool:
    """Say whether this is a word of Polish text, such as "błąd/wyjątek", and no file."""
    return (language == "pl" and not _FILE_END.search(word)
            and _PLAIN_PATH.fullmatch(word.translate(_POLISH) or "x") is not None)


def _sensitive(path: str, app: AppSettings) -> bool:
    plain = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    return is_sensitive(path, app) or is_sensitive(plain, app)


def is_test(path: str) -> bool:
    *folders, name = path.replace("\\", "/").lower().split("/")
    return not _TEST_FOLDERS.isdisjoint(folders) or any(fnmatchcase(name, p) for p in _TEST_NAMES)


def _words(texts: Iterable[str]) -> set[str]:
    """Give the words that may be names, also without the signs around them that mark a text."""
    words: set[str] = set()
    for text in texts:
        # Read it also without invisible characters, which `visible` may have written as escapes.
        joined = _ESCAPE.sub("", "".join(c for c in text if c.isprintable() or c.isspace()))
        for word in (*_WORD.findall(text), *_WORD.findall(joined)):
            words |= {word.rstrip("."), word.strip("_@+-").rstrip(".")}
            ended = _ENDING.fullmatch(word.rstrip("."))
            if ended:
                words.add(ended[1])
    return words


def _is_path(word: str) -> bool:
    return "/" in word or "\\" in word or bool(_FILE_END.search(word))


def _paths_in(texts: Iterable[str]) -> set[str]:
    return {word for word in _words(texts) if _is_path(word) and word.strip("/\\")}


def _names_in(texts: Iterable[str]) -> set[str]:
    """Names in code: with a dot, or with "_" as test_cart. Single plain words mean too much."""
    return {word for word in _words(texts) if "/" not in word and "\\" not in word and word.strip("._")
            and ("." in word or "_" in word)}
