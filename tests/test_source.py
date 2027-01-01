"""The copy of the code follows the version that runs."""

import os
import subprocess

import pytest

from kazimiesh.source import CopyError, idea_mark, marked_cards, marked_ideas, reference, update


def git(folder, *words):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *words],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture
def remote(tmp_path):
    root = tmp_path / "remote"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    for version in ("1.0", "1.1"):
        (root / "app.py").write_text(f"version = {version!r}\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", version)
        git(root, "tag", "-a", f"v{version}", "-m", version)
    return root


def text(copy):
    return (copy / "app.py").read_text()


def test_it_follows_the_version_there_and_back(remote, tmp_path):
    copy = tmp_path / "data" / "code" / "demo-shop"
    for version in ("1.0", "1.1", "1.0"):
        assert update(copy, str(remote), version, "v{version}")
        assert version in text(copy) and git(copy, "rev-parse", "HEAD") == git(remote, "rev-parse", f"v{version}^0")
    assert [entry.name for entry in copy.parent.iterdir()] == ["demo-shop"]


def test_the_same_version_needs_no_network(remote, tmp_path):
    copy = tmp_path / "copy"
    update(copy, str(remote), "1.0", "v{version}")
    assert not update(copy, str(tmp_path / "gone"), "1.0", "v{version}")


def test_a_full_commit_is_a_version_too(remote, tmp_path):
    copy = tmp_path / "copy"
    commit = git(remote, "rev-parse", "v1.0^0")
    git(remote, "config", "uploadpack.allowAnySHA1InWant", "true")
    assert update(copy, str(remote), commit, "v{version}") and git(copy, "rev-parse", "HEAD") == commit
    assert not update(copy, str(remote), commit, "v{version}")


@pytest.mark.parametrize("version", ["9.9", None, "../main", "1 0", "-x", "1.lock"])
def test_when_it_fails_the_old_copy_stays(remote, tmp_path, version):
    copy = tmp_path / "copy"
    update(copy, str(remote), "1.0", "v{version}")
    with pytest.raises(CopyError):
        update(copy, str(remote), version, "{version}" if version in ("-x",) else "v{version}")
    assert "1.0" in text(copy)


def test_a_change_that_was_cut_off_is_made_good(remote, tmp_path):
    copy = tmp_path / "copy"
    update(copy, str(remote), "1.0", "v{version}")
    copy.rename(tmp_path / "copy.old")
    (tmp_path / "copy.new").mkdir()
    with pytest.raises(CopyError):
        update(copy, str(remote), None, "v{version}")
    assert "1.0" in text(copy)
    assert update(copy, str(remote), "1.1", "v{version}") and "1.1" in text(copy)


def test_it_follows_a_branch(remote, tmp_path):
    git(remote, "branch", "live", "v1.0^0")
    copy = tmp_path / "copy"
    assert update(copy, str(remote), None, "v{version}", branch="live") and "1.0" in text(copy)
    assert not update(copy, str(remote), None, "v{version}", branch="live")
    git(remote, "branch", "-f", "live", "v1.1^0")
    assert update(copy, str(remote), "1.0", "v{version}", branch="live") and "1.1" in text(copy)  # the version says nothing
    git(remote, "branch", "-f", "live", "v1.0^0")  # moved back, as after a roll back
    assert update(copy, str(remote), None, "v{version}", branch="live") and "1.0" in text(copy)


@pytest.mark.parametrize("branch", ["main", "master"])  # what a new repository may be on itself
def test_a_branch_may_have_the_default_name(remote, tmp_path, branch):
    git(remote, "branch", "-f", "master", "v1.1^0")
    assert update(tmp_path / "copy", str(remote), None, "v{version}", branch=branch)


@pytest.mark.parametrize("branch", ["gone", "li*", "--all", "a..b", "a b", "live.lock", "ive"])
def test_a_branch_that_is_not_there_leaves_the_old_copy(remote, tmp_path, branch):
    git(remote, "branch", "live", "v1.1^0")
    copy = tmp_path / "copy"
    update(copy, str(remote), "1.0", "v{version}")
    with pytest.raises(CopyError):
        update(copy, str(remote), None, "v{version}", branch=branch)
    assert "1.0" in text(copy)


def test_a_branch_is_not_mixed_up_with_a_longer_name(remote, tmp_path):
    git(remote, "branch", "old/refs/heads/live", "v1.0^0")
    git(remote, "branch", "live", "v1.1^0")
    update(tmp_path / "copy", str(remote), None, "v{version}", branch="live")
    assert "1.1" in text(tmp_path / "copy")


def test_ssh_gets_the_given_command(remote, tmp_path):
    seen = tmp_path / "seen"
    script = tmp_path / "ssh"
    script.write_text(f'#!/bin/sh\necho "$@" > "{seen}"\nexit 1\n')
    script.chmod(0o755)
    with pytest.raises(CopyError, match="git_failed"):
        update(tmp_path / "copy", "git@git.invalid:me/shop.git", "1.0", "v{version}", str(script))
    assert "git@git.invalid" in seen.read_text()


def test_a_tag_may_have_another_form():
    assert reference("2.0", "release/{version}") == "refs/tags/release/2.0"


def mark(remote, *lines, name="Change"):
    git(remote, "commit", "-q", "--allow-empty", "-m", "\n".join([name, "", *lines]))
    return git(remote, "rev-parse", "HEAD")


def test_the_marks_of_the_version_that_runs_are_found(remote, tmp_path):
    copy = tmp_path / "copy"
    mark(remote, "Kazimiesh-Card: demo-shop/3")
    mark(remote, "* one", "", "  kazimiesh-card: demo-shop/4  ", "Kazimiesh-Card: demo-shop/5", name="Squashed")
    git(remote, "tag", "v1.2")
    mark(remote, "Kazimiesh-Card: demo-shop/6")
    git(remote, "tag", "v1.3")
    update(copy, str(remote), "1.2", "v{version}")
    found = marked_cards(copy, "demo-shop", "1.2")
    assert set(found) == {3, 4, 5} and all(moment.tzinfo for moment in found.values())
    update(copy, str(remote), "1.1", "v{version}")  # the older version is back
    assert marked_cards(copy, "demo-shop", "1.1") == {}


def test_only_a_whole_line_for_this_application_is_a_mark(remote, tmp_path):
    copy = tmp_path / "copy"
    mark(remote, "Kazimiesh-Card: other-app/3", "See Kazimiesh-Card: demo-shop/4", "Kazimiesh-Card: demo-shop/5 no",
         "Kazimiesh-Card: demo-shop/0", "Kazimiesh-Card: demo-shop/99999999999999999999999", "Kazimiesh-Card: 6")
    git(remote, "tag", "v1.2")
    update(copy, str(remote), "1.2", "v{version}")
    assert marked_cards(copy, "demo-shop", "1.2") == {}


def test_a_card_marked_twice_has_the_moment_of_the_newest_commit(remote, tmp_path):
    copy = tmp_path / "copy"
    for day in ("2026-01-05", "2026-01-03"):
        env_commit(remote, day)
    git(remote, "tag", "v1.2")
    update(copy, str(remote), "1.2", "v{version}")
    assert marked_cards(copy, "demo-shop", "1.2")[3].date().isoformat() == "2026-01-05"


def env_commit(remote, day):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_COMMITTER_DATE": f"{day}T12:00:00Z", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    subprocess.run(["git", "-C", str(remote), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                    "--allow-empty", "-m", "Change\n\nKazimiesh-Card: demo-shop/3"], check=True, env=env)


def test_on_a_branch_the_commit_that_runs_decides(remote, tmp_path):
    """The branch may be ahead of what is deployed."""
    copy = tmp_path / "copy"
    before = mark(remote, "nothing")
    after = mark(remote, "Kazimiesh-Card: demo-shop/3")
    git(remote, "branch", "live")
    update(copy, str(remote), before, "v{version}", branch="live")
    assert marked_cards(copy, "demo-shop", before) == {}
    assert set(marked_cards(copy, "demo-shop", after)) == {3}
    assert set(marked_cards(copy, "demo-shop", None)) == {3}  # it reports no commit: the branch is all there is
    with pytest.raises(CopyError):
        marked_cards(copy, "demo-shop", "a" * 40)  # not in the copy


def test_a_mark_of_a_card_is_not_one_of_an_idea(remote, tmp_path):
    assert idea_mark("demo-shop", 7) == "Kazimiesh-Idea: demo-shop/7"
    mark(remote, "Kazimiesh-Card: demo-shop/3", idea_mark("demo-shop", 7), "Kazimiesh-Idea: other-app/8",
         "See Kazimiesh-Idea: demo-shop/9")
    git(remote, "tag", "v1.2")
    copy = tmp_path / "copy"
    update(copy, str(remote), "1.2", "v{version}")
    assert set(marked_cards(copy, "demo-shop", "1.2")) == {3}
    assert set(marked_ideas(copy, "demo-shop", "1.2")) == {7}
