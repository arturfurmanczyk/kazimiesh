import pytest

from platnerz.workshop.paths import MAX_FILE_BYTES, MAX_FILES, RepoRules, Refused, check, is_migration

TREE = {"shop/cart.py": "100644", "tests/test_cart.py": "100644", "linked": "120000", "lib": "160000"}
FIX = {"shop/cart.py": "x = 1\n"}
TEST = {"tests/test_total.py": "def test_total():\n    pass\n"}


def refused(files=FIX, tests=TEST, tree=TREE) -> str:
    with pytest.raises(Refused) as caught:
        check(files, tests, tree, RepoRules())
    return str(caught.value)


def test_a_fix_with_a_new_test_is_accepted():
    check(FIX, TEST, TREE, RepoRules())
    check({"shop/new/deep.py": "y = 2\n"}, TEST, TREE, RepoRules())


@pytest.mark.parametrize("path", [
    "", "/etc/passwd", "../outside.py", "shop/../../outside.py", "shop/./cart.py", "shop//cart.py",
    "C:/x.py", "git~1/config", "shop\\cart.py", "a b.py", "x" * 300, "shop/x.", "con.py", "shop/nul",
])
def test_a_path_that_is_not_plain_is_refused(path):
    assert refused(files={path: ""}) == "bad_path"


@pytest.mark.parametrize("path", [
    ".git/config", ".git/hooks/pre-commit", "shop/.git/x", ".gitattributes", "shop/.gitmodules",
    ".GIT/config", ".github/workflows/ci.yml", ".husky/pre-push", ".pre-commit-config.yaml",
])
def test_git_files_and_hooks_are_refused(path):
    assert refused(files={path: ""}) == "protected_path"


@pytest.mark.parametrize("path", [
    "conftest.py", "shop/conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini",
    "package.json", "sitecustomize.py", "shop/x.pth", "pytest.py", "pytest/__init__.py", "_pytest/x.py",
])
def test_files_that_steer_the_test_run_are_refused(path):
    assert refused(files={path: ""}) == "protected_path"


def test_links_submodules_and_paths_through_them_are_refused():
    for path in ("linked", "linked/x.py", "lib", "lib/x.py"):
        assert refused(files={path: ""}) == "link_or_submodule"


def test_a_folder_a_file_used_as_a_folder_and_another_case_are_refused():
    assert refused(files={"shop": ""}) == "not_a_file"
    assert refused(files={"shop/cart.py/x.py": ""}) == "not_a_file"
    assert refused(files={"Shop/cart.py": ""}) == "other_case"
    assert refused(files={"shop/a.py": "", "shop/A.py": ""}) == "other_case"


def test_the_fix_may_not_touch_tests_and_the_tests_must_be_new():
    assert refused(files={"tests/test_cart.py": ""}) == "fix_in_tests"
    assert refused(files={"tests/helper.py": ""}) == "fix_in_tests"
    assert refused(tests={"tests/test_cart.py": ""}) == "test_exists"
    assert refused(tests={"shop/test_x.py": ""}) == "not_a_test"
    assert refused(tests={"tests/helper.py": ""}) == "not_a_test"


def test_both_a_fix_and_a_test_are_needed():
    assert refused(files={}) == "nothing_to_fix"
    assert refused(tests={}) == "no_test"


def test_number_size_and_content_are_limited():
    many = {f"shop/f{n}.py": "" for n in range(MAX_FILES)}
    assert refused(files=many) == "too_many_files"
    assert refused(files={"shop/big.py": "x" * (MAX_FILE_BYTES + 1)}) == "too_large"
    assert refused(files={f"shop/f{n}.py": "x" * MAX_FILE_BYTES for n in range(3)}) == "too_large"
    for content in ("a\x00b", "a‮b", "a\ud800"):
        assert refused(files={"shop/x.py": content}) == "bad_content"


def test_migrations_are_recognised_by_code():
    for path in ("shop/migrations/0002_x.py", "db/migrate/1.rb", "alembic/versions/a1.py", "schema/x.sql"):
        assert is_migration(path), path
    assert not is_migration("shop/cart.py")
