import pytest

from kazimiesh.diagnosis.code import Hiding
from kazimiesh.workshop.repo import RepoError, WorkCopy


@pytest.fixture
def work(demo_shop, tmp_path):
    root, base = demo_shop
    return WorkCopy.create(root, base, tmp_path / "work", "kazimiesh/card-7")


def test_the_copy_is_on_its_own_branch_at_the_commit_and_the_source_stays(demo_shop, work, git):
    root, base = demo_shop
    assert git(work.path, "rev-parse", "HEAD") == base
    assert git(work.path, "rev-parse", "--abbrev-ref", "HEAD") == "kazimiesh/card-7"
    work.write({"shop/cart.py": "changed\n"})
    work.commit("Fix card 7")
    assert git(root, "rev-parse", "HEAD") == base
    assert git(root, "status", "--porcelain") == ""
    assert git(root, "branch", "--format=%(refname:short)") == "main"


@pytest.mark.parametrize("commit", ["main", "HEAD", "abc123", "0" * 40, "--upload-pack=x"])
def test_only_a_full_commit_that_exists_is_taken(demo_shop, tmp_path, commit):
    with pytest.raises(RepoError):
        WorkCopy.create(demo_shop[0], commit, tmp_path / "w", "kazimiesh/card-7")


def test_the_commit_the_diff_and_the_files_say_what_changed(demo_shop, work):
    _, base = demo_shop
    work.write({"shop/cart.py": "changed\n", "tests/test_new.py": "new\n"})
    commit = work.commit("Fix card 7")
    assert len(commit) == 40 and commit != base
    assert work.files(commit) == ("shop/cart.py", "tests/test_new.py")
    assert "+changed" in work.diff(commit) and "+new" in work.diff(commit)
    work.check_unchanged(commit)


def test_a_file_the_repository_ignores_is_committed_and_an_attribute_cannot_hide_a_diff(
    demo_shop, tmp_path, git
):
    root, _ = demo_shop
    (root / ".gitignore").write_text("*.log\n")
    (root / ".gitattributes").write_text("*.py -diff\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "Rules")
    work = WorkCopy.create(root, git(root, "rev-parse", "HEAD"), tmp_path / "w", "kazimiesh/card-1")
    work.write({"shop/a.log": "kept\n", "shop/cart.py": "shown\n"})
    commit = work.commit("Fix")
    assert work.files(commit) == ("shop/a.log", "shop/cart.py")
    assert "+shown" in work.diff(commit)


def test_the_export_holds_the_committed_files_and_no_git(work, tmp_path):
    work.write({"tests/test_new.py": "new\n"})
    work.export(tmp_path / "stage")
    assert (tmp_path / "stage" / "tests" / "test_new.py").read_text() == "new\n"
    assert not (tmp_path / "stage" / ".git").exists()


def test_reset_returns_to_the_base(work):
    work.write({"shop/cart.py": "changed\n", "shop/extra.py": "x\n"})
    work.commit("Fix")
    work.reset()
    assert not (work.path / "shop" / "extra.py").exists()
    assert "price" in (work.path / "shop" / "cart.py").read_text()


def test_the_tree_gives_the_modes_of_the_base(work):
    assert work.tree()["shop/cart.py"] == "100644"


def test_a_commit_that_moved_is_noticed(work, git):
    work.write({"shop/cart.py": "changed\n"})
    commit = work.commit("Fix")
    git(work.path, "commit", "-q", "--allow-empty", "-m", "another")
    with pytest.raises(RepoError):
        work.check_unchanged(commit)


def test_hooks_in_the_copy_do_not_run(work, tmp_path):
    mark = tmp_path / "ran"
    hook = work.path / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch '{mark.as_posix()}'\n")
    hook.chmod(0o755)
    work.write({"shop/cart.py": "changed\n"})
    work.commit("Fix")
    assert not mark.exists()


def test_a_moved_file_is_listed_under_both_names(work, git):
    """The release part compares these names with its own diff without rename detection."""
    git(work.path, "mv", "shop/cart.py", "shop/basket.py")
    commit = work.commit("Move")
    assert work.files(commit) == ("shop/basket.py", "shop/cart.py")


def test_the_export_leaves_out_what_the_owner_hides_and_keeps_what_is_shown(work, tmp_path):
    work.write({"docs/a.md": "x\n", "shop/credentials.py": "x\n", "lib/credentials.py": "x\n"})
    assert work.export(tmp_path / "stage", Hiding(hidden=("docs",), shown=("shop/credentials.py",)))
    assert not (tmp_path / "stage" / "docs").exists()
    assert (tmp_path / "stage" / "shop" / "credentials.py").exists()
    assert not (tmp_path / "stage" / "lib" / "credentials.py").exists()


def test_the_export_holds_only_the_visible_paths(work, tmp_path):
    work.write({"docs/a.md": "x\n", "lib/own/a.py": "x\n", "lib/b.py": "x\n"})
    assert work.export(tmp_path / "stage", Hiding(visible=("shop", "lib/own")))
    stage = tmp_path / "stage"
    assert sorted(entry.name for entry in stage.iterdir()) == ["lib", "shop"]
    assert [entry.name for entry in (stage / "lib").iterdir()] == ["own"]
