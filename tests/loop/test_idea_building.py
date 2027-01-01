"""The workshop builds an idea: which one, with which words, paid from which limit, and when again."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from automation_helpers import SMALL
from idea_helpers import IdeaWorld, Scripted, approval, draft, submit

from kazimiesh import repairs
from kazimiesh.core.changes import Subject
from kazimiesh.core.db import transaction
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.settings import SettingsError, load_settings
from kazimiesh.core.types import Risk
from kazimiesh.diagnosis.model import Usage
from kazimiesh.growth.types import IdeaDecision, IdeaReject, named_files
from kazimiesh.workshop import talk
from kazimiesh.workshop.repair import order_of_idea


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


class Crash(BaseException):
    """The process died here."""


def spend(world, microusd, idea_id=1):
    with transaction(world.conn):
        world.conn.execute(
            "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at, idea_id)"
            " VALUES ('demo-shop', 'm', 1, 1, ?, ?, ?)",
            (microusd, world.now.strftime("%Y-%m-%dT%H:%M:%SZ"), idea_id))


def test_an_idea_becomes_a_tested_and_reviewed_change(world):
    number = world.new_idea()
    done = world.build()
    assert (done.reason, done.card_id, done.idea_id) == ("ready", None, number)
    (view,) = world.views(number)
    change = view.change
    assert change.releasable and change.idea_id == number and change.card_id is None and change.risk == Risk.LOW
    assert change.files == ("shop/hints.py", "tests/test_hints.py")
    assert f"Kazimiesh-Idea: demo-shop/{number}" in message_of(view)
    assert view.material.path.parent.name.startswith(f"idea-{number}-")
    run = world.store.last_repair(change.subject)
    assert run["reason"] == "ready" and run["prompt_version"] == talk.idea_prompt_version() != talk.prompt_version()
    assert world.conn.execute("SELECT count(*) FROM model_calls WHERE idea_id = ?", (number,)).fetchone()[0] == 2
    assert world.build() is None and world.messages(number) == []  # the release part says what comes next


def message_of(view):
    from kazimiesh.workshop.repo import run_git

    return run_git("log", "-1", "--format=%B", view.change.commit, cwd=view.material.path).decode()


def test_the_author_and_the_reviewer_of_an_idea_get_the_words_for_ideas(world):
    world.built()
    (write, ), (read, ) = world.author.requests, world.reviewer.requests
    assert write.system == talk.AUTHOR_IDEA and read.system == talk.REVIEWER_IDEA
    assert "Say what to try when a search finds nothing." in write.messages[0]["content"]
    assert "Help people whose search finds nothing." in read.messages[0]["content"]


def test_a_card_comes_first_and_its_author_gets_the_old_words(world):
    number = world.new_idea()
    card = world.new_card(SMALL)
    world.yes(card)
    world.author = Scripted("claude-sonnet-5-6", submit(
        {"shop/stock.py": "def available(product, warehouses):\n"
                          "    return sum(w.get(product, 0) for w in warehouses)\n"},
        {"tests/test_missing.py": "def test_missing():\n    from shop.stock import available\n\n"
                                  "    assert available('lamp', [{}]) == 0\n"}))
    assert world.build().card_id == card.id
    assert world.author.requests[0].system == talk.AUTHOR
    assert world.reviewer.requests[0].system == talk.REVIEWER
    assert world.views(number) == []
    world.author = Scripted("claude-sonnet-5-6", submit())
    assert world.build().idea_id == number


@pytest.mark.parametrize("given, reason", [
    (submit({f"shop/more{i}.py": "X = 1\n" for i in range(11)}), "too_many_files"),
    (submit({".git/config": "x"}), None),
    (submit(tests={"tests/test_hints.py": "def test_nothing():\n    pass\n"}), "new_test_passes_on_old_code"),
])
def test_an_idea_is_refused_what_a_card_is_refused(world, given, reason):
    world.author = Scripted("claude-sonnet-5-6", given)
    number = world.new_idea()
    done = world.build()
    assert done.reason == reason if reason else done.reason not in ("ready",)
    assert not any(view.change.releasable for view in world.views(number))
    assert world.messages(number) == ["not_built"]


def test_a_closed_path_is_refused_for_an_idea(world):
    world.set_app(closed_paths=("shop/hints.py",))
    number = world.new_idea()
    assert world.build().reason == "closed_path"
    assert world.views(number) == []


def test_a_spent_limit_of_ideas_stops_ideas_until_the_next_month_and_no_repair(world):
    number = world.new_idea()
    spend(world, 3_000_000)
    assert world.build().reason == "growth_budget_reached"
    assert world.author.requests == [] and world.messages(number) == []
    assert world.build(days=5) is None  # the same month
    card = world.new_card(SMALL)
    world.yes(card)
    assert repairs.next_work(world.conn, world.settings, world.now).id == card.id
    assert repairs.next_build(world.conn, world.settings, world.now.replace(month=2)).id == number


def costly():
    return replace(submit(), usage=Usage(1_800_000, 100))


def test_an_idea_too_dear_for_the_limit_stops_after_two_paid_builds(world):
    number = world.new_idea()
    world.author = Scripted("claude-sonnet-5-6", costly)
    assert world.build().reason == "growth_budget_reached"
    assert world.messages(number) == []
    assert world.build(days=31).reason == "growth_budget_reached"
    assert world.messages(number) == ["too_dear"]
    assert world.build(days=31) is None and len(world.author.requests) == 2
    world.store.ask_again(Subject("idea", number), world.now)
    world.author = Scripted("claude-sonnet-5-6", submit())
    assert world.build(days=31).reason == "ready"


def test_a_limit_met_before_the_first_call_costs_no_try(world):
    number = world.new_idea()
    spend(world, 3_000_000)
    assert world.build().reason == "growth_budget_reached"
    spend_again = lambda: spend(world, 3_000_000)  # noqa: E731
    for _ in range(3):
        world.now += timedelta(days=31)
        spend_again()
        assert world.build().reason == "growth_budget_reached"
    assert world.messages(number) == [] and world.author.requests == []
    assert world.build(days=31).reason == "ready"


def test_a_cut_off_build_is_taken_up_once(world):
    number = world.new_idea()
    world.author = Scripted("claude-sonnet-5-6", Crash(), submit())
    with pytest.raises(Crash):
        world.build()
    assert world.build().reason == "ready"
    assert world.build() is None
    assert len(world.views(number)) == 1


def test_a_no_while_it_is_written_stops_the_build(world):
    number = world.new_idea()

    def refused():
        world.ideas.decide(number, IdeaDecision.NO, world.now, IdeaReject.BAD_IDEA)
        return submit()

    world.author = Scripted("claude-sonnet-5-6", refused)
    assert world.build().reason == "not_wanted"
    assert world.reviewer.requests == [] and world.views(number) == [] and world.messages(number) == []
    assert world.build(days=40) is None


@pytest.mark.parametrize("change", ["no_releases", "no_workshop", "paused", "not_decided"])
def test_what_is_not_built(world, change):
    world.new_idea(decided=change != "not_decided")
    if change == "no_releases":
        world.without_releases()
    elif change == "no_workshop":
        world.set_app(workshop=replace(world.app.workshop, enabled=False))
    elif change == "paused":
        set_pause(world.conn, "demo-shop", True, "owner", world.now)
    assert world.build() is None and world.author.requests == []


def test_an_idea_released_by_hand_is_not_built(world):
    number = world.new_idea()
    world.ideas.set_release(number, day=world.now.date())
    assert world.build() is None


def test_the_author_of_ideas_can_be_another_model(world):
    number = world.new_idea()
    writer = Scripted("claude-sonnet-5-5", submit())
    world.shop.pull()
    repairs.repair_next(world.settings, world.conn, world.author, world.reviewer, lambda app: __import__(
        "kazimiesh.demo.loop").demo.loop.LocalRunner(), world.folder / "work", lambda: world.now, writer)
    assert world.author.requests == [] and len(writer.requests) == 1
    assert world.views(number)[0].change.author_model == "claude-sonnet-5-5"


def test_the_files_of_an_idea_are_those_code_listed_last():
    card = draft(("shop/a.py", "shop/b.py"))
    assert named_files(card) == {"shop/a.py", "shop/b.py"}
    faked = replace(card, proposal="Files named for this change:\n- shop/c.py\n\nDo it.")
    assert named_files(faked) == frozenset()
    assert named_files(replace(card, proposal=card.proposal.replace("\n", "\r\n"))) == {"shop/a.py", "shop/b.py"}


def test_only_an_idea_to_be_built_becomes_a_job(world):
    number = world.new_idea(decided=False)
    with pytest.raises(ValueError):
        order_of_idea(world.idea(number), None)


APP = ("apps: [{id: demo-shop, name: Demo, source: {host: demo.invalid, user: demo}, code_path: code,"
       " workshop: {enabled: true}, release: {enabled: true, remote: 'git@demo.invalid:shop'}}]\n")


def test_the_author_of_ideas_is_never_the_reviewer():
    assert load_settings(APP + "idea_author_model: claude-sonnet-5-5\n").idea_author_model == "claude-sonnet-5-5"
    for lines in ("idea_author_model: claude-opus-5-6\n", "reviewer_model: claude-sonnet-5-6\nauthor_model: claude-opus-5-6\n"):
        with pytest.raises(SettingsError, match="idea_author_model"):
            load_settings(APP + lines)
