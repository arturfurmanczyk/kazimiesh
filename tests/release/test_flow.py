from dataclasses import replace
from datetime import time

import pytest

from kazimiesh.core.types import Verdict
from kazimiesh.release.flow import app_lock
from kazimiesh.release.gate import ChangedFile, Code
from kazimiesh.release.window import Window


def changes_nothing(world, code, commit="b" * 40):
    before = (world.main, world.running, list(world.recorded))
    result = world.releases().release(commit)
    assert (result.step, result.code) == (None, code)
    assert (world.main, world.running, world.recorded) == before and world.deploys == 0
    return result


def test_a_good_change_is_merged_deployed_and_checked(world, ids):
    result = world.releases().release(ids.COMMIT)
    assert (result.step, result.code) == ("healthy", None)
    assert world.recorded == ["merging", "merged", "deployed", "healthy"]
    assert (world.main, world.running) == (ids.COMMIT, ids.COMMIT)
    assert world.told == []  # the owner decided this one


class Rules:
    """Stands in for `changes.automation`, and does what a test tells it."""

    def __init__(self, world, *answers, on=True):
        self.world, self.answers, self.on, self.begun = world, list(answers), on, 0
        world.automatic = self
        world.approvals.clear()

    def judge(self, change, files, patch):
        assert (change, files, patch) == (self.world.change, self.world.files, "the patch")
        return self.answers.pop(0) if self.answers else None

    def begin(self, change):
        assert self.world.main == change.base_commit or self.world.recorded
        self.begun += 1

    def still_on(self):
        return self.on


def test_the_owner_hears_what_the_rules_released(world, ids):
    rules = Rules(world)
    assert world.releases().release(ids.COMMIT).step == "healthy"
    assert world.told == [("released", None)] and rules.begun == 1


@pytest.mark.parametrize("level", [1, 2, 3])
def test_without_the_rules_nothing_goes_out_unasked(new_world, ids, level):
    world = new_world(autonomy=level)
    world.approvals.clear()
    changes_nothing(world, Code.NOT_APPROVED)


@pytest.mark.parametrize("code", [Code.NOT_APPROVED, Code.OUTSIDE_WINDOW, Code.BUSY])
def test_a_no_of_the_rules_changes_nothing(world, ids, code):
    rules = Rules(world, code)
    changes_nothing(world, code)
    assert rules.begun == 0


def test_rules_that_were_switched_off_after_the_merge_stop_before_the_deploy(world, ids):
    Rules(world, on=False)
    assert world.releases().release(ids.COMMIT).code == Code.NOT_APPROVED
    assert world.recorded == ["merging", "merged"] and world.deploys == 0
    world.approvals.add(ids.COMMIT)
    assert world.releases().release(ids.COMMIT).step == "healthy"


def test_the_rules_are_not_asked_about_what_the_owner_approved(world, ids):
    Rules(world, Code.NOT_APPROVED)
    world.approvals.add(ids.COMMIT)
    assert world.releases().release(ids.COMMIT).step == "healthy" and world.told == []


def test_a_paused_application_gets_no_release(world, ids):
    world.paused = True
    changes_nothing(world, Code.PAUSED)
    world.paused = False
    assert world.releases().release(ids.COMMIT).step == "healthy"
    world.paused = True
    assert world.releases().roll_back(ids.COMMIT).step == "rolled_back"


def test_nothing_is_decided_during_a_pause(world, ids):
    Rules(world, Code.NOT_APPROVED)
    world.paused = True
    changes_nothing(world, Code.PAUSED)
    assert len(world.automatic.answers) == 1


def test_a_pause_during_the_merge_stops_before_the_deploy(world, ids):
    answers = [False, True]
    releases = world.releases()
    releases._paused = lambda: answers.pop(0)
    assert releases.release(ids.COMMIT).code == Code.PAUSED
    assert world.recorded == ["merging", "merged"] and world.deploys == 0
    assert "waiting" in str(world.told) and "paused" in str(world.told)  # main holds it, so never in silence


def test_a_finished_release_is_not_repeated(world, ids):
    world.releases().release(ids.COMMIT)
    world.log.clear()
    assert world.releases().release(ids.COMMIT).step == "healthy"
    assert world.log == []


def test_the_order_of_effects(world, ids):
    world.releases().release(ids.COMMIT)
    assert [p for p in world.log if not p.startswith("after")] == [
        "health", "before record merging", "before merge", "before record merged", "before record deployed", "before deploy", "health",
        "before record healthy"]


@pytest.mark.parametrize("values, code", [
    ({"approvals": set()}, Code.NOT_APPROVED),
    ({"files": [ChangedFile("app/other.py")]}, Code.FILES_DIFFER),
    ({"main": "d" * 40}, Code.STALE),
    ({"on_base": False}, Code.STALE),
    ({"down": True}, Code.PRODUCTION_UNHEALTHY),
    ({"running": "d" * 40}, Code.PRODUCTION_DIFFERS),
    ({"others": ["d" * 40]}, Code.UNFINISHED),
    ({"broken": {"take"}}, Code.REPOSITORY),
    ({"broken": {"read"}}, Code.REPOSITORY),
    ({"broken": {"diff"}}, Code.REPOSITORY),
    ({"window": Window(time(9), time(10), "UTC")}, Code.OUTSIDE_WINDOW),
])
def test_what_may_not_go_out_changes_nothing(world, values, code):
    world.set(**values)
    result = changes_nothing(world, code)
    assert result.back_to_workshop is (code in (Code.STALE, Code.FILES_DIFFER))


def test_an_unknown_commit(world, ids):
    changes_nothing(world, Code.UNKNOWN_CHANGE, ids.OTHER)


def test_main_that_moves_at_the_last_moment(world, ids):
    real = world.merge

    def merge(base, commit):
        world.main = ids.OTHER
        real(base, commit)
    world.merge = merge
    result = world.releases().release(ids.COMMIT)
    assert result.code is Code.STALE and result.back_to_workshop
    assert world.deploys == 0 and world.recorded == ["merging", "failed"] and world.unfinished("demo-shop") == []


def test_a_merge_that_worked_but_was_reported_as_failed(world, ids):
    real = world.merge

    def merge(base, commit):
        real(base, commit)
        world.broken.add("merge")
        real(base, commit)
    world.merge = merge
    assert world.releases().release(ids.COMMIT).step == "healthy"


def test_the_version_before_may_be_another_commit_with_the_same_files(world, ids):
    """After a rollback main holds a revert, and production the commit from before."""
    world.running = "e" * 40
    world.trees["e" * 40] = "old"
    assert world.releases().release(ids.COMMIT).step == "healthy"


def rolled_back(world, ids, result, code):
    assert (result.step, result.code) == ("rolled_back", code)
    assert (world.running, world.main) == (ids.BASE, ids.REVERT)
    assert world.recorded[-1] == "rolled_back" and world.told == [("rolled_back", code)]


def test_a_sick_version_is_rolled_back_at_once(new_world, ids):
    world = new_world(sick=True)
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.HEALTH_FAILED)


def test_a_failed_deploy_is_rolled_back(world, ids):
    world.broken.add("deploy")
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.DEPLOY_FAILED)


# The server puts the deploy off: nothing was changed there.

def test_a_deploy_that_was_put_off_is_tried_again_and_not_taken_back(world, ids):
    world.refusals = 2
    for tries in (1, 2):
        result = world.releases().release(ids.COMMIT)
        assert (result.step, result.code) == (None, Code.TRY_LATER)
        assert world.recorded == ["merging", "merged", *["deployed", "merged"] * tries]
        assert (world.running, world.main, world.rollbacks) == (ids.BASE, ids.COMMIT, 0)
    assert world.told == [("waiting", Code.TRY_LATER)] * 2  # stored once by the messages
    assert world.releases().release(ids.COMMIT).step == "healthy"
    assert (world.running, world.rollbacks) == (ids.COMMIT, 0)


@pytest.mark.parametrize("values", [
    {"down": True}, {"running": "d" * 40}, {"running": "b" * 40, "previous": {"b" * 40: "a" * 40}}])
def test_put_off_is_believed_only_while_the_version_from_before_works(world, ids, values):
    world.refusals = 1
    real = world.point

    def point(name):
        real(name)
        if name == "refused":
            world.set(**values)
    world.point = point
    assert world.releases().release(ids.COMMIT).step in ("rolled_back", "failed")
    assert world.rollbacks == 1


def test_a_process_that_dies_after_the_server_put_it_off(new_world, ids):
    clean = new_world()
    clean.refusals = 1
    clean.releases().release(ids.COMMIT)
    for at in range(clean.log.index("before deploy"), len(clean.log)):
        world = new_world()
        world.set(refusals=1, crash_at={at})
        with pytest.raises(ids.Crash):
            world.releases().release(ids.COMMIT)
        known = world.recorded[-1] == "merged"
        assert world.releases().release(ids.COMMIT).step == ("healthy" if known else "rolled_back")


@pytest.mark.parametrize("stop, code", [
    (lambda w: w.rejections.add("b" * 40), Code.ASKED),
    (lambda w: w.set(app=replace(w.app, release=replace(w.app.release, enabled=False))), Code.SWITCHED_OFF)])
def test_a_release_that_was_put_off_can_be_stopped(world, ids, stop, code):
    world.refusals = 9
    world.releases().release(ids.COMMIT)
    world.told.clear()
    stop(world)
    result = world.releases().release(ids.COMMIT)
    assert (result.step, result.code, world.rollbacks) == ("rolled_back", code, 0)
    assert (world.running, world.main) == (ids.BASE, ids.REVERT)


def test_the_wrong_version_is_not_healthy(world, ids):
    """The deploy said yes, but the old version still answers."""
    real = world.effect

    def effect(name, error, act):
        real(name, error, (lambda: None) if name == "deploy" else act)
    world.effect = effect
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.HEALTH_FAILED)


def failed(world, result, code):
    assert (result.step, result.code) == ("failed", code)
    assert world.recorded[-1] == "failed" and world.told == [("failed", code)]


@pytest.mark.parametrize("values", [{"sick": True}, {"broken": {"deploy"}}])
def test_a_migration_is_never_rolled_back(new_world, ids, values):
    world = new_world(migration=True)
    world.set(**values)
    failed(world, world.releases().release(ids.COMMIT), Code.MIGRATION)
    assert world.rollbacks == 0


def test_a_good_migration_goes_out(new_world, ids):
    assert new_world(migration=True).releases().release(ids.COMMIT).step == "healthy"


def test_a_rollback_that_fails(new_world, ids):
    world = new_world(sick=True)
    world.broken.add("rollback")
    failed(world, world.releases().release(ids.COMMIT), Code.ROLLBACK_FAILED)


def test_a_rollback_after_which_nothing_works(new_world, ids):
    world = new_world(sick=True)
    real = world.effect

    def effect(name, error, act):
        real(name, error, act)
        if name == "rollback":
            world.down = True
    world.effect = effect
    failed(world, world.releases().release(ids.COMMIT), Code.ROLLBACK_FAILED)


def test_a_change_that_stays_on_main_needs_the_owner(new_world, ids):
    world = new_world(sick=True)
    world.broken.add("revert")
    failed(world, world.releases().release(ids.COMMIT), Code.NOT_REVERTED)
    assert world.running == ids.BASE


def test_an_owner_who_cannot_be_told_does_not_stop_the_rollback(new_world, ids, caplog):
    world = new_world(sick=True)
    world.broken.add("tell")
    result = world.releases().release(ids.COMMIT)
    assert result.step == "rolled_back" and result.told is False
    assert "secret" not in caplog.text and "RuntimeError" in caplog.text


def test_a_step_that_cannot_be_recorded_stops_before_the_deploy(world, ids):
    world.broken.add("record deployed")
    with pytest.raises(RuntimeError):
        world.releases().release(ids.COMMIT)
    assert world.deploys == 0


def test_one_release_at_a_time(world, ids):
    with app_lock(world.locks, "demo-shop") as mine, app_lock(world.locks, "other-shop") as other:
        assert mine and other
        changes_nothing(world, Code.BUSY)
        world.recorded.append("healthy")
        assert world.releases().roll_back(ids.COMMIT).code is Code.BUSY
    world.recorded.clear()
    assert world.releases().release(ids.COMMIT).step == "healthy"


# A process that dies.

def test_main_that_moved_after_the_merge(world, ids):
    world.set(main=ids.OTHER, recorded=["merged"])
    failed(world, world.releases().release(ids.COMMIT), Code.MAIN_MOVED)
    assert world.deploys == 0


def test_newer_work_on_a_merge_that_was_never_recorded(world, ids):
    world.main = ids.REVERT  # stands on our commit
    failed(world, world.releases().release(ids.COMMIT), Code.MAIN_MOVED)
    assert world.deploys == 0


def test_another_version_in_production_after_the_merge(world, ids):
    world.set(main=ids.COMMIT, recorded=["merged"], running=ids.OTHER)
    failed(world, world.releases().release(ids.COMMIT), Code.PRODUCTION_DIFFERS)
    assert (world.deploys, world.running) == (0, ids.OTHER)


def test_a_merged_change_waits_for_the_window(world, ids):
    world.set(main=ids.COMMIT, recorded=["merged"], window=Window(time(9), time(10), "UTC"))
    changes_nothing(world, Code.OUTSIDE_WINDOW)
    assert world.told == []


def test_a_merged_change_that_may_not_go_on_is_not_silent(world, ids):
    world.set(main=ids.COMMIT, recorded=["merged"], down=True)
    changes_nothing(world, Code.PRODUCTION_UNHEALTHY)
    assert world.told == [("waiting", Code.PRODUCTION_UNHEALTHY)]


def test_a_failed_merge_is_tried_again(world, ids):
    world.broken.add("merge")
    result = world.releases().release(ids.COMMIT)
    assert (result.step, result.code, world.recorded) == (None, Code.REPOSITORY, ["merging"])
    world.broken.clear()
    assert world.releases().release(ids.COMMIT).step == "healthy"


def test_a_record_that_changed_does_not_stop_the_rollback(world, ids):
    world.set(main=ids.COMMIT, recorded=["merged", "deployed"], running=ids.COMMIT,
              previous={ids.COMMIT: ids.BASE}, change=replace(world.change, review_passed=False))
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.INTERRUPTED)


@pytest.mark.parametrize("migration", [False, True])
def test_git_that_fails_does_not_stop_the_rollback(new_world, ids, migration):
    """The recorded files were compared with the diff before the merge."""
    world = new_world(sick=True, migration=migration)
    world.change = replace(world.change, has_migration=False)
    real = world.effect

    def effect(name, error, act):
        real(name, error, act)
        if name == "deploy":
            world.broken.add("diff")
    world.effect = effect
    assert world.releases().release(ids.COMMIT).step == ("failed" if migration else "rolled_back")
    assert world.rollbacks == (not migration)


def test_a_rollback_is_repeated_once(new_world, ids):
    world = new_world(sick=True)
    real, tries = world.effect, []

    def effect(name, error, act):
        real(name, error, act)
        if name == "rollback":
            tries.append(name)
            if len(tries) == 1:
                raise error  # the answer was lost
    world.effect = effect
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.HEALTH_FAILED)


def test_the_owner_may_try_a_failed_rollback_again(new_world, ids):
    world = new_world(sick=True)
    world.broken.add("rollback")
    failed(world, world.releases().release(ids.COMMIT), Code.ROLLBACK_FAILED)
    world.set(broken=set(), told=[])
    rolled_back(world, ids, world.releases().roll_back(ids.COMMIT), Code.ASKED)


def test_an_interrupted_deploy_is_rolled_back_outside_the_window(world, ids):
    world.set(main=ids.COMMIT, recorded=["merged", "deployed"], running=ids.COMMIT, previous={ids.COMMIT: ids.BASE},
              window=Window(time(9), time(10), "UTC"))
    rolled_back(world, ids, world.releases().release(ids.COMMIT), Code.INTERRUPTED)


def test_a_newer_version_is_left_alone_after_an_interrupted_deploy(world, ids):
    world.set(main=ids.OTHER, recorded=["merged", "deployed"], running=ids.OTHER)
    failed(world, world.releases().release(ids.COMMIT), Code.ROLLBACK_FAILED)
    assert (world.main, world.running) == (ids.OTHER, ids.OTHER)


def run_until_done(world, ids, act, begun):
    """As the service does: the order once, and after a restart what is listed as unfinished."""
    for _ in range(10):
        try:
            if world.unfinished("demo-shop"):
                world.releases().release(ids.COMMIT)
            elif not begun():
                act()
            assert not world.unfinished("demo-shop")
            return
        except ids.Crash:
            pass
    raise AssertionError("never finished")


def test_the_owner_hears_of_a_release_even_if_the_process_dies_after_it(new_world, ids):
    world, crashed = new_world(), new_world()
    Rules(world), Rules(crashed)
    world.releases().release(ids.COMMIT)
    crashed.crash_at = {world.log.index("after record healthy")}
    with pytest.raises(ids.Crash):
        crashed.releases().release(ids.COMMIT)
    assert crashed.told == [("released", None)]


def settled(world, ids):
    """Whatever happened, the end is one of the ends we want, and the owner knows of a bad one."""
    last = world.recorded[-1]
    assert world.deploys <= 1
    assert world.recorded.count("merged") <= 1 and world.recorded.count("deployed") <= 1
    if last == "healthy":
        assert (world.running, world.main) == (ids.COMMIT, ids.COMMIT) and not world.sick
    elif last == "rolled_back":
        assert (world.running, world.main) == (ids.BASE, ids.REVERT)
        assert "rolled_back" in [event for event, _ in world.told]
    else:
        assert last == "failed" and "failed" in [event for event, _ in world.told]


@pytest.mark.parametrize("options, ends", [
    ({}, {"healthy", "rolled_back"}), ({"sick": True}, {"rolled_back"}),
    ({"migration": True}, {"healthy", "failed"}), ({"migration": True, "sick": True}, {"failed"}),
])
def test_a_process_that_dies_anywhere_twice(new_world, ids, options, ends):
    clean = new_world(**options)
    clean.releases().release(ids.COMMIT)
    seen = set()
    for first in range(len(clean.log)):
        for second in range(first, first + 25):
            world = new_world(**options)
            world.crash_at = {first, second}
            run_until_done(world, ids, lambda: world.releases().release(ids.COMMIT), lambda: world.recorded)
            settled(world, ids)
            if options.get("migration"):
                assert world.rollbacks == 0
            seen.add(str(world.recorded[-1]))
    assert seen == ends


# The verdict comes days later.

def released(world, ids):
    world.releases().release(ids.COMMIT)
    world.set(log=[], told=[])
    return world


@pytest.mark.parametrize("level", [1, 2])
def test_worse_is_only_proposed_on_levels_1_and_2(new_world, ids, level):
    world = released(new_world(autonomy=level), ids)
    result = world.releases().judged(ids.COMMIT, Verdict.WORSE)
    assert (result.step, result.code) == (None, Code.ROLLBACK_PROPOSED)
    assert world.running == ids.COMMIT and world.log == []
    rolled_back(world, ids, world.releases().roll_back(ids.COMMIT), Code.ASKED)


def test_worse_is_rolled_back_on_level_3(new_world, ids):
    world = released(new_world(autonomy=3), ids)
    rolled_back(world, ids, world.releases().judged(ids.COMMIT, Verdict.WORSE), Code.WORSE)
    assert world.releases().judged(ids.COMMIT, Verdict.WORSE).step == "rolled_back"
    assert world.rollbacks == 1


@pytest.mark.parametrize("verdict", [v for v in Verdict if v is not Verdict.WORSE])
def test_other_verdicts_do_nothing(new_world, ids, verdict):
    world = released(new_world(autonomy=3), ids)
    result = world.releases().judged(ids.COMMIT, verdict)
    assert (result.step, result.code) == ("healthy", None) and world.log == []


def test_worse_waits_for_the_window(new_world, ids):
    world = released(new_world(autonomy=3), ids)
    world.window = Window(time(9), time(10), "UTC")
    assert world.releases().judged(ids.COMMIT, Verdict.WORSE).code is Code.OUTSIDE_WINDOW
    assert world.running == ids.COMMIT and world.told == []
    assert world.releases().roll_back(ids.COMMIT).step == "rolled_back"  # the owner may at any time


def test_worse_with_a_migration_needs_the_owner(new_world, ids):
    world = released(new_world(autonomy=3, migration=True), ids)
    failed(world, world.releases().judged(ids.COMMIT, Verdict.WORSE), Code.MIGRATION)
    assert world.rollbacks == 0


@pytest.mark.parametrize("newer", [{"main": "d" * 40}, {"running": "d" * 40}, {"others": ["d" * 40]}])
def test_worse_does_not_take_newer_changes_away(new_world, ids, newer):
    world = released(new_world(autonomy=3), ids)
    world.set(**newer)
    result = world.releases().judged(ids.COMMIT, Verdict.WORSE)
    assert result.step is None and world.rollbacks == 0
    assert result.code is (Code.UNFINISHED if "others" in newer else Code.NEWER_CHANGES)
    assert world.told == ([("rollback_blocked", result.code)])


def test_worse_after_a_later_change_was_taken_back(new_world, ids):
    """Main then holds a revert of the later change, with exactly the files of this one."""
    world = released(new_world(autonomy=3), ids)
    world.main = "f" * 40
    world.trees["f" * 40] = "new"
    rolled_back(world, ids, world.releases().judged(ids.COMMIT, Verdict.WORSE), Code.WORSE)


def test_only_a_healthy_release_can_be_rolled_back_later(world, ids):
    assert world.releases().roll_back(ids.COMMIT).code is Code.NOT_RELEASED
    assert world.rollbacks == 0


def test_a_later_rollback_that_dies_anywhere(new_world, ids):
    clean = released(new_world(autonomy=3), ids)
    clean.releases().judged(ids.COMMIT, Verdict.WORSE)
    for first in range(len(clean.log)):
        for second in range(first, first + 20):
            world = released(new_world(autonomy=3), ids)
            world.crash_at = {first, second}
            run_until_done(world, ids, lambda: world.releases().judged(ids.COMMIT, Verdict.WORSE),
                           lambda: world.recorded[-1] != "healthy")
            assert world.recorded[-1] == "rolled_back"
            settled(world, ids)


def test_a_later_rollback_that_was_cut_off_is_listed_as_unfinished(new_world, ids):
    world = released(new_world(), ids)
    world.crash_at = {4}
    with pytest.raises(ids.Crash):
        world.releases().roll_back(ids.COMMIT)
    assert world.log[-1] == "after rollback" and world.unfinished("demo-shop") == [ids.COMMIT]


def test_main_that_moved_before_a_cut_off_merge_ends_the_release(world, ids):
    world.set(main=ids.OTHER, recorded=["merging"])
    result = world.releases().release(ids.COMMIT)
    failed(world, result, Code.STALE)
    assert result.back_to_workshop and world.deploys == 0


def test_the_worse_verdict_waits_for_git_but_the_owner_does_not(new_world, ids):
    world = released(new_world(autonomy=3), ids)
    world.broken.add("read")
    assert world.releases().judged(ids.COMMIT, Verdict.WORSE).code is Code.REPOSITORY and world.rollbacks == 0
    world.broken.add("revert")
    assert world.releases().roll_back(ids.COMMIT).code is Code.NOT_REVERTED and world.running == ids.BASE


def test_without_git_an_order_leaves_a_newer_version_alone(world, ids):
    released(world, ids)
    world.broken.add("read")
    world.running = ids.OTHER
    assert world.releases().roll_back(ids.COMMIT).code is Code.REPOSITORY and world.rollbacks == 0
