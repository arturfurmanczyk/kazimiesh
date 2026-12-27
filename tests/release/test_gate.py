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


@pytest.mark.parametrize("level", [1, 2, 3])
def test_no_level_alone_replaces_the_owner(level):
    assert decide(level) is Code.NOT_APPROVED
    assert decide(level, approved=True) is None


def test_a_migration_is_seen_in_the_diff_and_the_record_can_only_add_one():
    plain = [ChangedFile("app/coupons.py")]
    assert not has_migration(CHANGE, plain)
    assert has_migration(CHANGE, [ChangedFile("db/migrations/0002.py")])
    assert has_migration(replace(CHANGE, has_migration=True), plain)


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


def test_a_file_that_is_closed_does_not_go_out_even_with_a_yes():
    closed = replace(app(1), closed_paths=("*.sql",))
    files = (ChangedFile("app/coupons.py"), ChangedFile("db/0002.sql"))
    change = replace(CHANGE, files=tuple(f.path for f in files))
    assert refusal(closed, change, CHANGE.commit, files, approved=True) is Code.CLOSED_PATH
    assert refusal(app(1), change, CHANGE.commit, files, approved=True) is None


def test_kazimiesh_itself_never_goes_out():
    own = replace(app(1), own=True)
    assert refusal(own, CHANGE, CHANGE.commit, (ChangedFile("app/coupons.py"),), approved=True) is Code.OWN_CODE
