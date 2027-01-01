"""The full loop on the invented shop: real git and real tests, but a scripted model and an invented
server. Everything stays in one folder."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.demo.model import REVIEWER, WRITER, use
from kazimiesh.diagnosis.model import Reply, Request
from kazimiesh.release.connector import ConnectorError, Health
from kazimiesh.release.repository import GitRepository
from kazimiesh.releases import ReleasePart
from kazimiesh.repairs import Repaired, repair_next
from kazimiesh.workshop import talk
from kazimiesh.workshop.runner import RunResult

_APP = Path(__file__).parent / "app"
_CHECK = Path(__file__).parent / "check.py"
COMMAND = ("demo-tests",)


class Shop:
    """The shared repository of the shop, the owner's copy of its code, and its server."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.shared = folder / "shared.git"
        self.code = folder / "code"
        shutil.copytree(_APP, self.code, ignore=shutil.ignore_patterns("__pycache__"))
        _git(folder, "init", "-q", "--bare", "-b", "main", str(self.shared))
        _git(self.code, "init", "-q", "-b", "main")
        _git(self.code, "add", "-A")
        _git(self.code, "commit", "-q", "-m", "The shop")
        _git(self.code, "push", "-q", str(self.shared), "main")
        self.server = Server(self.main())
        for name in ("work", "release", "locks"):
            (folder / name).mkdir()

    def main(self) -> str:
        return _git(self.shared, "rev-parse", "main")

    def pull(self) -> None:
        """The owner keeps the copy of the code up to date."""
        _git(self.code, "fetch", "-q", str(self.shared), "main")
        _git(self.code, "reset", "-q", "--hard", "FETCH_HEAD")

    def repair(self, settings: Settings, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> Repaired | None:
        self.pull()
        return repair_next(settings, conn, ScriptedAuthor(), ScriptedReviewer(settings.language), lambda app: LocalRunner(),
                           self.folder / "work", clock)

    def release(self, settings: Settings, conn: sqlite3.Connection, clock: Callable[[], datetime]) -> None:
        ReleasePart(settings, conn, self._repository, lambda app: self.server, self.folder / "locks", clock).run()

    def _repository(self, app: AppSettings, clone: Path) -> GitRepository:
        return GitRepository.create(self.folder / "release" / app.id, remote=str(self.shared), workshop=clone)


class Server:
    """Keeps the promises of `release/connector.py`, and runs nothing."""

    def __init__(self, version: str) -> None:
        self.running = version
        self.next_is_sick = False  # the next version that is deployed does not work
        self._sick: set[str] = set()
        self._before: dict[str, str] = {}
        self._left: set[str] = set()

    def deploy(self, commit: str) -> None:
        if commit in self._left:
            raise ConnectorError("exit_1")
        self._before[commit], self.running = self.running, commit
        if self.next_is_sick:
            self._sick.add(commit)
            self.next_is_sick = False

    def health(self) -> Health:
        return Health(self.running not in self._sick, self.running)

    def rollback(self, commit: str) -> None:
        self._left.add(commit)
        if self.running == commit:
            self.running = self._before[commit]


class LocalRunner:
    """Runs the shop's tests on a copy, in a process of their own. Only for the demo's own code: the
    real service gives code to a tester that isolates it."""

    def run(self, folder: Path, command: Sequence[str]) -> RunResult:
        with tempfile.TemporaryDirectory(prefix="kazimiesh-check-") as place:
            copy = Path(place) / "code"
            shutil.copytree(folder, copy)
            done = subprocess.run([sys.executable, "-I", str(_CHECK), *command[len(COMMAND):]], cwd=copy, timeout=60,
                                  env={"PYTHONDONTWRITEBYTECODE": "1"}, capture_output=True, text=True)
        return RunResult(done.returncode, done.stdout)


# File -> what the scripted author replaces in it, and the test it adds.
_FIXES = {
    "shop/cart.py": (
        'line["discount"]', 'line.get("discount", 0)', "tests/test_cart_without_discount.py",
        "from shop.cart import total\n\n\ndef test_a_product_without_a_discount_has_its_full_price():\n"
        '    assert total([{"price": 1000, "quantity": 2}]) == 2000\n',
    ),
    "shop/coupons.py": (
        "    percent = coupons[code.strip().upper()]\n",
        "    percent = coupons.get(code.strip().upper())\n    if percent is None:\n"
        '        raise ValueError("unknown_code")\n', "tests/test_coupon_unknown.py",
        "from shop.coupons import apply\n\n\ndef test_an_unknown_code_is_named_as_such():\n    try:\n"
        '        apply(1000, "nothing", {})\n    except ValueError as error:\n'
        '        assert str(error) == "unknown_code"\n    else:\n        raise AssertionError\n',
    ),
    "shop/search.py": (
        '    best = hits[0]["score"]\n', '    if not hits:\n        return []\n    best = hits[0]["score"]\n',
        "tests/test_search_nothing_found.py",
        "from shop.search import search\n\n\ndef test_no_hits_give_an_empty_list():\n"
        '    assert search("lamp", lambda query: []) == []\n',
    ),
    "shop/stock.py": (
        "warehouse[product]", "warehouse.get(product, 0)", "tests/test_stock_missing_product.py",
        "from shop.stock import available\n\n\ndef test_a_warehouse_without_the_product_counts_as_none():\n"
        '    assert available("lamp", [{"lamp": 2}, {}]) == 2\n',
    ),
    "shop/thumbnails.py": (
        "        resize(item)\n", "        resize(item)\n        done.add(item)\n", "tests/test_thumbnails_once.py",
        "from shop.thumbnails import run\n\n\ndef test_a_second_run_makes_nothing():\n    done, made = set(), []\n"
        '    run(["a"], done, made.append)\n    run(["a"], done, made.append)\n    assert made == ["a"]\n',
    ),
}


class ScriptedAuthor:
    name = WRITER

    def turn(self, request: Request) -> Reply:
        text = request.messages[0]["content"]
        if request.system == talk.AUTHOR_IDEA:
            return _built_idea()
        card = json.loads(text[text.index("{"):text.rindex("}") + 1])
        path = card["place"].rpartition(":")[0]
        old, new, test, content = _FIXES[path]
        # An edit, not the whole file: a change of an idea may have reached it meanwhile.
        return use("submit_change", {"edits": [{"path": path, "old_text": old, "new_text": new}], "files": [],
                                     "tests": [{"path": test, "content": content}]})


def _built_idea() -> Reply:
    """The demo cannot build what a visitor asks for, so every idea becomes a line of its own on the
    page its card names."""
    mark = f"hint-{secrets.randbelow(10 ** 8)}"  # the same words twice are two ideas
    empty = '<p class="empty">Nothing found.</p>\n'
    added = f'{empty}<p class="{mark}">Try a shorter word.</p>\n'
    test = (f"from pathlib import Path\n\n\ndef test_an_empty_page_gives_a_hint():\n"
            f"    page = Path(__file__).parent.parent / 'shop' / 'search.html'\n\n"
            f"    assert '{mark}' in page.read_text(encoding='utf-8')\n")
    name = f"tests/test_{mark.replace('-', '_')}.py"
    return use("submit_change", {"edits": [{"path": "shop/search.html", "old_text": empty, "new_text": added}],
                                 "files": [], "tests": [{"path": name, "content": test}]})


class ScriptedReviewer:
    name = REVIEWER
    _SAYS = {"en": "The change removes the named cause and nothing else. The new test checks it.",
             "pl": "Zmiana usuwa wskazaną przyczynę i nic poza tym. Nowy test to sprawdza."}

    def __init__(self, language: str) -> None:
        self._reason = self._SAYS[language]

    def turn(self, request: Request) -> Reply:
        said = {"approve": True, "reason": self._reason}
        if "topics" in request.tools[0]["input_schema"]["properties"]:
            said["topics"] = ["none"]
        return use("verdict", said)


def _git(folder: Path, *words: str) -> str:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(
        ["git", "-C", str(folder), "-c", "user.name=Demo shop", "-c", "user.email=shop@demo-shop.invalid",
         "-c", "core.autocrlf=false", *words], check=True, capture_output=True, text=True, env=env).stdout.strip()
