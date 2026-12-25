from dataclasses import replace

import pytest

from kazimiesh.core.changes import ReadyChange
from kazimiesh.core.settings import AppSettings, Source
from kazimiesh.core.types import Risk
from kazimiesh.release.gate import ChangedFile, Code, has_migration, refusal

CHANGE = ReadyChange(
    card_id=1, app_id="demo-shop", base_commit="a" * 40, commit="b" * 40, files=("app/coupons.py",),
    tests_passed=True, review_passed=True, author_model="model-a", reviewer_model="model-b", has_migration=False,
    risk=Risk.LOW)


def app(level):
    return AppSettings("demo-shop", "Demo shop", Source("shop.invalid", "x"), "app", autonomy=level,
                       sensitive_paths=("app/stock/*",))


def decide(level, *files, change=CHANGE, approved=False, commit=CHANGE.commit):
    files = files or (ChangedFile("app/coupons.py"),)
    if change is CHANGE:
        change = replace(CHANGE, files=tuple(f.path for f in files))
    return refusal(app(level), change, commit, files, approved=approved)


@pytest.mark.parametrize("level", [1, 2])
def test_levels_1_and_2_need_the_owner(level):
    assert decide(level) is Code.NOT_APPROVED
    assert decide(level, approved=True) is None


def test_level_3_releases_a_plain_change():
    assert decide(3) is None


@pytest.mark.parametrize("file", [
    ChangedFile("app/Checkout/total.py"), ChangedFile("app/stock/count.py"), ChangedFile("db/migrate/1_add.rb"),
    ChangedFile("app/setup/patch/data/x.php"), ChangedFile("alembic/versions/1.py"), ChangedFile("etc/db_schema.xml"),
    ChangedFile("app/one.SQL"), ChangedFile("app/link.py", special=True), ChangedFile(".gitmodules"),
    ChangedFile("app/c\u043eupons.py"),  # a letter of another alphabet
    ChangedFile("tests/test_cart.py", added=False),
])
def test_level_3_never_releases_a_sensitive_change_alone(file):
    plain = ChangedFile("app/coupons.py")
    assert decide(3, plain, file) is Code.NOT_APPROVED
    assert decide(3, plain, file, approved=True) is None


@pytest.mark.parametrize("risk", [Risk.MEDIUM, Risk.HIGH])
def test_level_3_never_releases_a_risky_card_alone(risk):
    risky = replace(CHANGE, risk=risk)
    assert decide(3, change=risky) is Code.NOT_APPROVED
    assert decide(3, change=risky, approved=True) is None


def test_level_3_may_add_a_test():
    assert decide(3, ChangedFile("app/coupons.py"), ChangedFile("tests/test_new.py", added=True)) is None


def test_a_migration_is_seen_in_the_diff_and_the_record_can_only_add_one():
    plain = [ChangedFile("app/coupons.py")]
    assert not has_migration(CHANGE, plain)
    assert has_migration(CHANGE, [ChangedFile("db/migrations/0002.py")])
    assert has_migration(replace(CHANGE, has_migration=True), plain)
    assert decide(3, change=replace(CHANGE, has_migration=True)) is Code.NOT_APPROVED


@pytest.mark.parametrize("files", [("app/coupons.py",), ("app/coupons.py", "app/a.py", "app/b.py"), ("app/a.py", "app/c.py"),
                                   ("app/a.py", "app/a.py", "app/coupons.py")])
def test_other_files_than_recorded_are_refused(files):
    real = (ChangedFile("app/coupons.py"), ChangedFile("app/a.py"))
    assert decide(1, *real, change=replace(CHANGE, files=files), approved=True) is Code.FILES_DIFFER


def test_the_order_of_files_does_not_matter():
    real = (ChangedFile("app/coupons.py"), ChangedFile("app/a.py"))
    assert decide(1, *real, change=replace(CHANGE, files=("app/a.py", "app/coupons.py")), approved=True) is None


@pytest.mark.parametrize("change, code", [
    (None, Code.UNKNOWN_CHANGE),
    (replace(CHANGE, app_id="other"), Code.UNKNOWN_CHANGE),
    (replace(CHANGE, commit="c" * 40), Code.UNKNOWN_CHANGE),
    (replace(CHANGE, tests_passed=False), Code.NOT_RELEASABLE),
    (replace(CHANGE, review_passed=False), Code.NOT_RELEASABLE),
])
def test_only_the_exact_tested_change(change, code):
    assert decide(3, change=change, approved=True) is code
