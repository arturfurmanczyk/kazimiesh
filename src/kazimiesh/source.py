"""The service's own copy of an application's code, at the version that runs."""

import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from kazimiesh.core.settings import is_git_name
from kazimiesh.workshop.repo import RepoError, run_git

_COMMIT = re.compile(r"[0-9a-f]{40}")
_MARK = "Kazimiesh-Card:"
_IDEA_MARK = "Kazimiesh-Idea:"  # apart from the cards: both are numbered from 1


def is_commit(version: str | None) -> bool:
    return version is not None and _COMMIT.fullmatch(version) is not None


def mark(app_id: str, card_id: int) -> str:
    """Give the line in a commit message that says for which card the commit is."""
    return f"{_MARK} {app_id}/{card_id}"


def idea_mark(app_id: str, idea_id: int) -> str:
    """The same for an idea."""
    return f"{_IDEA_MARK} {app_id}/{idea_id}"


class CopyError(Exception):
    """The copy was not changed; str() is a reason code."""


def reference(version: str | None, tag: str) -> str:
    """Give the commit or tag that a version stands for. The version comes from the application."""
    if version is None:
        raise CopyError("no_version")
    if _COMMIT.fullmatch(version):
        return version
    name = tag.replace("{version}", version)
    if not is_git_name(name):
        raise CopyError("bad_version")
    return f"refs/tags/{name}"


def _tip(remote: str, branch: str, ssh: str | None) -> str:
    """Ask the remote for the commit that a branch is at."""
    if not is_git_name(branch):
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


def marked_cards(folder: Path, app_id: str, version: str | None) -> dict[int, datetime]:
    """Find the cards that commits of the running version are for, each with its newest commit's time.

    An application may report the commit it runs, while its branch, and the copy, are already further on."""
    return _marked(folder, app_id, version, _MARK)


def marked_ideas(folder: Path, app_id: str, version: str | None) -> dict[int, datetime]:
    """The same for ideas."""
    return _marked(folder, app_id, version, _IDEA_MARK)


def _marked(folder: Path, app_id: str, version: str | None, prefix: str) -> dict[int, datetime]:
    line = re.compile(rf"^[ \t]*{prefix}[ \t]*(\S+)/([1-9][0-9]{{0,17}})[ \t\r]*$", re.IGNORECASE | re.MULTILINE)
    commit = version if is_commit(version) else "HEAD"
    try:
        out = run_git("log", "-z", "--format=%ct%n%B", "--fixed-strings", "--regexp-ignore-case", f"--grep={prefix}",
                      "--end-of-options", commit, "--", cwd=folder)
    except RepoError:
        raise CopyError("marks_unread") from None
    found: dict[int, datetime] = {}
    for entry in filter(None, out.decode("utf-8", "replace").split("\0")):
        seconds, _, message = entry.partition("\n")
        for app, number in line.findall(message):
            if app == app_id:
                moment = datetime.fromtimestamp(int(seconds), UTC)
                found[int(number)] = max(moment, found.get(int(number), moment))
    return found


def _is_at(folder: Path, wanted: str) -> bool:
    if not (folder / ".git").is_dir():
        return False
    try:
        return run_git("rev-parse", "--verify", "HEAD^{commit}", cwd=folder) == run_git(
            "rev-parse", "--verify", f"{wanted}^{{commit}}", cwd=folder)
    except RepoError:
        return False
