"""The panel while the service builds an idea: where it is, and what the owner can press."""

import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from change_helpers import change
from ideas_helpers import SHARE, Ideas, configured, draft
from projects_helpers import Screen

from kazimiesh.changes.messages import READY, Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import Material, ReleaseStep, Subject
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.core.settings import ReleaseSettings, WorkshopSettings
from kazimiesh.core.types import Risk
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import IdeaDecision, IdeaStatus

OUT = (ReleaseStep.MERGING, ReleaseStep.MERGED, ReleaseStep.DEPLOYED, ReleaseStep.HEALTHY)


class Building(Screen):
    """The shop with a workshop and releases."""

    def __init__(self, tmp_path):
        base = configured()
        shop = replace(base.apps[0], workshop=WorkshopSettings(enabled=True, command=("t",)),
                       release=ReleaseSettings(enabled=True, remote="git@demo.invalid:shop"))
        super().__init__(tmp_path, replace(base, apps=(shop, *base.apps[1:])), ideas=True)
        self.sign_in()
        self.store = SqliteChanges(self.conn)

    csrf = Ideas.csrf
    post = Ideas.post
    text = Ideas.text
    status = Ideas.status

    def building(self, **more):
        idea_id = self.ideas.create("demo-shop", "Show example searches.", self.clock()).id
        self.ideas.publish(idea_id, draft(**more))
        self.ideas.decide(idea_id, IdeaDecision.YES, self.clock())
        return idea_id

    def run(self, idea_id, reason):
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO repairs (idea_id, order_id, started_at, finished_at, reason) VALUES (?, ?, ?, ?, ?)",
                (idea_id, self.store.last_again(Subject("idea", idea_id)), utc_text(self.clock()),
                 utc_text(self.clock()), reason))

    def changed(self, idea_id, *steps, asks=False, letter="b", **more):
        ready = change(letter, card_id=None, idea_id=idea_id, **more)
        self.store.save(ready, self.clock(), Material(Path("clone") / letter, "+++ b/shop/hints.py\n+hint\n", "Fine."))
        self.run(idea_id, "ready")
        for step in steps:
            self.store.record_step("demo-shop", ready.commit, step, self.clock())
        view = self.store.view("demo-shop", ready.commit)
        if asks:
            Messages(self.conn, self.clock).write(f"change {view.id}", Subject("idea", idea_id), READY)
        return ready.commit


@pytest.fixture
def panel(tmp_path):
    return Building(tmp_path)


def test_a_yes_needs_no_file(panel):
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    panel.ideas.publish(idea_id, draft())
    assert "Kazimiesh builds it itself" in panel.text(f"/ideas/{idea_id}")
    panel.post(f"/ideas/{idea_id}/decide", decision="yes", shown="open")
    page = panel.text(f"/ideas/{idea_id}")
    assert "Waiting its turn" in page and "I will build it myself" in page
    assert "brief.md" not in page and "The file for Claude Code" not in page
    assert "Record the release" in page and "Stop and drop the idea" in page


def test_without_a_workshop_the_file_is_the_way_and_the_page_says_so(tmp_path):
    panel = Ideas(tmp_path)
    idea_id = panel.building()
    page = panel.text(f"/ideas/{idea_id}")
    assert "no workshop yet" in page and "The file for Claude Code" in page


def test_a_change_that_asks_is_on_today_and_can_be_approved(panel):
    idea_id = panel.building()
    commit = panel.changed(idea_id, asks=True)
    address = f"/ideas/{idea_id}/changes/{commit}"
    assert "Change waits for you" in panel.text("/") and f'href="/ideas/{idea_id}"' in panel.page("/")
    page = panel.text(f"/ideas/{idea_id}")
    assert "waits for your yes" in page and f'action="{address}/decision"' in page
    shown = panel.text(address)
    assert "Show three example searches." in shown and "Release this change?" in shown
    assert "+hint" in panel.client.get(f"{address}/patch").text
    assert panel.post(f"{address}/decision", decision="approve").status_code == 303
    assert panel.store.view("demo-shop", commit).answer == "approve"
    assert "Change waits for you" not in panel.text("/")


def test_a_change_that_goes_out_by_itself_can_only_be_stopped(panel):
    idea_id = panel.building()
    commit = panel.changed(idea_id)
    shown = panel.text(f"/ideas/{idea_id}/changes/{commit}")
    assert "goes out by itself" in shown and 'value="approve"' not in shown and 'value="reject"' in shown
    assert "Change waits for you" not in panel.text("/")


def test_a_change_is_shown_only_under_its_own_idea(panel):
    first, second = panel.building(), panel.building()
    commit = panel.changed(first)
    assert panel.client.get(f"/ideas/{second}/changes/{commit}").status_code == 404
    assert panel.client.get(f"/cards/{first}/changes/{commit}").status_code == 404


def test_a_released_change_is_taken_back_before_the_idea_is_dropped(panel):
    idea_id = panel.building()
    commit = panel.changed(idea_id, *OUT)
    page = panel.text(f"/ideas/{idea_id}")
    assert "released and works" in page and 'value="roll_back"' in page and "take the change back first" in page
    assert "Stop and drop" not in page and "Drop the idea" not in page
    answer = panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="bad_idea", shown="building")
    assert answer.status_code == 409 and "take the change back first" in answer.text
    assert panel.status(idea_id) == IdeaStatus.BUILDING
    assert panel.post(f"/ideas/{idea_id}/changes/{commit}/decision", decision="roll_back").status_code == 303
    assert panel.store.view("demo-shop", commit).rollback_asked


@pytest.mark.parametrize("reason, said", [
    ("tests_fail", "did not pass the tests"), ("review_rejected", "did not accept"), ("no_submission", "the model"),
    ("closed_path", "may not be changed"), ("base_tests_fail", "even without the change"),
])
def test_a_stopped_build_says_why_in_plain_words(panel, reason, said):
    idea_id = panel.building()
    panel.run(idea_id, reason)
    page = panel.text(f"/ideas/{idea_id}")
    assert "Building has stopped" in page and said.lower() in page.lower() and reason not in page
    assert "Building stopped" in panel.text("/")
    assert 'value="again"' in page and 'value="talk"' in page
    assert panel.post(f"/ideas/{idea_id}/build", action="again").status_code == 303
    assert "Waiting its turn" in panel.text(f"/ideas/{idea_id}")
    assert panel.post(f"/ideas/{idea_id}/build", action="again").status_code == 409


def test_a_build_that_costs_too_much_says_so(panel):
    idea_id = panel.building()
    for _ in range(2):
        panel.run(idea_id, "growth_budget_reached")
        with transaction(panel.conn):
            panel.conn.execute(
                "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at,"
                " idea_id, repair_id) VALUES ('demo-shop', 'm', 1, 1, 1, ?, ?, (SELECT max(id) FROM repairs))",
                (utc_text(panel.clock()), idea_id))
    assert "more than the limit allows" in panel.text(f"/ideas/{idea_id}")


def test_talking_over_a_stopped_build(panel):
    idea_id = panel.building()
    panel.run(idea_id, "tests_fail")
    assert panel.post(f"/ideas/{idea_id}/decide", decision="talk", shown="building").status_code == 303
    assert panel.status(idea_id) == IdeaStatus.TALKING


def test_an_idea_given_as_a_file_is_started_by_a_button(panel):
    idea_id = panel.building()
    with transaction(panel.conn):
        panel.conn.execute(
            "INSERT INTO automatic_decisions (app_id, idea_id, result, rules, engine_version, decided_at)"
            " VALUES ('demo-shop', ?, 'asked', '{}', 'v', ?)", (idea_id, utc_text(panel.clock())))
    page = panel.text(f"/ideas/{idea_id}")
    assert "Build it automatically" in page and "The file for Claude Code" in page
    assert "Zbuduj automatycznie" in panel.text(f"/ideas/{idea_id}", "pl")
    assert panel.client.post(f"/ideas/{idea_id}/build", data={"csrf": "x", "action": "start"}).status_code == 403
    assert panel.post(f"/ideas/{idea_id}/build", action="start").status_code == 303
    assert "Waiting its turn" in panel.text(f"/ideas/{idea_id}")
    assert panel.post(f"/ideas/{idea_id}/build", action="start").status_code == 409


def test_a_small_idea_that_started_alone_can_be_stopped(panel):
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    card = draft(files=("shop/page.html",))
    panel.ideas.save_draft(idea_id, card, alone=panel.clock())
    page = panel.text(f"/ideas/{idea_id}")
    assert "without asking you" in page and "Stop and drop the idea" in page
    panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="bad_idea", shown="building")
    assert panel.status(idea_id) == IdeaStatus.REJECTED


@pytest.mark.parametrize("entries, warned", [(7, True), (99, True), (100, False)])
def test_the_card_warns_when_too_few_came_to_measure(panel, entries, warned):
    day = (panel.clock() - timedelta(days=1)).date()
    counted = [Observation(ObservationKind.STEP_COUNT, day, "buy", step=step, device="phone", count=count)
               for step, count in (("product", entries), ("order", 1))]
    SqliteObservations(panel.conn).save("demo-shop", "app", day, day, counted)
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    panel.ideas.publish(idea_id, draft(expected=SHARE))
    page = panel.text(f"/ideas/{idea_id}")
    assert (f"only {entries} entries" in page) == warned


def test_taking_the_file_where_nothing_is_built_is_remembered(tmp_path):
    panel = Ideas(tmp_path)
    idea_id = panel.building()
    panel.client.get(f"/ideas/{idea_id}/brief.md")
    assert panel.ideas.held(idea_id)  # by the yes, not by the download


def test_a_download_where_the_service_builds_asks_first(panel):
    idea_id = panel.building()
    page = panel.page(f"/ideas/{idea_id}")
    assert "brief.md" not in page and f'action="/ideas/{idea_id}/by-hand"' in page
    answer = panel.client.get(f"/ideas/{idea_id}/brief.md")
    assert answer.status_code == 303 and answer.headers["location"] == f"/ideas/{idea_id}"
    assert not panel.ideas.held(idea_id)
    assert panel.post(f"/ideas/{idea_id}/by-hand").status_code == 303
    assert panel.ideas.held(idea_id)
    assert "brief.md" in panel.page(f"/ideas/{idea_id}")
    assert panel.client.get(f"/ideas/{idea_id}/brief.md").status_code == 200


def test_taking_over_stops_a_change_on_its_way_and_not_a_released_one(panel):
    stopped, out = panel.building(), panel.building()
    commit = panel.changed(stopped, ReleaseStep.MERGING)
    panel.post(f"/ideas/{stopped}/by-hand")
    assert panel.store.view("demo-shop", commit).answer == "reject"
    panel.changed(out, *OUT, letter="c")
    assert panel.post(f"/ideas/{out}/by-hand").status_code == 409
    assert not panel.ideas.held(out)


def test_the_download_asks_where_building_was_switched_off_later(tmp_path):
    panel = Ideas(tmp_path)
    shop = panel.settings.apps[0]
    built = replace(shop, workshop=WorkshopSettings(enabled=True, command=("t",)),
                    release=ReleaseSettings(enabled=True, remote="git@demo.invalid:shop"))
    then = SqliteIdeas(panel.conn, replace(panel.settings, apps=(built, *panel.settings.apps[1:])))
    idea_id = then.create("demo-shop", "Show example searches.", panel.clock()).id
    then.publish(idea_id, draft())
    then.decide(idea_id, IdeaDecision.YES, panel.clock())
    assert panel.client.get(f"/ideas/{idea_id}/brief.md").status_code == 303
    assert panel.post(f"/ideas/{idea_id}/by-hand").status_code == 303
    assert panel.client.get(f"/ideas/{idea_id}/brief.md").status_code == 200


def test_a_file_taken_off_the_card_is_no_longer_of_the_card(panel):
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    names = ("shop/a.html", "shop/b.html")
    card = draft(files=names, proposal="Do it.\n\nFiles named for this change:\n- shop/a.html\n- shop/b.html (new)")
    panel.ideas.publish(idea_id, card)
    panel.post(f"/ideas/{idea_id}/publish", shown="open", change="layout", confidence="low", measure="none",
               proposal="Do it.\n\nFiles named for this change:\n- shop/a.html\n- shop/c.html")
    assert panel.ideas.get(idea_id).draft.files == ("shop/a.html",)


@pytest.mark.parametrize("language, why, topic", [
    ("en", "Why you are asked", "prices, costs or payments"),
    ("pl", "Dlaczego pytam", "ceny, koszty lub płatności"),
])
def test_the_page_says_what_the_reviewer_saw(panel, language, why, topic):
    idea_id = panel.building()
    commit = panel.changed(idea_id, asks=True, topics=("money",))
    for address in (f"/ideas/{idea_id}", f"/ideas/{idea_id}/changes/{commit}"):
        page = panel.text(address, language)
        assert why in page and topic in page


def test_text_typed_while_the_idea_started_comes_back(panel):
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    card = draft(files=("shop/page.html",))
    panel.ideas.save_draft(idea_id, card, alone=panel.clock())
    answer = panel.post(f"/ideas/{idea_id}/publish", shown="waiting", proposal="My own long text.",
                        change="layout", confidence="low", measure="none")
    assert answer.status_code == 409 and "My own long text." in answer.text


def test_a_release_cannot_be_written_down_while_one_is_under_way(panel):
    idea_id = panel.building()
    panel.changed(idea_id, ReleaseStep.MERGING)
    answer = panel.post(f"/ideas/{idea_id}/release", shown="|", by="version", version="1.5")
    assert answer.status_code == 400 and "not finished yet" in answer.text
