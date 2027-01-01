"""Fewer clicks: which ideas start without a yes, and what never starts on its own."""

from dataclasses import replace

import pytest
from idea_helpers import IdeaWorld, draft

from kazimiesh.changes.messages import Messages
from kazimiesh.core.db import transaction
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.types import NotAllowed, Risk
from kazimiesh.demo.model import ScriptedWriter
from kazimiesh.growth.jobs import draft_next
from kazimiesh.growth.types import ChangeKind, IdeaDecision, IdeaStatus, Size, Stage

PAGE = ("shop/templates/search.html",)
SAID = {name: "Text." for name in ("seen", "proposal", "serves", "alternative", "why_unsure")} | {"measure": "none"}


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


def drafted(world):
    number = world.ideas.create("demo-shop", "Say it.", world.now).id
    world.ideas.save_draft(number, draft(PAGE), alone=world.now)
    return number


def rows(world, table, number):
    return world.conn.execute(f"SELECT count(*) FROM {table} WHERE idea_id = ?", (number,)).fetchone()[0]


def test_a_small_idea_starts_without_a_yes_and_says_so(world):
    number = drafted(world)
    idea = world.idea(number)
    assert (idea.status, idea.stage) == (IdeaStatus.BUILDING, Stage.BUILD)
    assert world.ideas.started_alone(number) and world.ideas.record(number).decision is None
    assert world.messages(number) == ["idea_started"]
    assert world.build().idea_id == number


def test_the_service_starts_what_it_has_just_drafted(world, tmp_path):
    (world.shop.code / "shop" / "search.html").write_text("<p>Nothing found.</p>\n", encoding="utf-8")
    number = world.ideas.create("demo-shop", "Say it.", world.now).id
    draft_next(world.settings, world.conn, ScriptedWriter({"": SAID}), lambda: world.now)
    assert world.idea(number).draft.files == ("shop/search.html",)
    assert world.idea(number).status == IdeaStatus.BUILDING and world.messages(number) == ["idea_started"]


@pytest.mark.parametrize("card", [
    draft(PAGE, change=ChangeKind.FUNCTION), draft(PAGE, change=ChangeKind.CONTENT), draft(PAGE, size=Size.LARGE),
    draft(PAGE, risk=Risk.MEDIUM), draft(()), draft(("shop/hints.py",)), draft((*PAGE, "shop/hints.py")),
])
def test_anything_more_than_small_waits_for_the_owner(world, card):
    number = world.ideas.create("demo-shop", "Say it.", world.now).id
    world.ideas.save_draft(number, card, alone=world.now)
    assert world.idea(number).status == IdeaStatus.OPEN
    assert rows(world, "automatic_decisions", number) == 0 and world.messages(number) == []


@pytest.mark.parametrize("why", ["no_releases", "no_workshop"])
def test_where_nothing_would_be_built_nothing_starts(world, why):
    if why == "no_releases":
        world.without_releases()
    else:
        world.set_app(workshop=replace(world.app.workshop, enabled=False))
    number = drafted(world)
    assert world.idea(number).status == IdeaStatus.OPEN and world.messages(number) == []


def test_a_start_cut_off_before_its_message_leaves_nothing_half_done(world, monkeypatch):
    number = world.ideas.create("demo-shop", "Say it.", world.now).id

    def dies(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(Messages, "add", dies)
    with pytest.raises(KeyboardInterrupt):
        world.ideas.save_draft(number, draft(PAGE), alone=world.now)
    monkeypatch.undo()
    assert world.idea(number).status == IdeaStatus.WAITING and rows(world, "automatic_decisions", number) == 0
    world.ideas.save_draft(number, draft(PAGE), alone=world.now)
    with pytest.raises(NotAllowed):
        world.ideas.save_draft(number, draft(PAGE), alone=world.now)
    assert rows(world, "automatic_decisions", number) == 1 and world.messages(number) == ["idea_started"]


def test_an_idea_given_as_a_file_is_built_only_when_asked(world):
    number = world.new_idea()
    with transaction(world.conn):
        world.conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)"
            " VALUES ('demo-shop', ?, 'asked', '{}', 'v', '2026-01-05T12:00:00Z')", (number,))
    assert world.ideas.held(number) and world.build() is None
    with transaction(world.conn):
        world.ideas.unhold(number, world.now)
    assert not world.ideas.held(number) and world.build().idea_id == number


def test_talking_over_a_build_stops_its_change_and_a_new_yes_starts_afresh(world):
    number = world.built()
    world.ideas.decide(number, IdeaDecision.TALK, world.now)
    assert world.views(number)[0].answer == "reject"
    assert world.build(days=2) is None
    world.ideas.set_stage(number, Stage.BUILD, now=world.now)
    done = world.build()
    assert done is not None and done.idea_id == number


def test_a_small_idea_drafted_while_paused_starts_when_the_pause_ends(world):
    (world.shop.code / "shop" / "search.html").write_text("<p>Nothing found.</p>\n", encoding="utf-8")
    number = world.ideas.create("demo-shop", "Say it.", world.now).id
    writer = ScriptedWriter({"": SAID})

    class Pausing:
        name = writer.name

        def turn(self, request):
            set_pause(world.conn, "demo-shop", True, "owner", world.now)
            return writer.turn(request)

    draft_next(world.settings, world.conn, Pausing(), lambda: world.now)
    assert world.idea(number).status == IdeaStatus.OPEN
    set_pause(world.conn, "demo-shop", False, "owner", world.now)
    world.build()
    assert world.idea(number).status == IdeaStatus.BUILDING
