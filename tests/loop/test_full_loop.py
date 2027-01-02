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
from kazimiesh.release.connector import Health, NotNow
from kazimiesh.releases import ReleasePart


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


@pytest.mark.parametrize("risk", [Risk.LOW, Risk.MEDIUM])
def test_level_3_alone_asks_for_every_change(tmp_path, risk):
    """What may go out unasked stands in test_automation.py."""
    world = World(tmp_path, level=3, risk=risk)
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


def put_off(world, monkeypatch):
    """Give the list of deploys, which the server puts off until the list says "yes"."""
    real, asked, say = world.server.deploy, [], {"yes": False}

    def deploy(commit):
        asked.append(commit)
        if not say["yes"]:
            raise NotNow
        real(commit)
    monkeypatch.setattr(world.server, "deploy", deploy)
    world.repair()
    world.approve()
    return asked, say


def test_a_server_that_is_busy_is_asked_again_every_ten_minutes(world, monkeypatch):
    asked, say = put_off(world, monkeypatch)
    assert world.release() == [Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.MERGED]
    assert world.view.code == "try_later" and world.view.decidable
    world.release(minutes=9)
    assert len(asked) == 1 and world.view.code == "try_later"
    world.release(minutes=1)
    assert len(asked) == 2 and world.told()[1:] == [("waiting", "try_later")]
    assert [step for step, _ in world.view.progress] == [Step.MERGING, Step.MERGED]
    say["yes"] = True
    assert world.release(minutes=10)[-1] == Step.HEALTHY
    assert [step for step, _ in world.view.progress] == [Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY]
    assert world.server.running == world.view.change.commit


def test_a_no_does_not_wait_for_the_ten_minutes(world, monkeypatch):
    put_off(world, monkeypatch)
    world.release()
    world.store.reject("demo-shop", world.view.change.commit, world.now)
    assert world.release(minutes=1)[-1] == Step.ROLLED_BACK
    assert world.server.running == world.base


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


def test_kazimiesh_does_not_release_itself(world, monkeypatch):
    world.repair()
    world.approve()
    world.set_app(own=True)  # no settings file can say this together with a release
    assert world.release() == [] and world.view.code is None
    world.set_app(own=False)
    with monkeypatch.context() as patch:
        patch.setattr("kazimiesh.releases.is_own_code", lambda folder: folder == world.view.material.path)
        assert world.release() == [] and world.view.code == "own_code"
    assert world.server.running == world.shop.main() == world.base


def test_a_path_closed_after_the_merge_takes_the_change_back_from_main(world, monkeypatch):
    """Otherwise it would stay on main and hold up all other releases."""
    put_off(world, monkeypatch)
    world.release()
    world.set_app(closed_paths=world.view.change.files)
    assert world.release(minutes=10)[-1] == Step.ROLLED_BACK and world.view.code == "closed_path"
    assert world.server.running == world.base


def test_its_own_change_that_an_older_version_merged_is_taken_back(world, monkeypatch):
    put_off(world, monkeypatch)
    world.release()
    monkeypatch.setattr("kazimiesh.releases.is_own_code", lambda folder: True)
    assert world.release(minutes=1)[-1] == Step.ROLLED_BACK and world.server.running == world.base


def without_keys(world, **passed):
    """Two passes of a release part that has no keys for the application: neither may reach for them."""
    world.now += timedelta(**passed)

    def nothing(*given):
        raise AssertionError("no key, no way to the server or the repository")

    part = ReleasePart(world.settings, world.conn, nothing, nothing, world.shop.folder, lambda: world.now,
                       without_keys={"demo-shop"})
    part.run()
    part.run()
    return [event for event, _ in world.told()]


def released_and_worse(tmp_path, level):
    world = World(tmp_path, level=level)
    world.repair()
    world.approve()
    world.release()
    judged_worse(world)
    return world, [event for event, _ in world.told()]


def test_without_keys_worse_numbers_are_still_proposed_once(tmp_path, caplog):
    world, before = released_and_worse(tmp_path, 1)
    assert without_keys(world, days=16) == [*before, "rollback_proposed"]
    assert world.release(minutes=5)[-1] == Step.HEALTHY
    assert [event for event, _ in world.told()] == [*before, "rollback_proposed"]
    assert "releases failed" not in caplog.text


def test_without_keys_an_automatic_take_back_is_told_and_waits_for_them(tmp_path, caplog):
    world, before = released_and_worse(tmp_path, 3)
    assert without_keys(world, days=16) == [*before, "keys_missing_worse"]
    assert world.view.steps[-1][0] == Step.HEALTHY and "releases failed" not in caplog.text
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK
    assert [event for event, _ in world.told()] == [*before, "keys_missing_worse", "rolled_back"]


def test_without_keys_an_ordered_take_back_is_told_once(world, caplog):
    world.repair()
    world.approve()
    world.release()
    world.store.ask_rollback("demo-shop", world.view.change.commit, world.now)
    before = [event for event, _ in world.told()]
    assert without_keys(world, minutes=1) == [*before, "keys_missing_rollback"]
    assert "releases failed" not in caplog.text
    assert world.release(minutes=5)[-1] == Step.ROLLED_BACK
    assert [event for event, _ in world.told()].count("keys_missing_rollback") == 1


def test_without_keys_an_approved_change_is_told_to_wait(world, caplog):
    world.repair()
    assert without_keys(world) == ["change_ready"]  # the owner is asked first, as always
    world.approve()
    assert without_keys(world, minutes=1) == ["change_ready", "keys_missing"]
    assert world.view.steps == () and "releases failed" not in caplog.text
    assert world.release(minutes=5)[-1] == Step.HEALTHY
    assert [event for event, _ in world.told()].count("keys_missing") == 1


def test_without_keys_a_change_that_the_rules_would_release_is_told_to_wait(tmp_path):
    world = World(tmp_path, level=3)
    world.repair()
    assert without_keys(world) == ["keys_missing"]


def test_without_keys_nothing_waits_for_them_where_releases_are_off(world):
    world.repair()
    world.approve()
    world.set_app(release=replace(world.settings.apps[0].release, enabled=False))
    assert "keys_missing" not in without_keys(world)
