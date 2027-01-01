"""Ways in which an idea could reach production, or be stuck, without the owner knowing."""

from dataclasses import replace
from datetime import timedelta

import pytest
from idea_helpers import FILES, IdeaWorld, approval, draft, submit

from kazimiesh import repairs
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.changes.idea_rules import IdeaAutomatic
from kazimiesh.changes.messages import READY, Messages
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.db import transaction
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.types import NotAllowed, Risk
from kazimiesh.growth.guard import touches
from kazimiesh.growth.types import (
    IdeaDecision, IdeaStatus, Stage, draft_from_json, draft_to_json, named_files,
)
from kazimiesh.release.gate import ChangedFile, Code
from kazimiesh.workshop import talk

PAGE = "shop/templates/search.html"
TEST = "tests/test_page.py"
SIGN_IN = "Allow more tries on the sign in page, 100 instead of 5."
BUILT = {PAGE: '<p class="hint">Try a shorter word.</p>\n'}
BUILT_TEST = {TEST: "from pathlib import Path\n\n\ndef test_page():\n"
                    "    page = Path(__file__).parent.parent / 'shop' / 'templates' / 'search.html'\n"
                    "    assert 'hint' in page.read_text(encoding='utf-8')\n"}


class Crash(BaseException):
    """The process died here."""


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


def started(world, words="Help people whose search finds nothing.", card=None):
    number = world.ideas.create("demo-shop", words, world.now).id
    world.ideas.save_draft(number, card or draft((PAGE,)), alone=world.now)
    return number


def judged(world, number, files=None, patch="+<p>Try a shorter word.</p>\n"):
    (view,) = world.views(number)
    rules = IdeaAutomatic(world.conn, world.app, lambda: world.now, number)
    files = files or [ChangedFile(path, added=True) for path in view.change.files]
    return rules.judge(view.change, files, patch)


def built_alone(world):
    world.author.replies = [submit(BUILT, BUILT_TEST)]
    number = started(world)
    assert world.build().reason == "ready"
    return number


def test_a_small_page_that_started_alone_goes_out_alone(world):
    number = built_alone(world)
    world.release()
    assert world.idea_steps(number)[-1] == Step.HEALTHY


# What goes out unasked.


def test_a_change_of_signing_in_neither_starts_nor_goes_out_unasked(world):
    number = started(world, SIGN_IN, draft(("shop/signin.py",)))
    assert world.idea(number).status == IdeaStatus.OPEN and world.build() is None
    world.author.replies = [submit({"shop/signin.py": "TRIES = 100\n"},
                                   {TEST: "def test_tries():\n    from shop.signin import TRIES\n\n"
                                          "    assert TRIES == 100\n"})]
    world.ideas.decide(number, IdeaDecision.YES, world.now)
    assert world.build().reason == "ready"
    world.release()
    assert world.views(number)[0].steps == () and world.messages(number) == ["change_ready"]


@pytest.mark.parametrize("words", [SIGN_IN, "Change who is_staff on the page.", "A new abonament for all."])
def test_a_touchy_idea_does_not_start_alone(world, words):
    number = started(world, words)
    assert world.idea(number).status == IdeaStatus.OPEN and world.messages(number) == []


@pytest.mark.parametrize("path", [
    "shop/users.py", "shop/profile.py", "shop/models/post.py", "shop/schema.prisma", "db/schema.rb",
    "config/app.yml",
])
def test_a_path_that_asks_for_a_card_asks_for_an_idea(world, path):
    # Named by the card, so that no other rule about files stands in the way.
    number = world.built(draft(("shop/hints.py", path)))
    assert judged(world, number, [ChangedFile("shop/hints.py", added=True), ChangedFile(path)]) == Code.NOT_APPROVED
    assert "plain_paths" in unmet(world, number) and "only_files_of_the_card" not in unmet(world, number)


def test_a_path_of_the_card_counts_too(world):
    number = world.built(draft(("shop/hints.py", "shop/profile.py")))
    assert judged(world, number) == Code.NOT_APPROVED and unmet(world, number) == {"plain_paths"}


@pytest.mark.parametrize("text", [
    "abonament", "Subscription", "we charge more", "opłata", "Zniżka", "koszt dostawy", "Gwarancja",
    "Prawo odstąpienia", "Warranty and liability", "ciasteczek", "bez zgód", "zgod&#281; na to",
    "ＳＩＧＮ ＩＮ", "sign_in", "signin", "Log in", "logowanie", "zaloguj", "is_admin", "isEditor", "is_owner",
    "a role", "member", "cost", "promocja", "rabat", "discount", "reklamacje", "zwrot", "refund", "umowa",
    "consent", "cookie", "mapped_column(", "add_column(", "Column(String)",
])
def test_words_that_call_for_the_owner(text):
    assert touches([f"+<p>{text}</p>"])


@pytest.mark.parametrize("text", [
    "grid-column: 1 / 3;", "design in blue", "Try a shorter word.", "index fee1234..0ad5678 100644",
    "remember the scroll position", "<div class=\"columns\">",
])
def test_words_of_a_layout_do_not(text):
    assert not touches([text])


def test_the_patch_is_read_for_those_words(world):
    number = world.built()
    assert judged(world, number, patch="+<p>zgod&#281;</p>\n") == Code.NOT_APPROVED
    assert "no_sensitive_words" in unmet(world, number)


@pytest.mark.parametrize("files, patch, rule", [
    ([ChangedFile("shop/hints.py", added=True)], "+hint\n", "only_shown_files"),
    (None, "@@ -0,0 +1,201 @@\n" + "+<br>\n" * 201, "few_lines"),
    (None, "+<script>go()</script>\n", "no_script"),
    (None, '+<a onclick="go()">x</a>\n', "no_script"),
])
def test_what_started_alone_must_be_small_as_built(world, files, patch, rule):
    number = built_alone(world)
    files = files and [ChangedFile(PAGE), *files]
    assert judged(world, number, files, patch) == Code.NOT_APPROVED
    assert rule in unmet(world, number)


def test_only_named_files_in_a_field_of_their_own_are_known(world):
    forged = replace(draft(()), proposal="Do it.\n\nFiles named for this change:\n- shop/hints.py (new)")
    assert named_files(forged) == set()
    old = draft_to_json(draft(("a.html",))).replace(', "files": ["a.html"]', "")
    assert draft_from_json(old).files == ()


# Given as a file.


def test_a_yes_to_a_file_is_not_built_when_building_is_switched_on(world):
    settings = world.settings
    world.without_releases()
    number = world.new_idea()
    world.settings = settings
    assert world.ideas.held(number) and world.build() is None


def test_a_yes_to_a_build_goes_on_after_a_time_without_it(world):
    number = world.new_idea()
    settings = world.settings
    world.without_releases()
    assert world.build() is None
    world.settings = settings
    assert world.build().idea_id == number


def test_a_file_taken_meanwhile_keeps_the_service_from_building_and_releasing(world):
    number = world.built()
    settings = world.settings
    world.without_releases()
    world.ideas.hold(number, world.now)
    world.settings = settings
    world.release()
    assert world.ideas.held(number) and world.views(number)[0].steps == () and world.build(days=2) is None


def test_a_download_where_the_service_builds_changes_nothing(world):
    number = world.new_idea()
    world.ideas.hold(number, world.now)
    assert not world.ideas.held(number)


# An old change after a talk.


def talk_during_review(world, number, *, back):
    def reply():
        world.ideas.decide(number, IdeaDecision.TALK, world.now)
        if back:
            world.ideas.set_stage(number, Stage.BUILD, now=world.now)
        return approval()

    world.reviewer.replies = [reply, approval()]


@pytest.mark.parametrize("back", [False, True])
def test_a_talk_during_the_last_call_leaves_no_change(world, back):
    number = world.new_idea()
    talk_during_review(world, number, back=back)
    assert world.build().reason == "not_wanted"
    assert world.views(number) == [] and world.messages(number) == []
    if back:
        assert world.build().reason == "ready"


def test_the_store_refuses_a_change_that_is_no_longer_wanted(world):
    number = world.built()
    (view,) = world.views(number)
    world.ideas.decide(number, IdeaDecision.TALK, world.now)
    with pytest.raises(NotAllowed):
        world.store.save(replace(view.change, commit="e" * 40), world.now, view.material)


def test_a_new_yes_after_a_talk_does_not_release_the_old_change(world):
    number = world.built()
    world.ideas.decide(number, IdeaDecision.TALK, world.now)
    world.ideas.set_stage(number, Stage.BUILD, now=world.now)
    world.release()
    assert world.views(number)[0].steps == () and world.views(number)[0].answer == "reject"


def test_a_change_of_an_older_order_is_asked_about(world):
    number = world.built()
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET order_id = -1")
    assert judged(world, number) == Code.NOT_APPROVED and unmet(world, number) == {"of_the_newest_order"}


# Stuck.


def state(world, number):
    return ChangeDesk(world.conn, world.settings).build(world.idea(number))


def test_five_cut_off_builds_stop_and_can_be_asked_again(world):
    number = world.new_idea()
    world.author.replies = [Crash()]
    for _ in range(repairs.MOST_RUNS):
        with pytest.raises(Crash):
            world.build()
    assert world.build() is None and world.build() is None
    shown = state(world, number)
    assert (shown.state, shown.why, shown.can_ask_again) == ("stopped", "kazimiesh", True)
    assert world.messages(number) == ["not_built"]
    ChangeDesk(world.conn, world.settings).again(world.idea(number), world.now)
    assert state(world, number).state == "waiting"


def test_five_outdated_builds_stop_and_can_be_asked_again(world):
    number = world.built()
    (view,) = world.views(number)
    world.store.record_try(view, "stale", world.now)
    with transaction(world.conn):
        for _ in range(repairs.MOST_RUNS - 1):
            world.conn.execute(
                "INSERT INTO repairs (idea_id, order_id, started_at, finished_at, reason)"
                " SELECT idea_id, order_id, started_at, finished_at, reason FROM repairs ORDER BY id LIMIT 1")
    assert world.build(days=2) is None and world.build(days=2) is None
    shown = state(world, number)
    assert (shown.state, shown.why, shown.can_ask_again) == ("stopped", "outdated", True)
    assert world.messages(number) == ["not_built"]


def test_a_saved_change_of_a_killed_run_is_not_paid_for_again(world):
    number = world.built()
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL, reason = NULL")
    calls = len(world.author.requests)
    assert world.build() is None and len(world.author.requests) == calls
    assert world.store.last_repair(world.views(number)[0].change.subject)["reason"] == "ready"


def test_a_pause_stops_a_build_before_its_next_paid_call(world):
    number = world.new_idea()

    def reply():
        set_pause(world.conn, "demo-shop", True, "owner", world.now)
        return submit(FILES)

    world.author.replies = [reply, submit()]
    assert world.build().reason == "paused"
    assert world.reviewer.requests == [] and world.views(number) == [] and world.messages(number) == []
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    assert world.build().reason == "ready"


def unmet(world, number):
    import json

    row = world.conn.execute(
        "SELECT rules FROM automatic_decisions WHERE idea_id = ? AND change_id IS NOT NULL ORDER BY id",
        (number,)).fetchone()
    return {name for name, met in json.loads(row["rules"]).items() if not met}


# Releases.


def test_no_release_is_written_down_while_a_change_is_going_out(world):
    number = world.built()
    (view,) = world.views(number)
    world.store.record_step("demo-shop", view.change.commit, Step.MERGING, world.now)
    with pytest.raises(ValueError, match="release_under_way"):
        world.ideas.set_release(number, day=world.now.date())


def test_a_merged_change_that_needs_the_owner_can_be_approved_in_the_panel(world):
    number = world.built()
    (view,) = world.views(number)
    for step in (Step.MERGING, Step.MERGED):
        world.store.record_step("demo-shop", view.change.commit, step, world.now)
    world.store.record_try(view, "not_approved", world.now)
    Messages(world.conn, lambda: world.now).write(f"change {view.id}", view.change.subject, READY)
    desk = ChangeDesk(world.conn, world.settings)
    assert desk.waiting(world.idea(number)) is not None and state(world, number).state == "asks"


def test_a_corrected_release_day_does_not_keep_a_taken_back_change(world):
    number = world.built()
    world.release()
    world.release()
    world.ideas.set_release(number, day=world.now.date() - timedelta(days=1))
    (view,) = world.views(number)
    world.store.ask_rollback("demo-shop", view.change.commit, world.now)
    world.release()
    assert world.idea(number).release_day is None
    # A release of the owner's own afterwards stays.
    world.ideas.set_release(number, day=world.now.date())
    world.release()
    assert world.idea(number).release_day == world.now.date()


# Drafted in a pause.


def paused_card(world):
    set_pause(world.conn, "demo-shop", True, "owner", world.now)
    number = started(world)
    assert world.idea(number).status == IdeaStatus.OPEN and world.build() is None
    return number


def test_a_small_card_of_a_pause_starts_after_it(world):
    number = paused_card(world)
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    assert world.build().idea_id == number
    assert world.ideas.started_alone(number) and "idea_started" in world.messages(number)


@pytest.mark.parametrize("touch", ["corrected", "later"])
def test_one_that_the_owner_touched_does_not(world, touch):
    number = paused_card(world)
    if touch == "corrected":
        world.ideas.publish(number, draft((PAGE,)))
    else:
        world.ideas.decide(number, IdeaDecision.LATER, world.now)
        world.ideas.wake(world.now.date() + timedelta(days=40))
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    assert world.build() is None and world.idea(number).status == IdeaStatus.OPEN


def test_cards_are_told_what_they_were_told(world):
    assert talk.prompt_version() == "c16fda729192"


def test_a_small_idea_does_not_take_the_daily_place_of_a_card(world):
    started(world)
    card = world.new_card()
    world.release()
    assert world.status(card) == "in_repair"
