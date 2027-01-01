"""The way of an idea on the demo shop: from the owner's words to a verdict, by the engine's own parts."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from kazimiesh import source
from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import ReleaseStep, Subject
from kazimiesh.core.settings import WorkshopSettings
from kazimiesh.core.types import Risk, Verdict
from kazimiesh.demo.loop import _git
from kazimiesh.demo.run import build, go_on_once, rows_of
from kazimiesh.demo.world import export
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import IdeaDecision, IdeaStatus
from kazimiesh.nightly import night
from kazimiesh.signals.queue import SqliteQueue

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
WORDS = "Show three example searches on the empty page."


class Demo:
    def __init__(self, folder, language="en", *, builds=False):
        """`builds`: the service builds ideas itself; otherwise the owner does, with a file and a marked commit."""
        self.conn, settings, self.shop = build(folder, NOW, language)
        # Marks are looked for in the code of a part that has a repository.
        shop, site = settings.apps
        shop = replace(shop, code_remote=str(self.shop.shared))
        if not builds:
            shop = replace(shop, workshop=WorkshopSettings())
        self.settings = replace(settings, apps=(shop, site))
        self.ideas = SqliteIdeas(self.conn, self.settings)
        self.cards = SqliteCards(self.conn, SqliteQueue(self.conn, self.settings), self.settings)
        self.day = NOW
        self.released = None  # the day of the release of the idea of the test

    def write_idea(self, words, app_id="demo-shop"):
        return self.ideas.create(app_id, words, NOW - timedelta(minutes=1)).id

    def run(self):
        go_on_once(self.settings, self.conn, self.shop, lambda: self.day)

    def idea(self, number):
        return self.ideas.get(number)

    def decide(self, number, decision):
        self.ideas.decide(number, decision, self.day)

    def release_with_mark(self, number):
        _git(self.shop.code, "commit", "-q", "--allow-empty", "-m", f"Examples\n\nKazimiesh-Idea: demo-shop/{number}")
        _git(self.shop.code, "push", "-q", str(self.shop.shared), "main")
        self.released = self.day.date()
        self._night()

    def nights(self, count):
        for _ in range(count):
            self.day += timedelta(days=1)
            self._night()

    def _night(self):
        demo = rows_of(NOW.date())

        def rows(day):
            found = demo(day)
            if self.released and day > self.released:  # twice as many buy after the change
                found = [{**row, "count": row["count"] * 2} if row.get("step") == "order" else row for row in found]
            return found

        text = export(self.day.date(), 62, rows, observes=True)
        night(self.settings, self.conn, lambda app: lambda: text, self.day,
              update_code=lambda app, version: self.shop.pull(),
              idea_marks_of=lambda app, version: source.marked_ideas(self.shop.code, app.id, version))

    def repairs(self):
        return [(card.id, card.status, (result := self.cards.record(card.id).result) and result.verdict)
                for card in self.cards.list()]


def test_a_typed_idea_is_released_and_taken_back_without_a_file(tmp_path):
    demo = Demo(tmp_path, builds=True)
    number = demo.write_idea(WORDS)
    demo.run()
    assert demo.idea(number).status == IdeaStatus.BUILDING and demo.ideas.started_alone(number)
    demo.run()
    idea = demo.idea(number)
    assert idea.release_day == demo.day.date()
    (view,) = SqliteChanges(demo.conn).of_subject(Subject("idea", number))
    assert [step for step, _ in view.steps][-1] == ReleaseStep.HEALTHY
    assert demo.shop.server.running == view.change.commit
    SqliteChanges(demo.conn).ask_rollback("demo-shop", view.change.commit, demo.day)
    demo.run()
    idea = demo.idea(number)
    assert idea.release_day is None and demo.shop.server.running != view.change.commit
    demo.conn.close()


@pytest.fixture
def demo(tmp_path):
    found = Demo(tmp_path)
    yield found
    found.conn.close()


def test_an_idea_goes_from_words_to_a_verdict(demo):
    number = demo.write_idea(WORDS)
    demo.run()
    assert demo.idea(number).status == IdeaStatus.OPEN
    assert demo.idea(number).draft.seen.startswith("Measured: ")
    demo.decide(number, IdeaDecision.YES)
    demo.release_with_mark(number)
    assert demo.idea(number).status == IdeaStatus.MEASURING
    demo.nights(29)
    assert demo.ideas.record(number).verdict == Verdict.HELPED


def test_the_repairs_of_the_demo_end_as_before(tmp_path):
    (tmp_path / "with").mkdir()
    (tmp_path / "without").mkdir()
    with_idea, without = Demo(tmp_path / "with"), Demo(tmp_path / "without")
    number = with_idea.write_idea(WORDS)
    with_idea.run()
    with_idea.decide(number, IdeaDecision.YES)
    with_idea.release_with_mark(number)
    without.released = None
    without._night()
    with_idea.nights(29)
    without.nights(29)
    assert with_idea.repairs() == without.repairs()
    with_idea.conn.close()
    without.conn.close()


@pytest.mark.parametrize("language", ["en", "pl"])
def test_the_demo_shows_ideas_in_every_way(tmp_path, language):
    demo = Demo(tmp_path, language)
    found = {(idea.status, demo.ideas.record(idea.id).verdict) for idea in demo.ideas.list()}
    assert found == {
        (IdeaStatus.OPEN, None), (IdeaStatus.BUILDING, None), (IdeaStatus.CLOSED, Verdict.HELPED),
        (IdeaStatus.CLOSED, Verdict.NOT_ENOUGH_DATA),
    }
    assert all(idea.draft.language == language for idea in demo.ideas.list())
    shop, site = demo.settings.apps
    assert (shop.project_id, site.project_id, site.watched, site.has_code) == ("demo", "demo", False, False)
    demo.conn.close()


def test_a_new_idea_about_the_site_is_drafted_without_code(demo):
    number = demo.write_idea("A clearer start page.", app_id="demo-site")
    demo.run()
    card = demo.idea(number).draft
    assert card.expected is None and card.risk != Risk.LOW and "shop/" not in card.proposal
