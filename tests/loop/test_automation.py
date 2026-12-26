"""Small fixes without a question, from the card to the server and back."""

from dataclasses import replace
from datetime import timedelta

import pytest
from automation_helpers import OTHER, SMALL, TOUCHY, World

from kazimiesh.changes.automation import Automation
from kazimiesh.changes.messages import Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.settings import AutomaticSettings
from kazimiesh.core.types import CardKind, NotAllowed, Risk
from kazimiesh.core.version import engine_version
from kazimiesh.nightly import night

GOOD = [Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def worse(world, card_id):
    with transaction(world.conn):
        world.conn.execute("UPDATE cards SET status = 'closed' WHERE id = ?", (card_id,))
        world.conn.execute("INSERT INTO verdicts (card_id, verdict, first_day, last_day, final, decided_at)"
                           " VALUES (?, 'worse', '2026-01-06', '2026-01-20', 1, '2026-01-21T00:00:00Z')", (card_id,))


def test_a_small_fix_goes_all_the_way_alone_and_leaves_its_trace(world):
    card = world.new_card()
    world.release()
    assert world.status(card) == "in_repair" and world.told() == ["card_passed"]
    assert world.repair().reason == "ready"
    world.release(minutes=5)
    assert world.steps(card) == GOOD and world.told() == ["card_passed", "released"]
    assert world.server.running == world.shop.main() != world.base
    of_card, of_change = world.automation.decisions(card.id)
    assert of_card.passed and of_change.passed and of_card.change_id is None and of_change.change_id
    assert of_change.engine_version == engine_version() and len(of_change.rules) > 10 and all(of_change.rules.values())
    # The yes of the rules is never written down as an order of the owner.
    assert world.store.view("demo-shop", world.server.running).answer is None
    world.store.ask_rollback("demo-shop", world.server.running, world.now)
    world.release(minutes=5)
    assert world.server.running == world.base
    assert world.automation.state().on and world.automation.state().good_releases == 0


@pytest.mark.parametrize("values", [
    {"automatic": AutomaticSettings(False, 3)}, {"automatic": AutomaticSettings()}, {"autonomy": 2}, {"autonomy": 1}])
def test_without_the_settings_everything_waits(tmp_path, values):
    world = World(tmp_path, automatic=False)
    world.set_app(**({"automatic": AutomaticSettings(True, 3)} | values))
    card = world.new_card()
    world.release()
    assert world.status(card) == "open" and not world.automation.state().on
    world.yes(card)
    world.repair()
    world.release(minutes=5)
    assert world.steps(card) == [] and world.told() == ["change_ready"]
    assert world.automation.decisions(card.id) == []


def test_level_3_of_an_older_version_automates_nothing(tmp_path):
    world = World(tmp_path, automatic=False)
    card = world.ready()
    for _ in range(3):
        world.release(days=1)
    assert world.steps(card) == [] and world.told() == ["change_ready"]


@pytest.mark.parametrize("level", [1, 3])
def test_a_change_from_before_the_switch_waits(tmp_path, level):
    world = World(tmp_path, automatic=False, level=level)
    card = world.ready()
    world.set_app(automatic=AutomaticSettings(True, 3), autonomy=3)
    for _ in range(2):
        world.release(minutes=1)
    assert world.steps(card) == [] and world.told() == ["change_ready"]


def test_a_change_the_owner_was_told_of_waits_whatever_the_switch_says(world):
    """The release part was not running while the settings were off, so it noted no switch."""
    on = world.settings
    world.set_app(autonomy=1)
    card = world.ready()
    assert world.told() == ["change_ready"]
    world.settings = on
    world.release()
    assert world.steps(card) == [] and world.unmet(card) == {"owner_not_asked_yet"}


@pytest.mark.parametrize("automatic", [True, False])
def test_a_process_that_dies_before_it_asks_makes_it_up(tmp_path, monkeypatch, automatic):
    world = World(tmp_path, automatic=automatic)
    card = world.ready(TOUCHY)

    def die(*_):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(Messages, "write", die)
        with pytest.raises(Crash):
            world.release()
    assert world.told() == [] and world.store.of_card(card.id)[0].code == "not_approved"
    for _ in range(2):
        world.release(minutes=1)
    assert world.told() == ["change_ready"] and world.steps(card) == []


def test_a_change_that_cannot_be_judged_is_not_silent_and_holds_up_no_other(world, monkeypatch):
    broken, other = world.ready(), world.ready(OTHER)
    judge = Automation.judge

    def fail(self, change, *given):
        if change.card_id == broken.id:
            raise RuntimeError
        return judge(self, change, *given)

    monkeypatch.setattr(Automation, "judge", fail)
    world.release()
    assert world.steps(broken) == [] and world.steps(other) == GOOD
    assert world.told() == ["waiting", "released"]


def test_another_fix_after_the_owners_no_waits(world):
    card = world.ready()
    world.store.reject("demo-shop", world.store.of_card(card.id)[0].change.commit, world.now)
    world.store.ask_again(card.id, world.now)
    world.now += timedelta(minutes=1)
    assert world.repair().reason == "ready"
    world.release()
    assert world.steps(card) == [] and world.unmet(card) == {"first_fix_of_the_problem"}


def test_another_fix_after_a_failed_one_waits(world):
    card = world.ready()
    world.server.next_is_sick = True
    world.release()
    for number in "def":
        world.past_release(f"good {number}", number)
    world.automation.switch_on(world.now)
    world.store.ask_again(card.id, world.now)
    world.now += timedelta(minutes=1)
    assert world.repair().reason == "ready"
    world.release(days=1)
    assert world.steps(card) == [] and world.unmet(card) == {"first_fix_of_the_problem"}


def test_a_yes_to_a_card_about_prices_is_no_yes_to_its_change(world):
    card = world.ready(fix="The price is rounded wrongly.")
    world.release()
    assert world.steps(card) == [] and world.unmet(card) == {"plain_text_of_the_card"}


def test_a_workshop_that_died_before_its_note_leaves_the_change_to_the_owner(world):
    card = world.ready()
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL")
    world.release(minutes=11)
    assert world.steps(card) == [] and "workshop_finished" in world.unmet(card) and world.told() == ["change_ready"]


def test_a_card_from_before_the_switch_waits(tmp_path):
    world = World(tmp_path, automatic=False)
    card = world.new_card()
    world.now += timedelta(minutes=1)
    world.set_app(automatic=AutomaticSettings(True, 3))
    world.release()
    assert world.status(card) == "open" and world.automation.decisions(card.id) == []


@pytest.mark.parametrize("values, rule", [
    ({"kind": CardKind.NEEDS_DATA}, "removes_a_known_cause"), ({"risk": Risk.MEDIUM}, "low_risk_of_the_card"),
    ({"what": SMALL | {"place": "shop/cart.py:2"}}, "plain_files_of_the_card")])
def test_a_card_that_breaks_a_rule_waits_for_the_owner(world, values, rule):
    card = world.new_card(**values)
    for _ in range(3):
        world.release(days=1)
    assert world.status(card) == "open" and rule in world.unmet(card)
    assert len(world.automation.decisions(card.id)) == 1 and world.told() == []


@pytest.mark.parametrize("values, rule", [
    ({"kind": CardKind.NEEDS_DATA}, "removes_a_known_cause"), ({"risk": Risk.MEDIUM}, "low_risk_of_the_change"),
    ({"what": TOUCHY}, "plain_text")])
def test_a_change_that_breaks_a_rule_waits_for_the_owner(world, values, rule):
    card = world.ready(**values)
    for _ in range(3):
        world.release(minutes=5)
    assert world.steps(card) == [] and world.told() == ["change_ready"] and rule in world.unmet(card)
    world.store.approve("demo-shop", world.store.of_card(card.id)[0].change.commit, world.now)
    world.release(minutes=5)
    assert world.steps(card) == GOOD and world.told() == ["change_ready"]


def test_too_few_good_releases(tmp_path):
    world = World(tmp_path, good=2)
    card = world.new_card()
    world.release()
    assert world.unmet(card) == {"enough_good_releases"}
    world.past_release("one more", "e")
    world.release(minutes=5)
    assert world.status(card) == "open"  # the owner was asked, so it stays the owner's
    later = world.new_card(OTHER)
    world.release()
    assert world.status(later) == "in_repair"


def test_only_from_nine_to_four_on_the_clock_of_the_application(world):
    world.set_app(release=replace(world.app.release, zone="Europe/Warsaw"))
    card = world.ready()
    for hour, minute in ((15, 0), (7, 59)):  # in UTC, one hour before Warsaw
        world.now = world.now.replace(hour=hour, minute=minute) + timedelta(days=hour == 7)
        world.release()
        assert world.steps(card) == [] and world.store.of_card(card.id)[0].code == "outside_window"
    assert world.told() == [] and world.automation.decisions(card.id) == []
    world.release(minutes=1)
    assert world.steps(card) == GOOD


def test_one_change_a_day(world):
    first, second = world.ready(), None
    world.release()
    assert world.steps(first) == GOOD
    second = world.ready(OTHER)
    world.release(minutes=5)
    assert world.steps(second) == [] and world.store.of_card(second.id)[0].code == "outside_window"
    world.now = world.now.replace(hour=9) + timedelta(days=1)
    world.release()
    assert world.steps(second) == GOOD


def test_one_card_a_day(world):
    first, second = world.new_card(), world.new_card(OTHER)
    world.release()
    world.release(minutes=5)
    assert [world.status(card) for card in (first, second)] == ["in_repair", "open"]
    world.release(days=1)
    assert world.status(second) == "in_repair"


def test_the_first_rollback_of_its_own_switches_it_off_until_the_owner_acts(world):
    card = world.ready()
    world.server.next_is_sick = True
    world.release()
    assert world.steps(card)[-1] == Step.ROLLED_BACK and world.server.running == world.base
    state = world.automation.state()
    assert (state.on, state.off, state.card_id) == (False, "went_wrong", card.id)
    assert world.told() == ["rolled_back", "automation_off"]
    # Neither time nor good releases nor the settings bring it back.
    for number in "def":
        world.past_release(f"good {number}", number)
    world.set_app(automatic=AutomaticSettings(False, 3))
    world.release(days=1)
    world.set_app(automatic=AutomaticSettings(True, 3))
    world.release(days=1)
    waiting = world.new_card(OTHER)
    world.release(minutes=5)
    assert not world.automation.state().on and world.status(waiting) == "open"
    assert world.told() == ["rolled_back", "automation_off"]
    world.now += timedelta(minutes=1)
    world.automation.switch_on(world.now)
    assert world.automation.state().on
    world.release(minutes=1)
    assert world.status(waiting) == "open"  # it was the owner's when it was written


def test_after_the_owner_switches_it_on_good_releases_are_needed_again(world):
    world.past_release("bad", "9", Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.ROLLED_BACK)
    assert world.automation.state().off == "went_wrong"
    world.automation.switch_on(world.now)
    state = world.automation.state()
    assert state.on and (state.good_releases, state.needed) == (0, 3)
    card = world.new_card()
    world.release()
    assert world.unmet(card) == {"enough_good_releases"}


@pytest.mark.parametrize("last", [Step.FAILED, Step.ROLLED_BACK, Step.ROLLING_BACK])
def test_every_bad_end_switches_it_off(world, last):
    world.past_release("bad", "9", Step.MERGING, Step.MERGED, Step.DEPLOYED, last)
    assert world.automation.state().off == "went_wrong"


def test_worse_numbers_switch_it_off_even_when_nothing_could_be_taken_back(world):
    card, _ = world.past_release("numbers", "9")
    worse(world, card)
    assert world.automation.state().off == "went_wrong" and world.automation.state().good_releases == 0


def test_another_application_does_not_count(world):
    world.past_release("bad", "9", Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.FAILED, app_id="my-app")
    assert world.automation.state().on and world.automation.state().good_releases == 3


def test_a_rollback_of_the_owner_only_starts_the_count_again(world):
    _, commit = world.past_release("taken back", "9")
    world.store.ask_rollback("demo-shop", commit, world.now)
    world.store.record_step("demo-shop", commit, Step.ROLLING_BACK, world.now)
    world.store.record_step("demo-shop", commit, Step.ROLLED_BACK, world.now)
    state = world.automation.state()
    assert state.on and state.good_releases == 0


def test_the_owner_switches_it_off_and_the_settings_do_not_switch_it_on(world):
    world.automation.switch_off(world.now)
    for on in (False, True):
        world.set_app(automatic=AutomaticSettings(on, 3))
        world.release()
    assert world.automation.state().off == "owner"
    card = world.new_card()
    world.release()
    assert world.status(card) == "open"
    world.automation.switch_on(world.now)
    assert world.automation.state().on


def test_the_panel_cannot_switch_on_what_the_settings_forbid(tmp_path):
    world = World(tmp_path, automatic=False)
    with pytest.raises(NotAllowed):
        world.automation.switch_on(world.now)


def test_a_paused_application_waits_and_then_goes_on(world):
    ready, card = world.ready(), None
    set_pause(world.conn, "demo-shop", True, "owner", world.now)
    card = world.new_card(OTHER)
    world.release()
    assert world.steps(ready) == [] and world.status(card) == "open"
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    world.release(minutes=5)
    assert world.steps(ready) == GOOD and world.status(card) == "in_repair"


def test_the_owner_who_answered_first_keeps_the_word(world):
    card = world.ready()
    commit = world.store.of_card(card.id)[0].change.commit
    world.store.reject("demo-shop", commit, world.now)
    world.release()
    assert world.steps(card) == [] and world.server.running == world.base


def test_a_rejection_of_the_reviewer_on_the_way_asks_the_owner(world):
    card = world.ready()
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET review_rejections = 1")
    world.release()
    assert world.steps(card) == [] and world.unmet(card) == {"reviewer_never_objected"}


def test_a_repair_that_is_still_being_written_down_is_waited_for(world):
    card = world.ready()
    ended = world.conn.execute("SELECT finished_at FROM repairs").fetchone()[0]
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL")
    world.release()
    assert world.steps(card) == [] and world.automation.decisions(card.id) == []
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = ?", (ended,))
    world.release(minutes=5)
    assert world.steps(card) == GOOD


class Crash(BaseException):
    pass


@pytest.mark.parametrize("died_at", [Step.MERGING, Step.MERGED])
@pytest.mark.parametrize("still_on", [True, False])
def test_a_release_that_was_cut_off_goes_on_only_while_it_may(world, monkeypatch, died_at, still_on):
    card = world.ready()
    record = SqliteChanges.record_step

    def then_die(self, app_id, commit, step, now):
        record(self, app_id, commit, step, now)
        if step == died_at:
            raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(SqliteChanges, "record_step", then_die)
        with pytest.raises(Crash):
            world.release()
    if not still_on:
        world.automation.switch_off(world.now)
    world.release(minutes=5)
    if still_on:
        assert world.steps(card) == GOOD and len(world.automation.decisions(card.id)) == 1
    else:
        assert world.steps(card)[-1] in (Step.MERGING, Step.MERGED) and world.server.running == world.base
        assert "change_ready" in world.told() and world.unmet(card) == {"switched_on"}


def test_taking_back_a_card_that_asked_for_data_clears_its_day(tmp_path):
    world = World(tmp_path, automatic=False, level=1)
    card = world.ready(kind=CardKind.NEEDS_DATA)
    commit = world.store.of_card(card.id)[0].change.commit
    world.store.approve("demo-shop", commit, world.now)
    world.release()
    night(world.settings, world.conn, lambda app: lambda: "", world.now + timedelta(days=1))
    released = world.cards.get(card.id)
    assert (str(released.status), released.release_day) == ("closed", world.now.date())
    world.store.ask_rollback("demo-shop", commit, world.now)
    world.release(days=1)
    after = world.cards.get(card.id)
    assert world.steps(card)[-1] == Step.ROLLED_BACK
    assert (str(after.status), after.release_day) == ("closed", None)
    state, failed = world.conn.execute("SELECT state, failed_fixes FROM problems ORDER BY id DESC").fetchone()
    assert (state, failed) == ("queued", 0)


def test_a_change_that_got_ready_in_a_pause_is_told_when_the_settings_then_ask_for_the_owner(world):
    card = world.ready()
    set_pause(world.conn, "demo-shop", True, "owner", world.now)
    world.release()
    assert "change_ready" not in world.told()
    world.set_app(autonomy=1)
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    world.release(minutes=5)
    world.release(minutes=5)
    assert world.told().count("change_ready") == 1 and world.steps(card) == []


def test_good_releases_from_before_a_verdict_worse_do_not_count(world):
    assert world.automation.state().good_releases == 3
    card = world.conn.execute("SELECT min(card_id) FROM changes").fetchone()[0]
    for number in range(3, 6):
        world.past_release(f"past {number}", f"{number + 1:x}")
    world.now += timedelta(days=1)
    world.conn.execute("INSERT INTO verdicts (card_id, verdict, first_day, last_day, final, decided_at)"
                       " VALUES (?, 'worse', '2026-01-01', '2026-01-14', 1, ?)", (card, utc_text(world.now)))
    assert world.automation.state().good_releases == 0
    world.now += timedelta(hours=1)
    world.past_release("same day", "8")
    assert world.automation.state().good_releases == 0
    world.now += timedelta(days=1)
    world.past_release("after", "9")
    assert world.automation.state().good_releases == 1


def test_an_old_page_does_not_forgive_a_second_failure(world):
    world.past_release("bad", "8", Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.FAILED)
    shown = world.automation.state()
    assert shown.off == "went_wrong"
    world.past_release("worse", "9", Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.FAILED)
    with pytest.raises(NotAllowed):
        world.automation.switch_on(world.now, shown.seen)
    world.automation.switch_on(world.now, world.automation.state().seen)
    assert world.automation.state().on
