"""What the reviewer says a change of an idea touches, and what follows from it."""

import json

import pytest
from idea_helpers import IdeaWorld, unmet

from kazimiesh.changes.messages import READY
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.demo.model import use
from kazimiesh.workshop import talk


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


def verdict(**more):
    return use("verdict", {"approve": True, "reason": "It does what the card proposes.", **more})


@pytest.mark.parametrize("given, kept", [
    ({"topics": ["money"]}, ("money",)),
    ({"topics": ["permissions", "sign_in"]}, ("permissions", "sign_in")),
    ({}, ("unclear",)), ({"topics": []}, ("unclear",)), ({"topics": ["weather"]}, ("unclear",)),
    ({"topics": "money"}, ("unclear",)), ({"topics": ["none", "money"]}, ("money",)),
    ({"topics": [{}]}, ("unclear",)),
])
def test_what_the_reviewer_names_asks_the_owner_and_refuses_nothing(world, given, kept):
    world.reviewer.replies = [verdict(**given)]
    number = world.built()
    (view,) = world.views(number)
    assert view.change.topics == kept and view.change.releasable
    world.release()
    assert world.views(number)[0].steps == () and READY in world.messages(number)
    assert "reviewer_saw_no_topic" in unmet(world, number)


def test_a_change_that_touches_nothing_goes_out(world):
    world.reviewer.replies = [verdict(topics=["none"])]
    number = world.built()
    assert world.views(number)[0].change.topics == ()
    world.release()
    assert world.idea_steps(number)[-1] == Step.HEALTHY


def test_the_reviewer_of_ideas_has_a_verdict_of_its_own(world):
    world.reviewer.replies = [verdict(topics=["none"])]
    world.built()
    (tool,) = world.reviewer.requests[0].tools
    assert "topics" in tool["input_schema"]["required"]
    assert set(tool["input_schema"]["properties"]["topics"]["items"]["enum"]) == {
        "money", "sign_in", "permissions", "personal_data", "consent", "legal", "stored_data", "sends_data_out",
        "none"}
    assert "topics" not in json.dumps(talk.VERDICT) and talk.prompt_version() == "c16fda729192"
