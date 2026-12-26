"""With real git, on invented repositories."""

import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from kazimiesh.release.repository import GitError, GitRepository

NOW = datetime(2026, 1, 31, 7, tzinfo=UTC)


def git(folder, *words):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "core.autocrlf=false", *words],
                          check=True, capture_output=True, text=True, env=env).stdout.strip()


def commit(folder, message="x"):
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "--allow-empty", "-m", message)
    return git(folder, "rev-parse", "HEAD")


@pytest.fixture
def place(tmp_path):
    shared, workshop = tmp_path / "shared.git", tmp_path / "workshop"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(shared))
    git(tmp_path, "init", "-q", "-b", "main", str(workshop))
    (workshop / "app").mkdir()
    (workshop / "app" / "coupons.py").write_text("old\n" * 20)
    (workshop / "app" / "cart.py").write_text("cart\n")
    base = commit(workshop)
    git(workshop, "push", "-q", str(shared), "main")
    git(workshop, "checkout", "-q", "-b", "fix")
    (workshop / "app" / "coupons.py").write_text("new\n")
    fixed = commit(workshop)
    repository = GitRepository.create(tmp_path / "release.git", remote=str(shared), workshop=workshop)
    repository.take(fixed)
    return SimpleNamespace(shared=shared, workshop=workshop, base=base, commit=fixed, repository=repository,
                           main=lambda: git(shared, "rev-parse", "main"))


def test_merge_moves_main_to_exactly_the_tested_commit(place):
    assert place.repository.read_main() == place.base
    place.repository.merge(place.base, place.commit)
    assert place.main() == place.commit == place.repository.read_main()


def move_main(place):
    git(place.workshop, "checkout", "-q", "main")
    (place.workshop / "app" / "cart.py").write_text("moved\n")
    moved = commit(place.workshop)
    git(place.workshop, "push", "-q", str(place.shared), "main")
    return moved


def test_merge_refuses_a_main_that_moved(place):
    moved = move_main(place)
    with pytest.raises(GitError):
        place.repository.merge(place.base, place.commit)
    assert place.main() == moved


def test_merge_does_not_overwrite_a_main_that_went_back(place):
    """The new commit is a fast forward here, and still not from the expected commit."""
    place.repository.merge(place.base, place.commit)
    git(place.shared, "update-ref", "refs/heads/main", place.base)
    with pytest.raises(GitError):
        place.repository.merge("c" * 40, place.commit)
    assert place.main() == place.base


def test_contains(place):
    moved = move_main(place)
    place.repository.take(moved)
    assert place.repository.contains(place.commit, place.base)
    assert not place.repository.contains(place.base, place.commit)
    assert not place.repository.contains(moved, place.commit)


def files(place):
    fixed = commit(place.workshop)
    place.repository.take(fixed)
    return {f.path: (f.added, f.special) for f in place.repository.diff(place.commit, fixed)}


def test_diff_gives_both_names_of_a_moved_file_and_strange_names(place):
    git(place.workshop, "mv", "app/cart.py", "app/checkout.py")
    (place.workshop / "app" / "\u017c \u00f3.py").write_text("x")
    assert files(place) == {"app/cart.py": (False, True), "app/checkout.py": (True, False),
                            "app/\u017c \u00f3.py": (True, False)}


def test_diff_marks_a_removed_file_and_other_rights(place):
    git(place.workshop, "update-index", "--chmod=+x", "app/cart.py")
    git(place.workshop, "commit", "-q", "-m", "x")
    runnable = git(place.workshop, "rev-parse", "HEAD")
    git(place.workshop, "rm", "-q", "-f", "app/cart.py")
    git(place.workshop, "commit", "-q", "-m", "y")
    removed = git(place.workshop, "rev-parse", "HEAD")
    place.repository.take(removed)
    assert [f.special for f in place.repository.diff(place.commit, runnable)] == [True]
    assert [f.special for f in place.repository.diff(runnable, removed)] == [True]


def test_the_patch_shows_every_line_also_of_a_file_that_calls_itself_binary(place):
    (place.workshop / ".gitattributes").write_text("*.py -diff\n")
    (place.workshop / "app" / "cart.py").write_text("price = 1\n")
    fixed = commit(place.workshop)
    place.repository.take(fixed)
    assert "+price = 1" in place.repository.patch(place.commit, fixed)


def test_diff_marks_links_and_modules(place):
    blob = git(place.workshop, "rev-parse", "HEAD:app/cart.py")
    git(place.workshop, "update-index", "--add", "--cacheinfo", f"120000,{blob},app/link.py")
    git(place.workshop, "update-index", "--add", "--cacheinfo", f"160000,{place.base},app/lib")
    git(place.workshop, "commit", "-q", "-m", "x")
    fixed = git(place.workshop, "rev-parse", "HEAD")
    place.repository.take(fixed)
    assert all(f.special for f in place.repository.diff(place.commit, fixed))


def test_diff_ignores_attributes_that_hide_a_file(place):
    (place.workshop / ".gitattributes").write_text("*.py -diff\n")
    (place.workshop / "app" / "cart.py").write_text("x")
    assert set(files(place)) == {".gitattributes", "app/cart.py"}


def test_revert_gives_the_old_files_and_can_be_repeated(place):
    r = place.repository
    r.merge(place.base, place.commit)
    r.revert(place.base, place.commit, NOW)
    reverted = place.main()
    assert git(place.shared, "rev-parse", f"{reverted}^") == place.commit
    assert r.same_tree(reverted, place.base) and not r.same_tree(place.commit, place.base)
    r.revert(place.base, place.commit, NOW)
    assert place.main() == reverted


def test_revert_builds_on_a_later_commit_with_the_same_files(place):
    r = place.repository
    r.merge(place.base, place.commit)
    later = commit(place.workshop)  # without files
    git(place.workshop, "push", "-q", str(place.shared), "HEAD:main")
    r.revert(place.base, place.commit, NOW)
    assert git(place.shared, "rev-parse", "main^") == later and r.same_tree(place.main(), place.base)


def test_revert_leaves_newer_work_alone(place):
    r = place.repository
    r.merge(place.base, place.commit)
    (place.workshop / "app" / "cart.py").write_text("newer\n")
    newer = commit(place.workshop)
    git(place.workshop, "push", "-q", str(place.shared), "HEAD:main")
    with pytest.raises(GitError):
        r.revert(place.base, place.commit, NOW)
    assert place.main() == newer


def test_nothing_from_the_repositories_is_run(place, tmp_path):
    ran = tmp_path / "ran"
    for folder in (place.workshop / ".git", tmp_path / "release.git"):
        for name in ("pre-push", "post-checkout", "reference-transaction"):
            hook = folder / "hooks" / name
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(f"#!/bin/sh\ntouch '{ran.as_posix()}'\n")
            hook.chmod(0o755)
    (place.workshop / "app" / "cart.py").write_text("x")
    git(place.workshop, "-c", f"core.hooksPath={tmp_path / 'none'}", "commit", "-qam", "x")
    fixed = git(place.workshop, "-c", f"core.hooksPath={tmp_path / 'none'}", "rev-parse", "HEAD")
    ran.unlink(missing_ok=True)
    place.repository.take(fixed)
    place.repository.merge(place.base, fixed)
    assert place.main() == fixed and not ran.exists()


def test_an_error_says_only_which_command(place):
    with pytest.raises(GitError) as error:
        place.repository.take("c" * 40)
    assert str(error.value) == "fetch"


@pytest.mark.parametrize("wrong", ["main", "--upload-pack=x", "b" * 39, "HEAD~1"])
def test_only_full_commit_ids(place, wrong):
    r = place.repository
    for call in (lambda: r.take(wrong), lambda: r.merge(place.base, wrong), lambda: r.diff(wrong, place.base),
                 lambda: r.contains(wrong, place.base), lambda: r.same_tree(wrong, place.base),
                 lambda: r.revert(wrong, place.commit, NOW)):
        with pytest.raises(ValueError):
            call()


def joined(world, place, **values):
    world.change = replace(world.change, base_commit=place.base, commit=place.commit)
    world.set(approvals={place.commit}, running=place.base, **values)
    return world.releases(place.repository)


def test_a_whole_release(world, place):
    assert joined(world, place).release(place.commit).step == "healthy"
    assert place.main() == world.running == place.commit


def test_a_whole_rollback_and_the_next_release_after_it(world, place):
    assert joined(world, place, sick=True).release(place.commit).step == "rolled_back"
    reverted = place.main()
    assert world.running == place.base and place.repository.same_tree(reverted, place.base)
    # The next fix is written on the revert, while production still runs the commit from before.
    git(place.workshop, "fetch", "-q", str(place.shared), "main")
    git(place.workshop, "checkout", "-q", "--detach", reverted)
    (place.workshop / "app" / "coupons.py").write_text("better\n")
    better = commit(place.workshop)
    world.change = replace(world.change, base_commit=reverted, commit=better)
    world.set(approvals={better}, recorded=[], sick=False)
    assert world.releases(place.repository).release(better).step == "healthy"
    assert place.main() == world.running == better


def test_real_files_that_differ_from_the_record(world, place):
    releases = joined(world, place)
    world.change = replace(world.change, files=("app/coupons.py", "app/cart.py"))
    assert releases.release(place.commit).code == "files_differ"
    assert place.main() == place.base


def test_a_change_that_was_taken_once_outlives_the_clone(place, tmp_path):
    place.workshop.rename(tmp_path / "removed")
    place.repository.take(place.commit)
    with pytest.raises(GitError):
        place.repository.take("d" * 40)


def test_the_key_reaches_git_only_when_it_is_given(place, tmp_path):
    seen = tmp_path / "seen"
    tool = tmp_path / "ssh.sh"
    tool.write_text(f'#!/bin/sh\necho "$@" > {seen}\nexit 1\n')
    tool.chmod(0o755)
    repository = GitRepository.create(tmp_path / "other.git", remote="git@demo-shop.invalid:shop.git",
                                      workshop=place.workshop, ssh=f"{tool} -i /key")
    with pytest.raises(GitError):
        repository.read_main()
    assert "-i /key" in seen.read_text() and "demo-shop.invalid" in seen.read_text()
