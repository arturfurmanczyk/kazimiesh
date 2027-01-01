"""The fixed rules for a small fix that may go on without a question to the owner.

Plain code, no model. Every rule has a name and must be met; in doubt a rule is not met and the owner
is asked. A rule may refuse too much, never too little: nothing here loosens what other parts refuse.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase

from kazimiesh.core.changes import ReadyChange, is_migration
from kazimiesh.core.settings import AppSettings, is_sensitive
from kazimiesh.core.types import Card, CardKind, CardStatus, Confidence, Risk
from kazimiesh.diagnosis.code import without_line
from kazimiesh.release.gate import ChangedFile, has_migration, needs_owner

MOST_FILES = 3  # of the fix
MOST_TESTS = 2  # new ones beside it
MOST_LINES = 200  # added and removed, with the tests

# Beside the sensitive paths of the settings: money, people, rights, the shape of the data, and what
# builds or sets up the application. Compared with the whole path in lower case.
_ASKS = (
    "*pricing*", "*vat*", "*money*", "*payout*", "*billing*", "*invoice*", "*refund*", "*discount*", "*coupon*", "*cart*", "*order*", "*tax*",
    "*user*", "*customer*", "*account*", "*personal*", "*gdpr*", "*profile*",
    "*people*", "*person*", "*contact*", "*address*", "*employee*", "*staff*",
    "*acl*", "*perm*", "*key*", "*role*", "*token*", "*password*", "*session*", "*cookie*", "*crypt*", "*security*", "*admin*",
    "*schema*", "*models*", "*entit*", "*database*", "*tables*", "*constraint*", "*repositor*",
    "db.*", "*/db.*", "db/*", "*/db/*",
    "*setup.*", "*config*", "*settings*", "*.toml", "*.ini", "*.cfg", "*.y*ml", "*.json", "*.xml", "*.properties",
    "*.bat", "*.cmd", "*.ps1", "*hook*", "*install*", "*build*", "*docker*", "*cron*", "*manage.*", "*vagrant*",
    ".*", "*/.*",
)
# The same in the text of a change, for a plain name such as helpers.py says nothing. Also what runs
# other programs, opens a connection or ends the process: tests prove nothing against such code.
# No list of words is complete: what matters to one application belongs in its `sensitive_paths`.
_TOUCHY = re.compile(
    r"price|pricing|payment|paid|checkout|refund|invoice|discount|(?<!con)currency|billing|iban|(?<!syn)tax|(?<![a-z])vat|money|amount"
    r"|(?<![a-z])fees?(?![a-z])|gross|netto|brutto|kwot|card_?number"
    r"|passw|secret|credential|api_?key|private_?key|token|permission|privilege|auth|admin|login|staff|superuser|(?<![a-z])role|can(?:_|(?-i:[A-Z]))|owner|csrf|@public|forbidden|allowed"
    r"|session|cookie|jwt|(?<![a-z])acl"
    r"|e-?mail|phone|personal|customer|birth|address"
    r"|(?:first|last|full|user)_?name|surname|nazwisk|adres|telefon|request\.(?:body|form|data|json)"
    # What is written to a log is recorded, and may be personal.
    r"|\blog(?:ger|ging)?\b|print\(|audit"
    r"|(?:drop|alter|create|truncate)\s+table|delete\s+from|insert\s+into|update\s+\S+\s+set\b|replace\s+into"
    r"|constraint|models\.|\.delete\(|\.commit\(|\.save\(|create\(|\.update\(|cursor|execute"
    r"|(?:create|drop|alter|add)_(?:table|column|index)"
    r"|requests\.|httpx|urllib|aiohttp|http\.client|curl|fetch\(|smtp"
    r"|unlink|rmtree|\.write|\bos\.|\bsys\.|\bexit\(|\bopen\(|globals|[gs]etattr|\bcompile\("
    r"|\\[ux][0-9a-f{]"  # a letter written as its number hides the word
    r"|subprocess|popen|\beval\b|\bexec|_exit|__import__|importlib|socket|ctypes|pickle"
    r"|(?<![a-z])cen[aęyą]|płatn|platn|hasł|haslo|uprawn|faktur|rabat|klient|urodz|pesel",
    re.IGNORECASE)
# Code that a model writes for an application; what builds and starts one has other names.
_SOURCES = (".py", ".js", ".jsx", ".mjs", ".ts", ".tsx", ".vue", ".svelte", ".php", ".phtml", ".rb", ".go", ".java",
            ".kt", ".cs", ".html", ".css", ".scss")
_POLISH = frozenset("ąćęłńóśźżĄĆĘŁŃÓŚŹŻ")
_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Past:
    """What the database knows, read by `changes.automation`."""

    good_releases: int  # in a row, up to now
    failed_fixes: int  # of the same problem
    # The owner said no to a card or a change of the same problem, took one back or asked for another,
    # or a release of it did not stay.
    refused_before: bool
    decided_by_owner: bool  # yes, no or later, to this card
    review_rejections: int | None  # of this change on its way; None: not known


Rules = Mapping[str, bool]


def card_rules(app: AppSettings, card: Card, past: Past) -> Rules:
    draft = card.draft
    files = named_files(card)
    return ask_all({
        **_of_card(app, card, past),
        "waits_for_an_answer": lambda: card.status == CardStatus.OPEN and not past.decided_by_owner,
        "few_files": lambda: 1 <= len(files) <= MOST_FILES,
    })


def change_rules(
    app: AppSettings, card: Card, change: ReadyChange, files: Sequence[ChangedFile], patch: str, past: Past,
    is_test: Callable[[str], bool],
) -> Rules:
    """`files` and `patch` come from git, `is_test` from the settings of the workshop."""
    tests = [file for file in files if file.added and is_test(file.path)]
    fixed = [file for file in files if file not in tests]
    return ask_all({
        **_of_card(app, card, past),
        "in_repair": lambda: (card.status == CardStatus.IN_REPAIR and not card.release_day
                              and not card.release_version),
        "tested_and_reviewed": lambda: change.releasable,
        "reviewer_never_objected": lambda: past.review_rejections == 0,
        "low_risk_of_the_change": lambda: change.risk == Risk.LOW,
        "few_files": lambda: 1 <= len(fixed) <= MOST_FILES and len(tests) <= MOST_TESTS,
        "only_files_of_the_card": lambda: {file.path for file in fixed} <= named_files(card),
        "no_migration": lambda: not has_migration(change, files),
        "plain_files": lambda: not any(needs_owner(app, file) or _asks(app, file.path) for file in files),
        "few_lines": lambda: 1 <= _changed_lines(patch) <= MOST_LINES,
        "plain_text": lambda: plain_text(patch),
    })


def _of_card(app: AppSettings, card: Card, past: Past) -> dict[str, Callable[[], bool]]:
    draft = card.draft
    return {
        "enough_good_releases": lambda: past.good_releases >= max(app.automatic.after_releases, 1),
        # A card that asks for data makes the application record more, and that may be personal.
        "removes_a_known_cause": lambda: card.app_id == app.id and card.draft.kind == CardKind.FIX,
        "low_risk_of_the_card": lambda: card.draft.risk == Risk.LOW,
        "sure_of_the_cause": lambda: card.draft.confidence in (Confidence.MEDIUM, Confidence.HIGH),
        "first_fix_of_the_problem": lambda: past.failed_fixes == 0 and not past.refused_before,
        # Also when the owner said yes to the card: what it is about still waits with the change.
        "plain_files_of_the_card": lambda: not any(
            needs_owner(app, ChangedFile(path)) or _asks(app, path) for path in named_files(card)),
        "plain_text_of_the_card": lambda: plain_text("\n".join((draft.cause or "", draft.fix))),
    }


def named_files(card: Card) -> set[str]:
    """The files of the list that code adds to a card, and the place of the cause."""
    names = {line[2:].split(" (")[0].strip() for line in card.draft.fix.splitlines() if line.startswith("- ")}
    return (names | {without_line(card.draft.cause_location or "")}) - {""}


def plain_text(text: str) -> bool:
    """Python reads some other letters as the Latin ones, and others only look like them."""
    if "\0" in text or any(char.isalpha() and not char.isascii() and char not in _POLISH for char in text):
        return False
    return not _TOUCHY.search(unicodedata.normalize("NFKC", text))


def asks_by_name(app: AppSettings, path: str) -> bool:
    """Whether the path alone says that the owner decides."""
    name = path.replace("\\", "/").lower()
    return (not name.isascii() or is_sensitive(path, app) or is_migration(path)
            or any(fnmatchcase(name, pattern) for pattern in _ASKS))


def _asks(app: AppSettings, path: str) -> bool:
    return asks_by_name(app, path) or not path.replace("\\", "/").lower().endswith(_SOURCES)


def _changed_lines(patch: str) -> int:
    """Count the lines within hunks, by the lengths their headers give: a text may look like a header."""
    count = old = new = 0
    for line in patch.split("\n"):
        if old > 0 or new > 0:
            count += line[:1] in ("+", "-")
            old -= line[:1] in ("-", " ")
            new -= line[:1] in ("+", " ")
        elif found := re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line):
            old, new = (1 if size is None else int(size) for size in found.groups())
    return count


changed_lines = _changed_lines  # the rules of ideas count the same way


def ask_all(rules: Mapping[str, Callable[[], bool]]) -> Rules:
    """Ask every rule, so that the record shows them all. One that breaks is not met."""
    met = {}
    for name, rule in rules.items():
        try:
            met[name] = rule() is True
        except Exception as error:
            _log.error("rule failed: %s, %s", name, type(error).__name__)
            met[name] = False
    return met
