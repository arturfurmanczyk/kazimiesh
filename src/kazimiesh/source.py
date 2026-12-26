"""The service's own copy of an application's code, at the version that runs."""

import re
import shutil
from pathlib import Path

from kazimiesh.workshop.repo import RepoError, run_git

_COMMIT = re.compile(r"[0-9a-f]{40}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,199}")


class CopyError(Exception):
    """The copy was not changed; str() is a reason code."""


def reference(version: str | None, tag: str) -> str:
    """Give the commit or tag that a version stands for. The version comes from the application."""
    if version is None:
        raise CopyError("no_version")
    if _COMMIT.fullmatch(version):
        return version
    name = tag.replace("{version}", version)
    if not _is_plain(name):
        raise CopyError("bad_version")
    return f"refs/tags/{name}"


def _is_plain(name: str) -> bool:
    """Say whether git takes this for the name of one tag or branch, and for nothing else."""
    return bool(_NAME.fullmatch(name)) and ".." not in name and "//" not in name and not name.endswith((".", "/", ".lock"))


def _tip(remote: str, branch: str, ssh: str | None) -> str:
    """Ask the remote for the commit that a branch is at."""
    if not _is_plain(branch):
        raise CopyError("bad_branch")
    wanted = f"refs/heads/{branch}"
    # git also gives other branches whose name ends like this.
    for line in run_git("ls-remote", "--", remote, wanted, ssh=ssh).decode("utf-8", "replace").splitlines():
        commit, _, name = line.partition("\t")
        if name == wanted and _COMMIT.fullmatch(commit):
            return commit
    raise CopyError("no_branch")


def update(folder: Path, remote: str, version: str | None, tag: str, ssh: str | None = None, *, branch: str = "") -> bool:
    """Bring the copy to this version, and say whether it had to change.

    The new copy is made beside the old one and takes its place when it is whole. `ssh` is the
    command with which git reaches the remote; it carries the key. With `branch` the copy follows
    that branch, wherever it was moved, and the version does not matter."""
    new, old = folder.with_name(f"{folder.name}.new"), folder.with_name(f"{folder.name}.old")
    try:
        if not folder.exists() and old.exists():
            old.rename(folder)  # cut off between the two renames below
        wanted = _tip(remote, branch, ssh) if branch else reference(version, tag)
        if _is_at(folder, wanted):
            return False
        for left in (new, old):
            if left.exists():
                shutil.rmtree(left)
        new.mkdir(parents=True)
        run_git("init", "-q", "--template=", cwd=new)
        # Under another name, because git does not fetch into the branch that a new repository is on.
        target = (f"+refs/heads/{branch}:refs/remotes/origin/{branch}" if branch
                  else f"+{wanted}:{wanted}" if wanted.startswith("refs/") else wanted)
        run_git("fetch", "-q", "--no-tags", "--no-recurse-submodules", "--", remote, target, cwd=new, ssh=ssh)
        run_git("checkout", "-q", "--detach", f"{wanted}^{{commit}}", cwd=new)
        if folder.exists():
            folder.rename(old)
        new.rename(folder)
        shutil.rmtree(old, ignore_errors=True)
    except RepoError:
        raise CopyError("git_failed") from None
    except OSError:
        raise CopyError("not_written") from None
    return True


def _is_at(folder: Path, wanted: str) -> bool:
    if not (folder / ".git").is_dir():
        return False
    try:
        return run_git("rev-parse", "--verify", "HEAD^{commit}", cwd=folder) == run_git(
            "rev-parse", "--verify", f"{wanted}^{{commit}}", cwd=folder)
    except RepoError:
        return False
