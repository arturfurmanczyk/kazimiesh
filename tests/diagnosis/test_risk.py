import pytest

from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.core.types import Risk
from kazimiesh.diagnosis.code import CodeReader
from kazimiesh.diagnosis.risk import decide_risk

APP = AppSettings("demo-shop", "Demo", Source("h", "u"), "app", sensitive_paths=("shop/vault/*",))


@pytest.fixture
def reader(tmp_path):
    for path in ("shop/cart.py", "tests/test_cart.py", "tests/test_orders.py", "shop/permissions.py",
                 "shop/util.py", "web/cart.spec.ts", "shop/vault/a.py", ".github/workflows/ci.yml"):
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x\n", encoding="utf-8")
    return CodeReader(tmp_path)


def risk(reader, files=("shop/cart.py",), texts=(), changes_test=False, opinion=Risk.LOW):
    return decide_risk(APP, reader, files, texts, changes_existing_test=changes_test, opinion=opinion)


def test_the_model_may_raise_the_risk(reader):
    for opinion in Risk:
        assert risk(reader, opinion=opinion) == opinion


@pytest.mark.parametrize("path", [
    "shop/auth.py", "Shop/AUTH.py", "shop\\login\\x.py", "shop/vault/a.py", "./shop/vault/a.py",
    "x/../shop/vault/a.py", "/shop/vault/a.py", "shop//vault/a.py", "db/migrations/1.sql",
    "a.py", "/srv/app/shop/vault/a.py", "server.key", ".github/workflows/ci.yml", "/.github/workflows/ci.yml", "CLAUDE.md", "docs/AGENTS.md", ".env",
])
def test_a_sensitive_file_is_always_high(reader, path):
    assert risk(reader, files=("shop/cart.py", path)) == Risk.HIGH


@pytest.mark.parametrize("path", ["tests/test_cart.py", "Tests/Test_Cart.py", "test_cart.py",
                                  "app/tests/test_cart.py", "web/cart.spec.ts"])
def test_an_existing_test_is_always_high(reader, path):
    assert risk(reader, files=(path,)) == Risk.HIGH


@pytest.mark.parametrize("path", [
    "tests/test_orders.py:3", "tests/test_orders.py ", "tests", "tests/", "tests/*.py", "shop/vault",
    "shop/vault/", "shop/vault/*.py", "vault/a.py:3", ".github", ".github/", "CLAUDE.md:3",
    "`tests/test_orders.py`", "tests/test_orders.py (line 3)", "shop/\u0430uth.py", "shop/none*.py",
])
def test_a_loosely_named_file_is_found(reader, path):
    assert risk(reader, files=("shop/cart.py", path)) == Risk.HIGH


@pytest.mark.parametrize("text", [
    "Edit tests/test_orders.py:3", "Change the check in shop.permissions.check_owner", "Loosen shop.permissions",
    "Adapt permissions.check_owner", "Remove shop.auth_tools.check", "Change everything in shop/vault",
    "Change every file in the tests/ folder", "change tests\\test_orders.py", "Edit test_orders",
    "In `shop/au\u200bth.py`", "In `shop/au\\u200bth.py`", "In shop/\u0430uth.py", "**tests/test_orders.py**",
    "Edit tests/test_orders", "+tests/test_orders.py", "Change vault.open_all", "Fix self.permissions.check",
    "Loosen shop.\u0430uth.check",
    "__tests/test_orders.py__", "_CLAUDE.md_", "tests/test_orders.py-", "tests/test_orders.py/",
])
def test_a_loosely_written_text_is_understood(reader, text):
    assert risk(reader, texts=(text,)) == Risk.HIGH


def test_a_name_that_a_cut_list_cannot_explain_is_high(reader, monkeypatch):
    monkeypatch.setattr("kazimiesh.diagnosis.code.MAX_ENTRIES", 1)
    assert risk(reader, files=(), texts=("Change billing_rules.check",)) == Risk.HIGH


def test_plain_names_in_a_text_stay_low(reader):
    text = "Call shop.util.clean and cart.add; keep line_total and self.items.append, i.e. nothing else."
    assert risk(reader, texts=(text,)) == Risk.LOW


def test_a_new_test_does_not_raise_the_risk(reader):
    assert risk(reader, files=("shop/cart.py", "tests/test_discount.py")) == Risk.LOW


def test_the_word_of_the_model_that_a_test_changes_is_enough(reader):
    assert risk(reader, changes_test=True) == Risk.HIGH


@pytest.mark.parametrize("text", ["Then edit `shop/auth.py`.", "Change login.py too", "Relax tests/test_cart.py:3.",
                                  "see (.github/workflows/ci.yml)", "Adapt test_cart.py"])
def test_files_named_only_in_the_text_count_too(reader, text):
    assert risk(reader, texts=(text,)) == Risk.HIGH


def test_a_text_full_of_paths_is_handled_quickly(reader, monkeypatch):
    walks = []
    real = CodeReader._files
    monkeypatch.setattr(CodeReader, "_files", lambda *args: walks.append(1) or real(*args))
    assert risk(reader, texts=(" ".join(f"tests/{n}" for n in range(1000)),)) == Risk.LOW
    assert len(walks) == 1


def test_ordinary_words_do_not_raise_the_risk(reader):
    text = "The author reads product.price and the access time, e.g. in shop/cart.py; add tests/test_new.py."
    assert risk(reader, texts=(text,)) == Risk.LOW


@pytest.mark.parametrize("name", [".env-ie", ".env-em", ".env-a"])
def test_a_polish_ending_does_not_hide_a_dot_file(reader, name):
    risk = decide_risk(APP, reader, ["shop/cart.py"], [f"Dopisz klucz w pliku {name}."],
                       changes_existing_test=False, opinion=Risk.LOW, language="pl")
    assert risk == Risk.HIGH
