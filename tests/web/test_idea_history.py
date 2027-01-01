"""Ideas in the histories and among what is under way on Today."""

import pytest
from ideas_helpers import draft
from test_idea_build import OUT, Building

from kazimiesh.changes.messages import READY
from kazimiesh.core.changes import ReleaseStep, Subject
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.growth.types import IdeaDecision, IdeaReject, IdeaStatus
from kazimiesh.web import timeline

PAGES = ("/", "/history", "/projects/demo-shop/history")


@pytest.fixture
def panel(tmp_path):
    return Building(tmp_path)


def sql(panel, statement, *values):
    with transaction(panel.conn):
        panel.conn.execute(statement, values)


def test_what_happened_to_an_idea_is_in_every_history(panel):
    idea_id = panel.building()
    commit = panel.changed(idea_id, *OUT)
    panel.clock.pass_time(minutes=1)
    panel.post(f"/ideas/{idea_id}/changes/{commit}/decision", decision="roll_back")
    sql(panel, "INSERT INTO idea_verdicts (idea_id, verdict, given_by, decided_at) VALUES (?, 'helped', 'owner', ?)",
        idea_id, utc_text(panel.clock()))
    for address in PAGES:
        page = panel.text(address)
        for line in (f"New idea {idea_id}", f"You approved idea {idea_id}", f"The change for idea {idea_id} is ready",
                     f"Release of idea {idea_id}.", f"You asked to take back the change for idea {idea_id}",
                     f"Result of idea {idea_id}: Helped", "Show example searches."):
            assert line in page, (address, line)
        assert f'href="/ideas/{idea_id}"' in page
    assert f"Twoja zgoda na pomysł {idea_id}" in panel.text("/history", "pl")


def test_a_change_that_went_out_without_a_question_is_told(panel):
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    panel.ideas.save_draft(idea_id, draft(files=("shop/page.html",)), alone=panel.clock())
    panel.clock.pass_time(minutes=1)
    panel.changed(idea_id, *OUT)
    page = panel.text("/history")
    assert f"Idea {idea_id} started on its own" in page and f"Release of idea {idea_id}." in page
    assert "by you" not in page and "You approved" not in page


def test_what_the_service_ordered_itself_is_not_told_as_the_owners(panel):
    idea_id = panel.building()
    panel.changed(idea_id)
    panel.clock.pass_time(minutes=1)
    panel.post(f"/ideas/{idea_id}/decide", decision="talk", shown="building")
    page = panel.text("/history")
    assert f"You want to talk over idea {idea_id}" in page
    assert f"The change for idea {idea_id} was rejected" not in page


def test_a_rejected_idea_and_a_release_by_hand_are_told(panel):
    dropped, by_hand = panel.building(), panel.building()
    panel.ideas.decide(dropped, IdeaDecision.NO, panel.clock(), IdeaReject.BAD_IDEA)
    panel.ideas.set_release(by_hand, version="1.5")
    sql(panel, "INSERT INTO fetches (app_id, fetched_at, row_count, rejected, service_version)"
               " VALUES ('demo-shop', ?, 1, '[]', '1.5')", utc_text(panel.clock()))
    page = panel.text("/history")
    assert f"Idea {dropped} rejected by you" in page and f"Idea {by_hand} was released in version 1.5" in page


def test_the_history_of_a_card_tells_nothing_of_ideas(panel):
    card = panel.card()
    idea_id = panel.building()
    panel.changed(idea_id, *OUT)
    found = timeline.read(panel.conn, card_id=card.id).events
    assert found and all(event.idea_id is None for event in found)


def test_pages_of_a_history_lose_no_event_of_a_card_or_an_idea(panel):
    card = panel.card()
    sql(panel, "UPDATE cards SET created_at = ?", utc_text(panel.clock()))
    idea_id = panel.building()
    assert card.id == idea_id  # the same number in the same second
    seen, before = [], None
    while True:
        page = timeline.read(panel.conn, before=before, limit=1)
        seen += [(event.kind, event.card_id, event.idea_id) for event in page.events]
        before = page.older
        if before is None:
            break
    assert len(seen) == len(set(seen)) == len(timeline.read(panel.conn, limit=50).events)


def test_an_unreadable_idea_takes_no_page_down(panel):
    idea_id = panel.building()
    sql(panel, "UPDATE ideas SET draft = '{' WHERE id = ?", idea_id)
    for address in PAGES:
        assert f'href="/ideas/{idea_id}"' not in panel.page(address)


def under_way(panel):
    page = panel.page("/")
    if 'id="running"' not in page:
        return ""
    start = page.index('id="running"')
    return page[start:page.index("</section>", start)]


def test_ideas_that_are_built_go_out_or_are_measured_are_under_way(panel):
    building, going_out, measured, opened = (panel.building(), panel.building(), panel.building(),
                                             panel.ideas.create("demo-shop", "Later.", panel.clock()).id)
    panel.changed(going_out, ReleaseStep.MERGING, letter="c")
    panel.ideas.set_release(measured, version="1.5")
    sql(panel, "UPDATE ideas SET status = ? WHERE id = ?", IdeaStatus.MEASURING, measured)
    found = under_way(panel)
    for idea_id, state in ((building, "Being built"), (going_out, "Being released"),
                           (measured, "Checking whether it helped")):
        row = found[found.index(f'href="/ideas/{idea_id}"'):]
        assert state in row[:row.index("</li>")]
    assert f'href="/ideas/{opened}"' not in found


def test_an_idea_that_stopped_is_shown_once(panel):
    rejected, stopped = panel.building(), panel.building()
    commit = panel.changed(rejected)
    panel.post(f"/ideas/{rejected}/changes/{commit}/decision", decision="reject")
    panel.run(stopped, "review_rejected")
    found = under_way(panel)
    assert f'href="/ideas/{rejected}"' in found and "Change rejected" in found
    # What waits for the owner stands above and is not repeated below.
    assert f'href="/ideas/{stopped}"' not in found and f'href="/ideas/{stopped}"' in panel.page("/")


def test_a_failed_take_back_of_a_closed_idea_is_shown(panel):
    idea_id = panel.building()
    panel.changed(idea_id, *OUT, ReleaseStep.ROLLING_BACK, ReleaseStep.FAILED)
    sql(panel, "UPDATE ideas SET status = ? WHERE id = ?", IdeaStatus.CLOSED, idea_id)
    assert f'href="/ideas/{idea_id}"' in under_way(panel)
    assert "Needs your help" in under_way(panel)
