"""An invented application: its production, its main branch, its owner, and a process that can die."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from kazimiesh.core.changes import ReadyChange
from kazimiesh.core.settings import AppSettings, ReleaseSettings, Source
from kazimiesh.core.types import Risk
from kazimiesh.release.connector import ConnectorError, Health, NotNow
from kazimiesh.release.flow import Releases
from kazimiesh.release.gate import ChangedFile
from kazimiesh.release.repository import GitError

BASE, COMMIT, REVERT, OTHER = "a" * 40, "b" * 40, "c" * 40, "d" * 40


class Crash(BaseException):
    """The process died here."""


class World:
    def __init__(self, tmp_path, *, autonomy=1, sick=False, migration=False):
        self.locks = tmp_path
        self.app = AppSettings("demo-shop", "Demo shop", Source("shop.invalid", "deployer"), "app", autonomy=autonomy,
                               release=ReleaseSettings(enabled=True, remote="shared"))
        path = "db/migrations/0002.py" if migration else "app/coupons.py"
        self.change = ReadyChange(
            card_id=1, app_id="demo-shop", base_commit=BASE, commit=COMMIT, files=(path,), tests_passed=True,
            review_passed=True, author_model="model-a", reviewer_model="model-b", has_migration=migration, risk=Risk.LOW)
        self.now = datetime(2026, 1, 31, 7, tzinfo=UTC)
        self.window = None
        # What survives a crash.
        self.approvals, self.rejections = {COMMIT}, set()
        self.recorded = []
        self.others = []  # other releases that never ended
        self.main = BASE
        self.trees = {BASE: "old", COMMIT: "new", REVERT: "old", OTHER: "other"}
        self.files = [ChangedFile(path, added=True)]
        self.on_base = True
        self.running, self.previous = BASE, {}
        self.sick = sick  # the new version does not work
        self.down = False
        self.refusals = 0  # so many deploys the server puts off
        self.deploys = self.rollbacks = 0
        self.broken = set()  # operations that fail
        self.told = []
        self.automatic = None
        self.paused = False
        # Where the process dies, counted in side effects.
        self.log = []
        self.crash_at = set()

    def point(self, name):
        self.log.append(name)
        if len(self.log) - 1 in self.crash_at:
            raise Crash(name)

    def effect(self, name, error, act):
        """The process can die just before and just after every effect."""
        self.point(f"before {name}")
        if name in self.broken:
            raise error
        act()
        self.point(f"after {name}")

    def releases(self, repository=None):
        """A new process: nothing is kept in memory."""
        return Releases(self.app, store=self, repository=repository or self, connector=Production(self), owner=self,
                        locks=self.locks, clock=lambda: self.now, window=self.window, automatic=self.automatic,
                        paused=lambda: self.paused)

    def set(self, **values):
        for name, value in values.items():
            setattr(self, name, value)

    # ReleaseStore
    def get(self, app_id, commit):
        return self.change if (app_id, commit) == ("demo-shop", self.change.commit) else None

    def save(self, change, now, material): ...
    def approve(self, app_id, commit, now): ...

    def approved(self, app_id, commit):
        return commit in self.approvals

    def rejected(self, app_id, commit):
        return commit in self.rejections

    def record_step(self, app_id, commit, step, now):
        self.effect(f"record {step}", RuntimeError("database"), lambda: self.recorded.append(step))

    def steps(self, app_id, commit):
        return tuple(self.recorded)

    def unfinished(self, app_id):
        open_ = self.recorded and self.recorded[-1] in ("merging", "merged", "deployed", "rolling_back")
        return [*self.others, *([self.change.commit] if open_ else [])]

    # Repository
    def take(self, commit):
        if "take" in self.broken:
            raise GitError("fetch")

    def read_main(self):
        if "read" in self.broken:
            raise GitError("ls-remote")
        return self.main

    def contains(self, commit, ancestor):
        history = {COMMIT: {BASE}, REVERT: {BASE, COMMIT}}
        return commit == ancestor or ancestor in history.get(commit, set()) and self.on_base

    def diff(self, base, commit):
        if "diff" in self.broken:
            raise GitError("diff-tree")
        return self.files

    def patch(self, base, commit):
        return "the patch"

    def same_tree(self, one, other):
        return self.trees.get(one, one) == self.trees.get(other, other)

    def merge(self, base, commit):
        def act():
            if self.main != base:
                raise GitError("push")
            self.main = commit
        self.effect("merge", GitError("push"), act)

    def revert(self, base, commit, now):
        def act():
            if self.main != REVERT and not self.same_tree(self.main, commit):
                raise GitError("push")
            self.main = REVERT
        self.effect("revert", GitError("push"), act)

    # Owner
    def tell(self, app_id, card_id, event, code):
        self.effect("tell", RuntimeError("secret address"), lambda: self.told.append((str(event), code)))
        return True


class Production:
    """Keeps the promises that the connector contract asks of the server."""

    def __init__(self, world):
        self.world = world

    def deploy(self, commit):
        def act():
            w = self.world
            if w.refusals:
                w.refusals -= 1
                w.point("refused")
                raise NotNow
            w.deploys += 1
            w.running, w.previous[commit] = commit, w.running
        self.world.effect("deploy", ConnectorError("exit_1"), act)

    def health(self):
        w = self.world
        w.point("health")
        if w.down:
            return Health(False, None)
        return Health(not (w.sick and w.running == w.change.commit), w.running)

    def rollback(self, commit):
        def act():
            w = self.world
            w.rollbacks += 1
            if w.running == commit:
                w.running = w.previous[commit]
        self.world.effect("rollback", ConnectorError("timeout"), act)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def new_world(tmp_path):
    return lambda **options: World(tmp_path, **options)


@pytest.fixture
def ids():
    return SimpleNamespace(BASE=BASE, COMMIT=COMMIT, REVERT=REVERT, OTHER=OTHER, Crash=Crash)
