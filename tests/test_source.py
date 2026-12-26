"""The copy of the code follows the version that runs."""

import os
import subprocess

import pytest

from kazimiesh.source import CopyError, reference, update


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
