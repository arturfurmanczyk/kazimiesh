"""The release part's own copy of the repository. It moves main only from an expected commit."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from kazimiesh.release.connector import COMMIT
from kazimiesh.release.gate import ChangedFile

_NONE, _PLAIN, _RUNNABLE = "000000", "100644", "100755"


class GitError(Exception):
    """A git command failed; str() is its name and nothing it wrote."""


class GitRepository:
    """`path` is a bare repository that only this part can write: whoever writes its settings
    could run programs beside the key. From the workshop come commits, and nothing else."""

    def __init__(self, path: Path, *, remote: str, workshop: Path, branch: str = "main", timeout_s: int = 120,
                 ssh: str | None = None) -> None:
        """`ssh` is the command with which git reaches the remote; it carries the key."""
        for name in (remote, branch):
            if not name or name.startswith("-"):
                raise ValueError("this name cannot be used with git")
        self._path = path.resolve()
        self._settings = self._path / "kazimiesh.config"
        self._remote = remote
        self._workshop = workshop
        self._main = f"refs/heads/{branch}"
        self._timeout_s = timeout_s
        self._ssh = ssh
        self._ready = True

    @classmethod
    def create(cls, path: Path, **options) -> GitRepository:
        """Nothing is touched yet: a folder that cannot be used must not stand in the way of a rollback,
        which can do without git. It is made ready before the first command, as a part of it."""
        repository = cls(path, **options)
        repository._ready = False
        return repository

    def _prepare(self) -> None:
        self._ready = True
        try:
            self._path.mkdir(parents=True, exist_ok=True)
            # Only one release part works here, so a lock can only be left by a process that was killed.
            for left in self._path.rglob("*.lock"):
                left.unlink(missing_ok=True)
            # Another user owns the workshop. The process that reads it gets no "-c", only this file.
            workshop = self._workshop.resolve()
            lines = ["[safe]"]
            for folder in (workshop, workshop / ".git"):
                name = folder.as_posix().replace("\\", "\\\\").replace('"', '\\"')
                lines.append(f'\tdirectory = "{name}"')
            draft = self._settings.with_suffix(".part")
            draft.write_text("\n".join([*lines, ""]), encoding="utf-8")
            os.replace(draft, self._settings)
            self._git("init", "-q", "--bare", "--template=")
        except (OSError, GitError):
            self._ready = False
            raise GitError("init") from None

    def take(self, commit: str) -> None:
        """Bring the commit from the workshop, and main from where it is shared."""
        _full(commit)
        options = ("--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc")
        # The workshop removes its clones; what was taken once stays here.
        if not self._ask("show-ref", "--verify", "--quiet", f"refs/changes/{commit}"):
            self._git("fetch", *options, "--", str(self._workshop.resolve()), f"+{commit}:refs/changes/{commit}")
        self._git("fetch", *options, "--", self._remote, f"+{self._main}:refs/shared/main")

    def read_main(self) -> str:
        """Ask where main is now, not where it was at the last fetch."""
        lines = self._git("ls-remote", "--", self._remote, self._main).splitlines()
        found = [line.split("\t")[0] for line in lines if line.endswith(f"\t{self._main}")]
        if len(found) != 1 or not COMMIT.fullmatch(found[0]):
            raise GitError("ls-remote")
        return found[0]

    def contains(self, commit: str, ancestor: str) -> bool:
        _full(commit, ancestor)
        return self._ask("merge-base", "--is-ancestor", ancestor, commit)

    def same_tree(self, one: str, other: str) -> bool:
        _full(one, other)
        return self._tree(one) == self._tree(other)

    def diff(self, base: str, commit: str) -> list[ChangedFile]:
        _full(base, commit)
        # A renamed file counts under both names.
        fields = self._git("diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-ext-diff", "--no-textconv",
                           "--ignore-submodules=none", base, commit).split("\0")[:-1]
        files = []
        for entry, path in zip(fields[::2], fields[1::2], strict=True):
            old_mode, new_mode, _, _, status = entry.removeprefix(":").split(" ")
            plain = (old_mode, new_mode) == (_NONE, _PLAIN) if status == "A" else (
                status == "M" and old_mode == new_mode and new_mode in (_PLAIN, _RUNNABLE))
            files.append(ChangedFile(path, added=status == "A", special=not plain))
        return files

    def patch(self, base: str, commit: str) -> str:
        """Give every changed line. Nothing is left out as binary, whatever the files say of themselves."""
        _full(base, commit)
        return self._git("diff-tree", "-p", "--text", "--no-color", "--no-renames", "--no-ext-diff", "--no-textconv",
                         "--ignore-submodules=none", base, commit)

    def merge(self, base: str, commit: str) -> None:
        """Move main from `base` to `commit`, or raise. No new commit is made: what was tested goes out."""
        _full(base, commit)
        self._git("push", "--quiet", "--no-verify", "--no-follow-tags", "--recurse-submodules=no",
                  f"--force-with-lease={self._main}:{base}", "--", self._remote, f"{commit}:{self._main}")

    def revert(self, base: str, commit: str, now: datetime) -> None:
        """Give main the files of `base` again, with a new commit on top. May be repeated.

        Raises when main has other files than `commit`: newer work stays."""
        _full(base, commit)
        main = self.read_main()
        if main != commit:
            self._git("fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", "--no-auto-gc",
                      "--", self._remote, f"+{self._main}:refs/shared/main")
            if self.same_tree(main, base):
                return
            if not self.same_tree(main, commit):
                raise GitError("revert")
        reverted = self._git("commit-tree", self._tree(base), "-p", main,
                             "-m", f"Take back {commit}", now=now).strip()
        self.merge(main, reverted)

    def _tree(self, commit: str) -> str:
        return self._git("rev-parse", "--verify", "--end-of-options", f"{commit}^{{tree}}").strip()

    def _ask(self, *words: str) -> bool:
        result = self._run(words)
        if result.returncode not in (0, 1):
            raise GitError(words[0])
        return result.returncode == 0

    def _git(self, *words: str, now: datetime | None = None) -> str:
        result = self._run(words, now)
        if result.returncode:
            raise GitError(words[0])
        return result.stdout.decode("utf-8", "surrogateescape")

    def _run(self, words: tuple[str, ...], now: datetime | None = None) -> subprocess.CompletedProcess:
        if not self._ready:
            self._prepare()
        environment = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        environment |= {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self._settings), "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",  # a replacement would show another diff than the one deployed
        }
        if self._ssh is not None:
            environment["GIT_SSH_COMMAND"] = self._ssh
        if now is not None:
            for who in ("AUTHOR", "COMMITTER"):
                environment |= {f"GIT_{who}_NAME": "kazimiesh", f"GIT_{who}_EMAIL": "kazimiesh@localhost",
                                f"GIT_{who}_DATE": now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")}
        command = ["git", "--git-dir", str(self._path), "-c", f"core.hooksPath={os.devnull}",
                   "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "fetch.fsckObjects=true", *words]
        try:
            return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=environment, timeout=self._timeout_s)
        except (OSError, subprocess.TimeoutExpired):
            raise GitError(words[0]) from None


def _full(*commits: str) -> None:
    if not all(isinstance(commit, str) and COMMIT.fullmatch(commit) for commit in commits):
        raise ValueError("a full commit id is needed")
