"""Every rule has a case in which it alone sends the change or the card to the owner."""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from kazimiesh.core.changes import ReadyChange
from kazimiesh.core.settings import AppSettings, AutomaticSettings, Source
from kazimiesh.core.types import Card, CardDraft, CardKind, CardStatus, Confidence, Promise, Risk
from kazimiesh.release import rules
from kazimiesh.release.gate import ChangedFile
from kazimiesh.release.rules import Past, card_rules, change_rules
from kazimiesh.workshop.paths import RepoRules

APP = AppSettings("demo-shop", "Demo shop", Source("shop.invalid", "x"), "app", autonomy=3,
                  sensitive_paths=("shop/stock_count.py",), hidden_paths=("shop/private",),
                  automatic=AutomaticSettings(True, 5))
FIX = "Count a missing entry as none.\n\nFiles to change:\n- shop/stock.py\n- shop/shelf.py (new)"
DRAFT = CardDraft(1, CardKind.FIX, "e", "An entry may be missing.", "shop/stock.py:6", Confidence.HIGH, FIX, Risk.LOW,
                  Promise(0.01))
NOW = datetime(2026, 1, 5, 12, tzinfo=UTC)
OPEN = Card(1, "demo-shop", DRAFT, CardStatus.OPEN, NOW, None, None, None)
TAKEN = replace(OPEN, status=CardStatus.IN_REPAIR)
PAST = Past(good_releases=5, failed_fixes=0, refused_before=False, decided_by_owner=False, review_rejections=0)
FILE, TEST = ChangedFile("shop/stock.py"), ChangedFile("tests/test_stock_missing.py", added=True)
PATCH = "diff --git a/shop/stock.py b/shop/stock.py\n--- a/shop/stock.py\n+++ b/shop/stock.py\n@@ -6 +6 @@\n-old\n+new\n"


def hunk(lines):
    return f"--- a/x\n+++ b/x\n@@ -0,0 +1,{lines} @@\n" + "+x = 1\n" * lines


def unmet(met):
    return {name for name, held in met.items() if not held}


def of_card(card=OPEN, past=PAST, app=APP, **draft):
    return unmet(card_rules(app, replace(card, draft=replace(card.draft, **draft)), past))


def of_change(*files, card=TAKEN, past=PAST, app=APP, patch=PATCH, draft=None, **values):
    files = files or (FILE, TEST)
    change = ReadyChange(**({
        "card_id": 1, "app_id": "demo-shop", "base_commit": "a" * 40, "commit": "b" * 40,
        "files": tuple(file.path for file in files), "tests_passed": True, "review_passed": True,
        "author_model": "model-a", "reviewer_model": "model-b", "has_migration": False, "risk": Risk.LOW} | values))
    card = replace(card, draft=replace(card.draft, **(draft or {})))
    return unmet(change_rules(app, card, change, files, patch, past, RepoRules().is_test))


def test_a_small_plain_fix_meets_every_rule():
    assert of_card() == set() and of_change() == set()
    assert of_change(FILE, ChangedFile("shop/shelf.py", added=True), TEST) == set()


NEEDS_DATA = {"kind": CardKind.NEEDS_DATA, "cause": None, "promise": None, "confidence": None}


@pytest.mark.parametrize("past, draft, rule", [
    (replace(PAST, good_releases=4), {}, "enough_good_releases"),
    (replace(PAST, failed_fixes=1), {}, "first_fix_of_the_problem"),
    (replace(PAST, refused_before=True), {}, "first_fix_of_the_problem"),
    (PAST, {"risk": Risk.MEDIUM}, "low_risk_of_the_card"),
    (PAST, {"risk": Risk.HIGH}, "low_risk_of_the_card"),
    (PAST, {"confidence": Confidence.LOW}, "sure_of_the_cause"),
    (PAST, {"fix": "x\n- shop/stock.py\n- shop/people.py"}, "plain_files_of_the_card"),
    (PAST, {"cause": "The price is missing."}, "plain_text_of_the_card"),
    (PAST, {"fix": "Zmień naliczanie rabatu.\n- shop/stock.py"}, "plain_text_of_the_card"),
])
def test_the_rules_for_both(past, draft, rule):
    assert of_card(past=past, **draft) == {rule}
    assert of_change(past=past, draft=draft) == {rule}


def test_a_card_that_asks_for_data_always_waits():
    assert "removes_a_known_cause" in of_card(**NEEDS_DATA)
    assert "removes_a_known_cause" in of_change(draft=NEEDS_DATA)


@pytest.mark.parametrize("values, rule", [
    ({"card": TAKEN}, "waits_for_an_answer"),
    ({"past": replace(PAST, decided_by_owner=True)}, "waits_for_an_answer"),
    ({"card": replace(OPEN, app_id="my-app")}, "removes_a_known_cause"),
    ({"fix": "x\n- a.py\n- b.py\n- c.py"}, "few_files"),
    ({"fix": "x", "cause_location": None}, "few_files"),
])
def test_the_rules_for_a_card(values, rule):
    assert of_card(**values) == {rule}


@pytest.mark.parametrize("values, rule", [
    ({"card": OPEN}, "in_repair"),
    ({"card": replace(TAKEN, release_day=date(2026, 1, 5))}, "in_repair"),
    ({"card": replace(TAKEN, release_version="1.2")}, "in_repair"),
    ({"tests_passed": False}, "tested_and_reviewed"),
    ({"review_passed": False}, "tested_and_reviewed"),
    ({"past": replace(PAST, review_rejections=1)}, "reviewer_never_objected"),
    ({"past": replace(PAST, review_rejections=None)}, "reviewer_never_objected"),
    ({"risk": Risk.MEDIUM}, "low_risk_of_the_change"),
    ({"risk": Risk.HIGH}, "low_risk_of_the_change"),
    ({"has_migration": True}, "no_migration"),
    ({"patch": ""}, "few_lines"),
    ({"patch": hunk(201)}, "few_lines"),
    ({"patch": PATCH + "\0"}, "plain_text"),
])
def test_the_rules_for_a_change(values, rule):
    assert of_change(**values) == {rule}


def test_the_number_of_files():
    draft = {"fix": "x\n- a.py\n- b.py\n- c.py\n- d.py", "cause_location": None}
    files = [ChangedFile(f"{name}.py") for name in "abcd"]
    assert of_change(*files[:3], TEST, draft=draft) == set()
    assert of_change(*files, TEST, draft=draft) == {"few_files"}
    tests = [ChangedFile(f"tests/test_{name}.py", added=True) for name in "abc"]
    assert of_change(files[0], *tests, draft=draft) == {"few_files"}
    assert of_change(TEST) == {"few_files"}  # a test alone mends nothing


@pytest.mark.parametrize("file", [
    ChangedFile("shop/other.py"), ChangedFile("shop/testing/helper.py", added=True),
    ChangedFile("tests/helper.py", added=True)])
def test_only_what_the_card_names_and_new_tests(file):
    assert "only_files_of_the_card" in of_change(FILE, file)


@pytest.mark.parametrize("path", [
    # the sensitive paths of the engine and of the application
    "shop/payment.py", "shop/Checkout/total.py", "shop/price_list.py", "shop/auth.py", "shop/permissions.py",
    "shop/secrets.py", "shop/privacy.py", "Dockerfile", "deploy/run.py", "pyproject.toml", ".github/x.py",
    "shop/stock_count.py", "shop/private/x.py", "shop/credentials.py",
    # what only these rules add
    "shop/billing.py", "shop/orders.py", "shop/coupons.py", "shop/tax.py", "shop/users.py", "shop/customer.py",
    "shop/roles.py", "shop/token.py", "shop/session.py", "shop/models.py", "shop/schema.py", "db/migrations/2.py",
    "db/one.sql", "setup.py", "shop/config.py", "shop/settings.py", "app.yaml", "build/x.py", "hooks/x.py", ".hidden/x.py",
    "shop/acl.py", "shop/vat.py", "shop/contacts.py", "shop/db.py", "db/x.py", "constraints.txt", "Pipfile", "CMakeLists.txt",
    "crontab", "shop.service", "docker/entrypoint.py", "manage.py", "shop/keys.py",
    "shop/st\u043eck.py",  # a letter of another alphabet
])
def test_files_that_always_wait(path):
    draft = {"fix": f"x\n- {path}", "cause_location": None}
    assert "plain_files" in of_change(ChangedFile(path), TEST, draft=draft)
    assert "plain_files_of_the_card" in of_card(**draft)


@pytest.mark.parametrize("file", [ChangedFile("shop/stock.py", special=True), ChangedFile("tests/test_old.py")])
def test_links_removed_files_and_old_tests_wait(file):
    draft = {"fix": f"x\n- {file.path}", "cause_location": None}
    assert "plain_files" in of_change(file, draft=draft)


@pytest.mark.parametrize("line", [
    "total = unitPrice * 2", "refund(order)", "password = x", "api_key", "is_admin = True", "row.email", "phone",
    "DELETE  FROM stock", "update stock set n = 1", "op.add_column(x)", "subprocess.run(x)", "os._exit(0)", "eval(x)",
    "import socket", "cena = 1", "hasło", "numer klienta", "unitTax",
    "@requires_auth", "@staff_only", "user.role == 1", "can_edit(x)", "cookie", "first_name", "nazwisko", "vat = 1",
    "netto * 1.23", "models.CharField()", "x.delete()", "requests.post(x)", "urllib.request", "os.remove(x)", "sys.exit(0)",
    "logger.info(x)", "print(x)", "raise Forbidden", "user_can_edit(x)", "userCanEdit(x)", "canEdit(x)", "owner_id", "csrf", "@public", "p.bulk_create(x)", "fee = 1", "row.save()", "p.write_text(x)",
    "\\u0065val(x)", "\uff45val(x)", "\uff50rice = 2", "\u0440rice = 2"])
def test_words_that_always_wait(line):
    assert of_change(patch=PATCH.replace("new", line)) == {"plain_text"}
    assert of_change(patch=PATCH.replace("@@\n", f"@@ {line}\n")) == {"plain_text"}  # git names the place


def test_ordinary_words_do_not_wait():
    for line in ("concurrency = 2", "syntax", "warehouse.get(product, 0)", "scenario"):
        assert of_change(patch=PATCH.replace("new", line)) == set()


def test_lines_that_look_like_headers_are_counted():
    patch = "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n--- a\n-b\n+++ c\n+d\n"
    assert rules._changed_lines(patch) == 4


def test_a_rule_that_breaks_is_not_met(monkeypatch, caplog):
    monkeypatch.setattr(rules, "has_migration", lambda *_: 1 / 0)
    assert of_change() == {"no_migration"}
    assert "ZeroDivisionError" in caplog.text
