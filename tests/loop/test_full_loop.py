"""The whole loop on the invented shop: real git, real tests, an invented server."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from change_helpers import NOW, add_card, cards_of

from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.db import connect, transaction
from kazimiesh.core.settings import AppSettings, ReleaseSettings, Settings, Source, WorkshopSettings
from kazimiesh.core.types import CardStatus, NotAllowed, Risk
from kazimiesh.demo.loop import COMMAND, Shop
from kazimiesh.nightly import night
from kazimiesh.release.connector import Health


class Crash(BaseException):
    """The process died here."""


class World:
    def __init__(self, tmp_path, *, level=1, risk=Risk.LOW, **release):
        self.shop = Shop(tmp_path)
        self.server = self.shop.server
        app = AppSettings(
            "demo-shop", "Demo shop", Source("demo.invalid", "demo"), str(self.shop.code), autonomy=level,
            workshop=WorkshopSettings(enabled=True, command=COMMAND),
            release=ReleaseSettings(**({"enabled": True, "remote": str(self.shop.shared)} | release)))
        self.settings = Settings(apps=(app,))
        self.conn = connect(tmp_path / "kazimiesh.db")
        self.store = SqliteChanges(self.conn)
        self.now = NOW
        self.card = add_card(self.conn, settings=self.settings, risk=risk)
        self.base = self.shop.main()

    def set_app(self, **values):
        self.settings = replace(self.settings, apps=(replace(self.settings.apps[0], **values),))

    def repair(self):
        # The card of the helpers names shop/cart.py, which the scripted author can mend.
        self.shop.repair(self.settings, self.conn, lambda: self.now)
        return self.view

    @property
    def view(self):
        return self.store.of_card(self.card.id)[0]

    def approve(self):
        self.store.approve("demo-shop", self.view.change.commit, self.now)

    def release(self, **passed):
        self.now += timedelta(**passed)
        self.shop.release(self.settings, self.conn, lambda: self.now)
        return [step for step, _ in self.view.steps]

    def told(self):
        return [(row[0], row[1]) for row in self.conn.execute("SELECT event, code FROM messages ORDER BY id")]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_from_the_card_to_the_measurement(world):
    view = world.repair()
    assert view.change.tests_passed and view.change.review_passed and "+    price" not in view.material.diff
    assert world.release() == [] and world.server.running == world.base  # no yes yet
    world.approve()
    assert world.release() == [Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY]
    assert world.server.running == world.shop.main() == view.change.commit
    cards = cards_of(world.conn, world.settings)
    assert cards.get(world.card.id).release_day == NOW.date()
    night(world.settings, world.conn, lambda app: lambda: "", world.now + timedelta(days=1))
    assert cards.get(world.card.id).status == CardStatus.MEASURING
    assert len(world.release(minutes=5)) == 4 and world.told() == [("change_ready", None)]


def test_a_failed_check_takes_the_change_back(world):
    world.repair()
    world.approve()
    world.server.next_is_sick = True
    assert world.release()[-1] == Step.ROLLED_BACK and world.view.code == "health_failed"
    assert world.server.running == world.base
    assert ("rolled_back", "health_failed") in world.told()
    assert cards_of(world.conn, world.settings).get(world.card.id).release_day is None
    # The owner may have another written, on the main that holds the old files again.
    world.store.ask_again(world.card.id, world.now)
    world.now += timedelta(minutes=1)
    assert world.repair().change.base_commit == world.shop.main() != world.base
    world.approve()
    assert world.release()[-1] == Step.HEALTHY


@pytest.mark.parametrize("at", ["deploy", "health", "rollback"])
def test_a_process_that_dies_is_made_up_after_the_start(world, at, monkeypatch):
    world.repair()
    world.approve()
    if at == "rollback":
        world.server.next_is_sick = True
    calls = []
    real = getattr(world.server, at)

    def dies(*given):
        calls.append(1)
        # The first health check is the one before the release.
        if len(calls) == (2 if at == "health" else 1):
            raise Crash
        return real(*given)

    monkeypatch.setattr(world.server, at, dies)
    with pytest.raises(Crash):
        world.release()
    assert world.store.unfinished("demo-shop") == [world.view.change.commit]
    assert world.release(minutes=1)[-1] == Step.ROLLED_BACK
    assert world.server.running == world.base and world.view.code == "interrupted"
    assert world.store.unfinished("demo-shop") == []


def test_a_process_that_dies_before_the_card_is_told_makes_it_up(world, monkeypatch):
    from kazimiesh.releases import ReleasePart

    world.repair()
    world.approve()
    with monkeypatch.context() as patch:
        patch.setattr(ReleasePart, "_tell_cards", lambda *_: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            world.release()
    cards = cards_of(world.conn, world.settings)
    assert cards.get(world.card.id).release_day is None
    world.release(days=2)
    assert cards.get(world.card.id).release_day == NOW.date()  # the day of the release, not of the repair


def test_a_commit_made_after_the_yes_does_not_go_out(world, git_in):
    view = world.repair()
    world.approve()
    # Somebody changes the clone: the yes is for the old commit, and that one goes out.
    (view.material.path / "shop" / "cart.py").write_text("evil = True\n")
    git_in(view.material.path, "commit", "-aqm", "evil")
    assert world.release()[-1] == Step.HEALTHY
    assert world.server.running == view.change.commit
    assert "evil" not in git_in(world.shop.shared, "show", "main:shop/cart.py")


def test_a_newer_change_needs_a_new_yes(world):
    old = world.repair()
    world.approve()
    changed = replace(old.change, commit="c" * 40)
    world.store.save(changed, world.now, old.material)
    assert world.release() == [] and world.server.running == world.base
    assert world.store.steps("demo-shop", old.change.commit) == ()


def test_releases_that_are_off_touch_nothing(world):
    world.repair()
    world.approve()
    world.set_app(release=replace(world.settings.apps[0].release, enabled=False))
    assert world.release() == [] and world.server.running == world.base == world.shop.main()


def test_main_that_moved_sends_the_change_back_to_the_workshop(world, git_in):
    first = world.repair()
    world.approve()
    (world.shop.code / "README").write_text("new\n")
    git_in(world.shop.code, "add", "-A")
    git_in(world.shop.code, "commit", "-qm", "other work")
    git_in(world.shop.code, "push", "-q", str(world.shop.shared), "HEAD:main")
    world.server.running = world.shop.main()
    assert world.release() == [] and world.view.outdated
    with pytest.raises(NotAllowed):
        world.approve()
    second = world.repair()
    assert second.change.commit != first.change.commit and second.change.base_commit == world.shop.main()
    assert world.release() == []  # the old yes is not for this one
    world.approve()
    assert world.release()[-1] == Step.HEALTHY


def test_the_hours_are_kept(tmp_path):
    hours = (datetime(2026, 1, 1, 7).time(), datetime(2026, 1, 1, 9).time())
    world = World(tmp_path, window=hours, zone="UTC")
    world.repair()
    world.approve()
    assert world.release() == [] and world.view.code == "outside_window"
    world.now = world.now.replace(hour=8) + timedelta(days=1)
    assert world.release()[-1] == Step.HEALTHY


def test_level_3_asks_only_for_a_risky_card(tmp_path):
    (tmp_path / "low").mkdir()
    world = World(tmp_path / "low", level=3)
    world.repair()
    assert world.told() == []
    assert world.release()[-1] == Step.HEALTHY and world.told() == [("released", None)]
    (tmp_path / "high").mkdir()
    world = World(tmp_path / "high", level=3, risk=Risk.MEDIUM)
    world.repair()
    assert world.release() == [] and world.release(minutes=5) == [] and world.told() == [("change_ready", None)]
    world.approve()
    assert world.release()[-1] == Step.HEALTHY


def test_the_owner_takes_a_released_change_back(world):
    world.repair()
    world.approve()
    world.release()
    night(world.settings, world.conn, lambda app: lambda: "", world.now)
    world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
    assert world.release(minutes=1)[-1] == Step.ROLLED_BACK and world.view.code == "asked"
    assert world.server.running == world.base
    # There is nothing to measure any more, and the problem waits again.
    assert cards_of(world.conn, world.settings).get(world.card.id).status == CardStatus.CLOSED
    state, failed = world.conn.execute("SELECT state, failed_fixes FROM problems").fetchone()
    assert (state, failed) == ("queued", 1)
    steps = world.release(minutes=1)
    assert steps == world.release(minutes=1)


def test_an_order_does_not_wait_for_the_shared_repository(world):
    world.repair()
    world.approve()
    world.release()
    world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
    shared = world.shop.shared
    shared.rename(shared.with_name("away"))
    assert world.release()[-1] == Step.FAILED and world.server.running == world.base
    assert world.told()[-1] == ("failed", "not_reverted")
    shared.with_name("away").rename(shared)
    assert world.shop.main() == world.view.change.commit  # asked again, main goes back as well
    world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK and world.shop.main() != world.view.change.commit


def judged_worse(world):
    with transaction(world.conn):
        world.conn.execute("UPDATE cards SET status = 'closed'")
        world.conn.execute("INSERT INTO verdicts (card_id, verdict, first_day, last_day, final, decided_at)"
                           " VALUES (1, 'worse', '2026-01-06', '2026-01-20', 1, '2026-01-21T00:00:00Z')")


@pytest.mark.parametrize("level, last", [(1, Step.HEALTHY), (3, Step.ROLLED_BACK)])
def test_a_change_that_made_it_worse(tmp_path, level, last):
    world = World(tmp_path, level=level)
    world.repair()
    if level == 1:
        world.approve()
    world.release()
    judged_worse(world)
    assert world.release(days=16)[-1] == last
    events = [event for event, _ in world.told()]
    assert ("rollback_proposed" in events) == (level == 1)
    world.release(minutes=5)
    assert [event for event, _ in world.told()] == events
    if level == 1:  # the owner may still ask, and the proposal does not swallow the order
        world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
        assert world.release(minutes=5)[-1] == Step.ROLLED_BACK


def test_a_sick_application_gets_no_release_and_the_owner_hears_once(world, monkeypatch):
    world.repair()
    world.approve()
    monkeypatch.setattr(world.server, "health", lambda: Health(False, world.base))
    for _ in range(3):
        assert world.release(minutes=1) == []
    assert world.told() == [("change_ready", None), ("waiting", "production_unhealthy")]


def test_a_lock_that_git_left_behind_stops_no_rollback(world, monkeypatch):
    world.repair()
    world.approve()
    world.server.sick = True
    monkeypatch.setattr(world.server, "health", lambda: (_ for _ in ()).throw(Crash()) if world.server.running != world.base
                        else Health(True, world.base))
    with pytest.raises(Crash):
        world.release()
    monkeypatch.undo()
    world.server.sick = False
    for place in world.shop.folder.rglob("kazimiesh.config"):
        for name in ("kazimiesh.config.lock", "config.lock", "packed-refs.lock"):
            place.with_name(name).write_text("")
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK
    assert world.server.running == world.base


def test_a_repository_that_cannot_be_used_stops_no_rollback(world, monkeypatch):
    from kazimiesh.release.repository import GitError, GitRepository

    world.repair()
    world.approve()
    monkeypatch.setattr(world.server, "health", lambda: (_ for _ in ()).throw(Crash()) if world.server.running != world.base
                        else Health(True, world.base))
    with pytest.raises(Crash):
        world.release()
    monkeypatch.undo()

    def full(self):
        raise GitError("init")

    monkeypatch.setattr(GitRepository, "_prepare", full)
    assert world.release(minutes=5)[-1] == Step.FAILED  # main still has it: the owner is needed
    assert world.server.running == world.base and world.told()[-1] == ("failed", "not_reverted")


def stuck(world, monkeypatch):
    """A push that is always refused."""
    from kazimiesh.release.repository import GitError, GitRepository

    def refused(self, *_):
        raise GitError("push")

    world.repair()
    world.approve()
    with monkeypatch.context() as patch:
        patch.setattr(GitRepository, "merge", refused)
        assert world.release() == [Step.MERGING]


def test_the_owner_stops_a_release_that_cannot_go_on(world, monkeypatch):
    stuck(world, monkeypatch)
    world.store.reject("demo-shop", world.view.change.commit, world.now)
    assert world.release(minutes=5) == [Step.MERGING, Step.ROLLED_BACK]
    assert world.view.over and world.shop.main() == world.server.running == world.base


def test_a_no_after_the_merge_brings_main_back(world, monkeypatch):
    world.repair()
    world.approve()
    commit = world.view.change.commit
    record = SqliteChanges.record_step

    def then_no(self, app_id, commit, step, now):
        record(self, app_id, commit, step, now)
        if step == Step.MERGED:
            self.reject(app_id, commit, now)

    monkeypatch.setattr(SqliteChanges, "record_step", then_no)
    assert world.release() == [Step.MERGING, Step.MERGED, Step.ROLLED_BACK]
    assert world.server.running == world.base and world.shop.main() not in (world.base, commit)


def test_a_level_that_was_lowered_on_the_way_asks_again(tmp_path, monkeypatch):
    from kazimiesh.release.repository import GitError, GitRepository

    world = World(tmp_path, level=3)
    world.repair()
    with monkeypatch.context() as patch:
        patch.setattr(GitRepository, "merge", lambda *_: (_ for _ in ()).throw(GitError("push")))
        assert world.release() == [Step.MERGING]
    world.set_app(autonomy=1)
    assert world.release(minutes=5) == [Step.MERGING] and world.view.code == "not_approved"
    world.approve()
    assert world.release(minutes=5)[-1] == Step.HEALTHY


def switch_off(world):
    world.set_app(release=replace(world.settings.apps[0].release, enabled=False))


@pytest.mark.parametrize("died_at", [Step.MERGING, Step.MERGED])
def test_switched_off_nothing_is_deployed_any_more(world, monkeypatch, died_at):
    world.repair()
    world.approve()
    record = SqliteChanges.record_step

    def then_die(self, app_id, commit, step, now):
        record(self, app_id, commit, step, now)
        if step == died_at:
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(SqliteChanges, "record_step", then_die)
        with pytest.raises(Crash):
            world.release()
    switch_off(world)
    monkeypatch.setattr(world.server, "deploy", lambda commit: pytest.fail("deployed"))
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK
    assert world.told()[-1] == ("rolled_back", "switched_off") and world.view.code == "switched_off"
    assert world.server.running == world.base


@pytest.mark.parametrize("before", [True, False])
def test_switched_off_a_deploy_that_may_have_begun_is_taken_back(world, monkeypatch, before):
    world.repair()
    world.approve()
    deploy = world.server.deploy

    def die(commit):
        if not before:
            deploy(commit)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(world.server, "deploy", die)
        with pytest.raises(Crash):
            world.release()
    switch_off(world)
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK and world.server.running == world.base


def test_switched_off_a_commit_that_runs_all_the_same_is_taken_back(world, monkeypatch):
    """Something else put it into production, such as a job that follows main."""
    stuck(world, monkeypatch)
    world.server.deploy(world.view.change.commit)
    switch_off(world)
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK and world.server.running == world.base


def test_switched_off_a_released_change_can_be_taken_back(world):
    world.repair()
    world.approve()
    world.release()
    switch_off(world)
    world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK


@pytest.mark.parametrize("level", [1, 3])
def test_switched_off_worse_numbers_are_still_told(tmp_path, level):
    world = World(tmp_path, level=level)
    world.repair()
    world.approve()
    world.release()
    judged_worse(world)
    switch_off(world)
    assert world.release(days=16)[-1] == Step.HEALTHY  # only proposed, also on level 3
    assert world.told()[-1][0] == "rollback_proposed"
