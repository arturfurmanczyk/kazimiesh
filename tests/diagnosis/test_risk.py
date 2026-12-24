import pytest

from platnerz.core.settings import AppSettings, Source
from platnerz.core.types import Risk
from platnerz.diagnosis.code import CodeReader
from platnerz.diagnosis.risk import decide_risk

APP = AppSettings("demo-shop", "Demo", Source("h", "u"), "app", sensitive_paths=("shop/vault/*",))


@pytest.fixture
def reader(tmp_path):
    for path in ("shop/cart.py", "tests/test_cart.py", "web/cart.spec.ts", "shop/vault/a.py", ".github/workflows/ci.yml"):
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
    monkeypatch.setattr(CodeReader, "_files", lambda self: walks.append(1) or real(self))
    assert risk(reader, texts=(" ".join(f"tests/{n}" for n in range(1000)),)) == Risk.LOW
    assert len(walks) == 1


def test_ordinary_words_do_not_raise_the_risk(reader):
    text = "The author reads product.price and the access time, e.g. in shop/cart.py; add tests/test_new.py."
    assert risk(reader, texts=(text,)) == Risk.LOW
