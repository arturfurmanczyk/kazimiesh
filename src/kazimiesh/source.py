"""The service's own copy of an application's code, at the version that runs."""

import re
import shutil
from pathlib import Path

from kazimiesh.workshop.repo import RepoError, run_git

_COMMIT = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/-]{0,199}")


class CopyError(Exception):
    """The copy was not changed; str() is a reason code."""


def reference(version: str | None, tag: str) -> str:
    """Give the commit or tag that a version stands for. The version comes from the application."""
    if version is None:
        raise CopyError("no_version")
    if _COMMIT.fullmatch(version):
        return version
    name = tag.replace("{version}", version)
    if not _TAG.fullmatch(name) or ".." in name or "//" in name or name.endswith((".", "/", ".lock")):
        raise CopyError("bad_version")
    return f"refs/tags/{name}"


def update(folder: Path, remote: str, version: str | None, tag: str, ssh: str | None = None) -> bool:
    """Bring the copy to this version, and say whether it had to change.

    The new copy is made beside the old one and takes its place when it is whole. `ssh` is the
    command with which git reaches the remote; it carries the key."""
    new, old = folder.with_name(f"{folder.name}.new"), folder.with_name(f"{folder.name}.old")
    try:
        if not folder.exists() and old.exists():
            old.rename(folder)  # cut off between the two renames below
        wanted = reference(version, tag)
        if _is_at(folder, wanted):
            return False
        for left in (new, old):
            if left.exists():
                shutil.rmtree(left)
        new.mkdir(parents=True)
        run_git("init", "-q", "--template=", cwd=new)
        target = f"+{wanted}:{wanted}" if wanted.startswith("refs/") else wanted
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
