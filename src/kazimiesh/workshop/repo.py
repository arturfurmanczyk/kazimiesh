"""The workshop's own clone of the code. The source repository is only read.

Git runs without the user's and the system's configuration and without hooks. The clone, with its
.git folder, is never shown to the code under test, which only gets an export of the files.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

from kazimiesh.diagnosis.code import Hiding, holds_private_key

_COMMIT = re.compile(r"[0-9a-f]{40}")
_AUTHOR = ("Kazimiesh workshop", "workshop@kazimiesh.invalid")
_DIFF = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--text")
_TIMEOUT_S = 300


class RepoError(RuntimeError):
    """Git could not do it, or the copy is not as expected; str() is a reason code."""


def run_git(*args: str, cwd: Path | None = None, config: Path | None = None, ssh: str | None = None) -> bytes:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull if config is None else str(config),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_LITERAL_PATHSPECS="1",
    )
    if ssh is not None:
        env["GIT_SSH_COMMAND"] = ssh
    command = ["git"]
    for setting in (f"core.hooksPath={os.devnull}", "core.fsmonitor=false", "core.autocrlf=false",
                    "core.longpaths=true", "gc.auto=0"):
        command += ["-c", setting]
    try:
        done = subprocess.run(
            [*command, *args], cwd=cwd, env=env, capture_output=True, stdin=subprocess.DEVNULL,
            timeout=_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise RepoError("git_failed") from None
    if done.returncode:
        raise RepoError("git_failed")
    return done.stdout


def _trust(source: Path, config: Path) -> None:
    """Another user may own the copy of the code. The process that reads it for a clone gets no "-c",
    only this file, which says so for this one folder."""
    config.write_text("", encoding="utf-8")
    for folder in (source.resolve(), source.resolve() / ".git"):
        run_git("config", "--file", str(config), "--add", "safe.directory", folder.as_posix())


def head(source: Path) -> str:
    """Give the commit that the copy of the code is at."""
    source = Path(source).resolve()
    commit = run_git("-c", f"safe.directory={source.as_posix()}", "rev-parse", "--verify", "HEAD^{commit}",
                  cwd=source).decode().strip()
    if not _COMMIT.fullmatch(commit):
        raise RepoError("git_failed")
    return commit


class WorkCopy:
    def __init__(self, path: Path, base: str, branch: str):
        self.path = path
        self.base = base
        self.branch = branch

    @classmethod
    def create(cls, source: Path, base: str, path: Path, branch: str) -> "WorkCopy":
        """Clone `source` to the new folder `path` and start `branch` at the full commit `base`."""
        if not _COMMIT.fullmatch(base):
            raise RepoError("not_a_full_commit")
        if path.exists():
            raise RepoError("copy_exists")
        trust = path.with_name("source.gitconfig")
        _trust(Path(source), trust)
        # Without --no-local the objects would be hard links into the source.
        run_git("clone", "-q", "--no-local", "--no-checkout", "--no-tags", "--",
             str(Path(source).resolve()), str(path), config=trust)
        run_git("checkout", "-q", "-b", branch, f"{base}^{{commit}}", cwd=path)
        return cls(path, base, branch)

    def tree(self) -> Mapping[str, str]:
        """Give the git mode of every file at the base."""
        entries = run_git("ls-tree", "-r", "-z", "--full-tree", self.base, cwd=self.path).split(b"\0")
        tree = {}
        for entry in filter(None, entries):
            meta, _, name = entry.partition(b"\t")
            tree[name.decode("utf-8", "surrogateescape")] = meta.split()[0].decode("ascii")
        return tree

    def reset(self) -> None:
        run_git("reset", "-q", "--hard", self.base, cwd=self.path)
        run_git("clean", "-q", "-ffdx", cwd=self.path)

    def write(self, files: Mapping[str, str]) -> None:
        """Write and stage files whose paths were already checked."""
        for name, content in files.items():
            target = self.path
            for part in name.split("/"):
                target = target / part
                if target.is_symlink() or os.path.isjunction(target):
                    raise RepoError("link_in_path")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content.encode("utf-8"))
        run_git("add", "-f", "--", *files, cwd=self.path)

    def commit(self, message: str) -> str:
        name, email = _AUTHOR
        run_git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-q", "--no-verify",
             "--no-gpg-sign", "-m", message, cwd=self.path)
        return self._rev("HEAD")

    def diff(self, commit: str) -> str:
        return run_git("diff", *_DIFF, "-U20", self.base, commit, "--", cwd=self.path).decode("utf-8", "replace")

    def files(self, commit: str) -> tuple[str, ...]:
        out = run_git("diff", "--name-only", "-z", "--no-renames", self.base, commit, "--", cwd=self.path)
        return tuple(sorted(name.decode("utf-8", "surrogateescape") for name in out.split(b"\0") if name))

    def export(self, stage: Path, hiding: Hiding = Hiding()) -> bool:
        """Write the staged files, without what is hidden and nothing of git, to the new folder
        `stage`. Say whether something was left out."""
        left_out = False
        stage.mkdir(parents=True)
        run_git("checkout-index", "-a", "-f", f"--prefix={stage.resolve().as_posix()}/", cwd=self.path)
        # What a test prints goes to the author, so the code under test does not get it either.
        for folder, folders, names in os.walk(stage):
            above = Path(folder).relative_to(stage).parts
            for name in [n for n in folders if hiding.hides([*above, n], folder=True)]:
                folders.remove(name)
                left_out = True
                if os.path.islink(os.path.join(folder, name)):
                    os.unlink(os.path.join(folder, name))
                else:
                    shutil.rmtree(os.path.join(folder, name))
            for name in names:
                file = Path(folder, name)
                if hiding.hides([*above, name]) or (not file.is_symlink() and holds_private_key(file.read_bytes())):
                    file.unlink()
                    left_out = True
        # The tests run as another user, whatever the umask of the service is.
        for folder, _, names in os.walk(stage):
            os.chmod(folder, 0o755)
            for name in names:
                file = os.path.join(folder, name)
                if not os.path.islink(file):
                    os.chmod(file, 0o755 if os.stat(file).st_mode & 0o100 else 0o644)
        return left_out

    def check_unchanged(self, commit: str) -> None:
        """Raise unless the branch is still exactly at `commit`."""
        head = run_git("symbolic-ref", "HEAD", cwd=self.path).decode().strip()
        if head != f"refs/heads/{self.branch}" or self._rev(head) != commit:
            raise RepoError("commit_changed")

    def _rev(self, name: str) -> str:
        return run_git("rev-parse", "--verify", name, cwd=self.path).decode().strip()
