"""A change of an idea on its way out: alone when every rule is met, otherwise with the owner's yes."""

from dataclasses import replace
from datetime import time, timedelta

import pytest
from automation_helpers import SMALL
from idea_helpers import IdeaWorld, Scripted, draft, submit

from kazimiesh import repairs
from kazimiesh.changes.idea_rules import IdeaAutomatic
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.db import transaction
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.settings import Settings
from kazimiesh.core.types import NotAllowed, Risk, Verdict
from kazimiesh.growth.types import IdeaDecision, IdeaReject, IdeaStatus, Judged
from kazimiesh.release.gate import ChangedFile, Code
from kazimiesh.release.repository import GitRepository
from kazimiesh.releases import ReleasePart

OUT = [Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY]
FILES = [ChangedFile("shop/hints.py", added=True), ChangedFile("tests/test_hints.py", added=True)]


class Crash(BaseException):
    """The process died here."""


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


def say_no(world, number):
    world.ideas.decide(number, IdeaDecision.NO, world.now, IdeaReject.BAD_IDEA)


def released(world):
    number = world.built()
    world.release()
    assert world.idea_steps(number) == OUT
    return number


def running_files(world):
    from kazimiesh.demo.loop import _git

    return _git(world.shop.shared, "ls-tree", "-r", "--name-only", "main").splitlines()


def test_with_every_rule_met_it_goes_out_and_the_idea_gets_its_day(world):
    assert world.app.autonomy == 3
    number = released(world)
    idea = world.idea(number)
    assert (idea.status, idea.release_day) == (IdeaStatus.BUILDING, world.now.date())
    assert world.server.running == world.shop.main() and "shop/hints.py" in running_files(world)
    assert world.messages(number) == ["released"]
    row = world.conn.execute("SELECT result, card_id, idea_id FROM automatic_decisions WHERE idea_id = ?",
                             (number,)).fetchone()
    assert tuple(row) == ("passed", None, number)
    assert repairs.next_build(world.conn, world.settings, world.now) is None


def test_no_level_of_autonomy_is_needed(world):
    world.set_app(autonomy=1)
    released(world)


def another_change(world, view):
    newer = replace(view.change, commit="e" * 40)
    world.store.save(newer, world.now, view.material)


def unnoted(world, view):
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL")
    world.now += timedelta(minutes=11)


def asked_already(world, view):
    from kazimiesh.changes.messages import Messages

    Messages(world.conn, lambda: world.now).write(f"change {view.id}", view.change.subject, "change_ready")


def moved_on(world, view):
    with transaction(world.conn):
        world.conn.execute("UPDATE ideas SET status = 'talking'")


@pytest.mark.parametrize("rule, how", [
    ("owner_said_yes", {"before": moved_on}),
    ("owner_not_asked_yet", {"before": asked_already}),
    ("newest_change", {"before": another_change}),
    ("workshop_finished", {"before": unnoted}),
    ("tested_and_reviewed", {"change": {"tests_passed": False}}),
    ("risk_not_high", {"change": {"risk": Risk.HIGH}}),
    ("only_files_of_the_card", {"files": [*FILES, ChangedFile("shop/other.py", added=True)]}),
    ("only_files_of_the_card", {"files": FILES[1:]}),
    ("no_migration", {"change": {"has_migration": True}}),
    ("no_guarded_files", {"files": [replace(FILES[0], special=True), FILES[1]]}),
    ("no_touchy_text", {"patch": "+price = 0\n"}),
    ("no_legal_text", {"patch": "+TEXT = 'I give my consent'\n"}),
    ("no_legal_text", {"patch": "+TEXT = 'Regulamin sklepu'\n"}),
])
def test_each_rule_alone_turns_the_release_into_a_question(world, rule, how):
    number = world.built()
    (view,) = world.views(number)
    how.get("before", lambda *_: None)(world, view)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    change = replace(view.change, **how.get("change", {}))
    assert rules.judge(change, how.get("files", FILES), how.get("patch", "+hint\n")) == Code.NOT_APPROVED
    # A touchy or legal word is one that the ideas' own list of words has too.
    assert unmet(world, number) - ({"no_sensitive_words"} if rule.endswith("_text") else set()) == {rule}
    # For good: later it is asked all the same.
    assert rules.judge(view.change, FILES, "+hint\n") == Code.NOT_APPROVED


def unmet(world, number):
    import json

    row = world.conn.execute(
        "SELECT result, rules FROM automatic_decisions WHERE idea_id = ? ORDER BY id", (number,)).fetchone()
    assert row["result"] == "asked"
    return {name for name, met in json.loads(row["rules"]).items() if not met}


def test_the_rules_pass_what_the_tests_above_start_from(world):
    number = world.built()
    (view,) = world.views(number)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    assert rules.judge(view.change, FILES, "+hint\n") is None and rules.still_on()


def test_a_high_risk_of_the_card_asks(world):
    number = world.built(draft(risk=Risk.HIGH))
    world.release()
    assert world.views(number)[0].steps == () and world.messages(number) == ["change_ready"]


def test_the_first_change_of_an_application_asks_and_goes_out_with_a_yes(tmp_path):
    world = IdeaWorld(tmp_path, good=0)
    number = world.built()
    world.release()
    world.release()
    (view,) = world.views(number)
    assert view.steps == () and world.messages(number) == ["change_ready"]
    assert unmet(world, number) == {"not_the_first_here"}
    world.store.approve("demo-shop", view.change.commit, world.now)
    world.release()
    assert world.idea_steps(number) == OUT and world.idea(number).release_day == world.now.date()


@pytest.mark.parametrize("ended", [(Step.ROLLING_BACK, Step.ROLLED_BACK), (Step.ROLLING_BACK, Step.FAILED)])
def test_a_change_that_was_taken_back_does_not_make_the_next_one_the_second(tmp_path, ended):
    world = IdeaWorld(tmp_path, good=0)
    world.past_release("undone", "e", *OUT, *ended)
    number = world.built()
    (view,) = world.views(number)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    assert rules.judge(view.change, FILES, "+hint\n") == Code.NOT_APPROVED
    assert unmet(world, number) == {"not_the_first_here"}


def test_a_small_idea_that_the_rules_started_counts_as_a_yes(world):
    number = world.built(draft(("shop/page.html",)))
    files = [ChangedFile("shop/page.html", added=True), FILES[1]]
    with transaction(world.conn):
        world.conn.execute("DROP TRIGGER idea_decisions_no_delete")
        world.conn.execute("DELETE FROM idea_decisions")
    (view,) = world.views(number)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    patch = ("diff --git a/shop/page.html b/shop/page.html\n--- a/shop/page.html\n+++ b/shop/page.html\n"
             "@@ -0,0 +1 @@\n+hint\n")
    assert rules.judge(view.change, files, patch) == Code.NOT_APPROVED
    with transaction(world.conn):
        world.conn.execute("DROP TRIGGER automatic_decisions_no_delete")
        world.conn.execute("DELETE FROM automatic_decisions")
        world.conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)"
            " VALUES ('demo-shop', ?, 'passed', '{\"small_idea\": true}', 'v', '2026-01-05T12:00:00Z')", (number,))
    assert rules.judge(view.change, files, patch) is None


def test_taking_it_back_clears_the_day_and_nothing_is_built_unasked(world):
    number = released(world)
    (view,) = world.views(number)
    world.store.ask_rollback("demo-shop", view.change.commit, world.now)
    world.release()
    assert world.idea_steps(number)[-1] == Step.ROLLED_BACK
    assert "shop/hints.py" not in running_files(world) and world.server.running != view.change.commit
    assert (world.idea(number).status, world.idea(number).release_day) == (IdeaStatus.BUILDING, None)
    assert world.build(days=2) is None
    world.store.ask_again(view.change.subject, world.now)
    world.author = Scripted("claude-sonnet-5-6", submit())
    assert world.build().idea_id == number


def test_a_measured_idea_that_is_taken_back_is_closed_without_a_verdict(world):
    number = released(world)
    world.ideas.start_measuring(number, world.now.date())
    (view,) = world.views(number)
    world.store.ask_rollback("demo-shop", view.change.commit, world.now)
    world.release()
    idea = world.idea(number)
    assert (idea.status, idea.release_day) == (IdeaStatus.CLOSED, None)
    assert world.ideas.record(number).verdict is None


def test_a_change_that_made_things_worse_is_only_proposed_to_be_taken_back(world):
    number = released(world)
    day = world.now.date()
    world.ideas.start_measuring(number, day)
    world.ideas.close(number, Judged(Verdict.WORSE, 1, 0), day, day, world.now)
    world.release()
    world.release()
    assert world.idea_steps(number) == OUT and world.messages(number) == ["released", "rollback_proposed"]


def test_without_keys_a_built_idea_is_told_to_wait_once(world):
    number = world.built()

    def nothing(*given):
        raise AssertionError("no key, no way to the server or the repository")

    part = ReleasePart(world.settings, world.conn, nothing, nothing, world.shop.folder, lambda: world.now,
                       without_keys={"demo-shop"})
    part.run()
    part.run()
    assert world.messages(number) == ["keys_missing"] and world.idea_steps(number) == []


def merging(monkeypatch, act):
    """Run `act` just after main has moved."""
    merge = GitRepository.merge

    def then(self, base, commit):
        merge(self, base, commit)
        monkeypatch.setattr(GitRepository, "merge", merge)
        act()

    monkeypatch.setattr(GitRepository, "merge", then)


@pytest.mark.parametrize("answer", ["rules", "owner"])
def test_a_no_during_the_merge_stops_it_and_main_goes_back(world, monkeypatch, answer):
    number = world.built()
    before = world.server.running
    if answer == "owner":
        world.store.approve("demo-shop", world.views(number)[0].change.commit, world.now)
    merging(monkeypatch, lambda: say_no(world, number))
    world.release()
    assert world.idea_steps(number) == [Step.MERGING, Step.MERGED, Step.ROLLED_BACK]
    assert world.server.running == before and "shop/hints.py" not in running_files(world)
    assert world.idea(number).status == IdeaStatus.REJECTED and world.views(number)[0].answer == "reject"


def test_a_release_by_hand_during_the_merge_stops_before_the_deploy(world, monkeypatch):
    number = world.built()
    before = world.server.running
    # The panel refuses this now; the release part still looks, for whatever else writes a release.
    def by_hand():
        with transaction(world.conn):
            world.conn.execute("UPDATE ideas SET release_day = ?", (world.now.date().isoformat(),))

    merging(monkeypatch, by_hand)
    world.release()
    assert world.idea_steps(number) == [Step.MERGING, Step.MERGED] and world.server.running == before


def test_a_no_to_a_released_change_is_refused_and_nothing_changes(world):
    number = released(world)
    decisions = world.conn.execute("SELECT count(*) FROM idea_decisions").fetchone()[0]
    with pytest.raises(NotAllowed):
        say_no(world, number)
    assert world.idea(number).status == IdeaStatus.BUILDING
    assert world.conn.execute("SELECT count(*) FROM idea_decisions").fetchone()[0] == decisions


def test_a_no_rejects_the_change_that_waits(world):
    number = world.built()
    say_no(world, number)
    assert world.views(number)[0].answer == "reject"
    world.release()
    assert world.views(number)[0].steps == ()


def test_a_change_saved_after_the_no_does_not_go_out(world):
    number = world.built()
    with transaction(world.conn):
        world.conn.execute("UPDATE ideas SET status = 'rejected'")
    commit = world.views(number)[0].change.commit
    assert world.store.rejected("demo-shop", commit)
    with pytest.raises(NotAllowed):
        world.store.approve("demo-shop", commit, world.now)
    with pytest.raises(NotAllowed):
        world.store.record_step("demo-shop", commit, Step.MERGING, world.now)
    world.release()
    assert world.views(number)[0].steps == ()


def test_an_idea_waits_while_a_card_is_being_released(world):
    number = world.built()
    world.past_release("stuck", "e", Step.MERGING, Step.MERGED, Step.DEPLOYED)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    assert rules.still_on()
    (view,) = world.views(number)
    part = ReleasePart(world.settings, world.conn, world.shop._repository, lambda app: world.server,
                       world.shop.folder / "locks", lambda: world.now)
    part._release_new(world.app, lambda: False)
    assert world.views(number)[0].steps == () and world.server.running != view.change.commit


def test_a_card_and_an_idea_both_go_out_and_neither_counts_as_the_other(world):
    good = world.automation.state().good_releases
    number = released(world)
    assert world.automation.state().good_releases == good
    card = world.new_card(SMALL)
    world.yes(card)
    world.author = Scripted("claude-sonnet-5-6", submit(
        {"shop/stock.py": "def available(product, warehouses):\n"
                          "    return sum(w.get(product, 0) for w in warehouses)\n"},
        {"tests/test_missing.py": "def test_missing():\n    from shop.stock import available\n\n"
                                  "    assert available('lamp', [{}]) == 0\n"}))
    assert world.build().card_id == card.id
    world.release(days=1)
    assert world.steps(card) == OUT and world.idea_steps(number) == OUT
    assert world.cards.get(card.id).release_day == world.now.date()
    assert world.idea(number).release_day == (world.now - timedelta(days=1)).date()
    assert world.automation.state().good_releases == good + 1


@pytest.mark.parametrize("how", ["paused", "window", "off"])
def test_what_holds_a_card_back_holds_an_idea_back(world, how):
    number = world.built()
    if how == "paused":
        set_pause(world.conn, "demo-shop", True, "owner", world.now)
    elif how == "window":
        world.set_app(release=replace(world.app.release, window=(time(1), time(2))))
    else:
        world.without_releases()
    world.release()
    world.release()
    assert world.views(number)[0].steps == ()
    assert world.messages(number) == (["change_ready"] if how == "off" else [])


def test_a_process_that_dies_before_the_idea_is_told_makes_it_up_and_builds_nothing(world, monkeypatch):
    number = world.built()
    tell = ReleasePart._tell_ideas
    monkeypatch.setattr(ReleasePart, "_tell_ideas", lambda *_: None)
    world.release()
    assert world.idea(number).release_day is None and world.idea_steps(number) == OUT
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL")  # nor was the run noted
    assert repairs.next_build(world.conn, world.settings, world.now) is None
    monkeypatch.setattr(ReleasePart, "_tell_ideas", tell)
    world.release()
    assert world.idea(number).release_day == world.now.date() and len(world.views(number)) == 1


def test_a_process_that_dies_during_the_deploy_takes_it_back_and_never_deploys_twice(world, monkeypatch):
    number = world.built()
    deploy = world.server.deploy
    calls = []

    def dies(commit):
        calls.append(commit)
        deploy(commit)
        raise Crash

    monkeypatch.setattr(world.server, "deploy", dies)
    with pytest.raises(Crash):
        world.release()
    assert repairs.next_build(world.conn, world.settings, world.now) is None
    world.release()
    world.release()
    assert len(calls) == 1 and world.idea_steps(number)[-1] == Step.ROLLED_BACK
    assert world.idea(number).release_day is None
    assert repairs.next_build(world.conn, world.settings, world.now + timedelta(days=2)) is None


def test_a_line_in_the_history_records_no_release_of_what_the_service_releases(world):
    number = released(world)
    (view,) = world.views(number)
    world.store.ask_rollback("demo-shop", view.change.commit, world.now)
    world.release()
    assert world.ideas.recognise("demo-shop", {number: world.now}, None, world.now.date()) == []
    assert world.idea(number).release_day is None
