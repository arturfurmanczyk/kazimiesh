import html
import re
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta

import pytest
from fastapi.testclient import TestClient
from ideas_helpers import SHARE, USE, Ideas, IdeaStatus, Stage, configured, draft
from projects_helpers import Screen
from web_helpers import BASE

from kazimiesh.core.types import Risk, Verdict
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import ChangeKind, IdeaDecision, MeasureKind, Size


@pytest.fixture
def panel(tmp_path):
    return Ideas(tmp_path)


def _every_post(idea_id):
    return [f"/projects/demo-shop/ideas"] + [
        f"/ideas/{idea_id}/{action}" for action in ("publish", "decide", "stage", "release", "verdict", "again")]


def test_every_address_needs_a_session(panel):
    idea_id = panel.talking()
    stranger = TestClient(panel.client.app, base_url=BASE, follow_redirects=False)
    for path in ("/projects/demo-shop/ideas", f"/ideas/{idea_id}", f"/ideas/{idea_id}/brief.md"):
        answer = stranger.get(path)
        assert answer.status_code == 303 and answer.headers["location"].startswith("/login"), path
        assert "Show example" not in answer.text
    for path in _every_post(idea_id):
        answer = stranger.post(path, data={"words": "x", "decision": "no"})
        assert answer.status_code == 303 and answer.headers["location"].startswith("/login"), path
    assert panel.count("ideas") == 1 and panel.count("idea_decisions") == 1


def test_signing_in_returns_to_the_idea(panel):
    idea_id = panel.waiting()
    stranger = TestClient(panel.client.app, base_url=BASE, follow_redirects=False)
    assert stranger.get(f"/ideas/{idea_id}").headers["location"] == f"/login?next=/ideas/{idea_id}"
    assert "lost=1" in stranger.post(f"/ideas/{idea_id}/decide").headers["location"]
    page = stranger.get(f"/login?next=/ideas/{idea_id}").text
    assert f'value="/ideas/{idea_id}"' in page


def test_a_form_without_csrf_changes_nothing(panel):
    idea_id = panel.opened()
    for path in _every_post(idea_id):
        answer = panel.client.post(path, data={"csrf": "wrong", "words": "New", "decision": "yes", "shown": "open"})
        assert answer.status_code == 403, path
    assert panel.count("ideas") == 1 and panel.count("idea_decisions") == 0


def test_the_field_says_that_the_idea_goes_to_a_model(panel):
    assert "trafi do modelu" in panel.page("/projects/demo-shop/ideas", "pl")
    assert "sent to a model" in panel.page("/projects/demo-shop/ideas")


def test_a_project_has_a_tab_of_ideas(panel):
    assert 'href="/projects/demo-shop/ideas"' in panel.page("/projects/demo-shop")


def test_a_new_idea_waits_for_its_card(panel):
    answer = panel.post("/projects/demo-shop/ideas", words="  Show examples on the empty page.\r\n")
    assert answer.status_code == 303
    (idea,) = panel.ideas.list()
    assert (idea.words, idea.app_id, idea.project) == ("Show examples on the empty page.", "demo-shop", "demo")
    assert answer.headers["location"] == f"/ideas/{idea.id}"
    assert f'href="/ideas/{idea.id}"' in panel.page("/projects/demo-shop/ideas")
    assert "not written the card yet" in panel.page(f"/ideas/{idea.id}")


@pytest.mark.parametrize("words", ["", "  \r\n ", "x" * 2001, "a\0b"])
def test_words_that_cannot_be_kept_are_explained_and_not_lost(panel, words):
    answer = panel.post("/projects/demo-shop/ideas", words=words)
    assert answer.status_code == 400 and panel.count("ideas") == 0
    assert 'name="words"' in answer.text
    if words.startswith("x"):
        assert "x" * 2001 in answer.text


def test_a_long_idea_in_polish_letters_fits_the_form(panel):
    assert panel.post("/projects/demo-shop/ideas", words="ż" * 2000).status_code == 303


def test_an_idea_written_twice_by_a_double_click_is_one(panel):
    first = panel.post("/projects/demo-shop/ideas", words="Show examples.")
    again = panel.post("/projects/demo-shop/ideas", words="Show examples.\r\n")
    assert first.headers["location"] == again.headers["location"] and panel.count("ideas") == 1
    panel.post("/projects/my-app/ideas", words="Show examples.")
    panel.clock.pass_time(seconds=61)
    panel.post("/projects/demo-shop/ideas", words="Show examples.")
    assert panel.count("ideas") == 3


def test_an_unknown_part_and_an_unknown_idea_are_refused(panel):
    assert panel.post("/projects/nothing/ideas", words="x").status_code == 404
    for path in ("/ideas/999", "/ideas/abc", "/ideas/99999999999999999999", "/ideas/999/brief.md"):
        assert panel.client.get(path).status_code == 404, path
    assert panel.post("/ideas/999/decide", decision="no", shown="open").status_code == 404


def test_the_card_shows_what_the_owner_decides_on(panel):
    page = panel.text(f"/ideas/{panel.opened()}")
    for part in ("Show example searches.", "Most visitors leave on the product page.", "Show three example searches.",
                 "More visitors finish an order.", "Ask five visitors first.", "Nobody knows why they leave.",
                 "Medium", "Low", "product", "order", "5%", "28 days"):
        assert part in page, part
    for decision in ("yes", "talk", "later", "no"):
        assert f'value="{decision}"' in page


def test_a_large_idea_can_be_built_at_once(panel):
    idea_id = panel.opened(size=Size.LARGE, change=ChangeKind.FUNCTION)
    page = panel.page(f"/ideas/{idea_id}")
    assert 'value="talk"' in page and 'value="yes"' in page
    assert "You can also talk it over first" in page
    assert panel.post(f"/ideas/{idea_id}/decide", decision="yes", shown="open").status_code == 303
    assert panel.status(idea_id) == IdeaStatus.BUILDING


def test_a_second_decision_explains_itself_and_changes_nothing(panel):
    idea_id = panel.opened()
    first = panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="too_expensive", note="Not now.",
                       shown="open")
    assert first.status_code == 303
    second = panel.post(f"/ideas/{idea_id}/decide", decision="yes", shown="open")
    assert second.status_code == 409 and "Nothing was changed" in second.text
    assert panel.status(idea_id) == IdeaStatus.REJECTED and panel.count("idea_decisions") == 1
    page = panel.page(f"/ideas/{idea_id}")
    assert "Too expensive" in page and "Not now." in page


@pytest.mark.parametrize("made", ["talking", "building"])
def test_a_stale_no_cannot_drop_an_idea_that_moved_on(panel, made):
    idea_id = panel.opened()
    panel.ideas.decide(idea_id, IdeaDecision.TALK, panel.clock())
    if made == "building":
        panel.ideas.set_stage(idea_id, Stage.BUILD)
    stale = "open" if made == "talking" else "talking"
    answer = panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="bad_idea", shown=stale)
    assert answer.status_code == 409 and panel.status(idea_id) == IdeaStatus(made)


def test_a_decision_without_the_state_it_was_drawn_from_is_refused(panel):
    idea_id = panel.opened()
    for shown in ({}, {"shown": "nonsense"}):
        assert panel.post(f"/ideas/{idea_id}/decide", decision="yes", **shown).status_code == 409
    assert panel.status(idea_id) == IdeaStatus.OPEN


def test_every_decision_form_carries_the_state(panel):
    for idea_id in (panel.opened(), panel.talking(), panel.building(), panel.drafted()):
        page = panel.page(f"/ideas/{idea_id}")
        forms = re.findall(rf'<form method="post" action="/ideas/{idea_id}/decide">.*?</form>', page, re.S)
        assert forms
        for form in forms:
            assert f'name="shown" value="{panel.status(idea_id)}"' in form


def test_a_no_needs_a_reason_and_keeps_the_note(panel):
    idea_id = panel.opened()
    answer = panel.post(f"/ideas/{idea_id}/decide", decision="no", note="My note.", shown="open")
    assert answer.status_code == 400 and "My note." in answer.text and panel.status(idea_id) == IdeaStatus.OPEN
    answer = panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="bad_idea", note="n" * 501, shown="open")
    assert answer.status_code == 400 and panel.status(idea_id) == IdeaStatus.OPEN
    assert panel.post(f"/ideas/{idea_id}/decide", decision="maybe", shown="open").status_code == 400


def test_yes_talk_and_later(panel):
    for decision, status in (("yes", "building"), ("talk", "talking"), ("later", "later")):
        idea_id = panel.opened()
        assert panel.post(f"/ideas/{idea_id}/decide", decision=decision, shown="open").status_code == 303
        assert panel.status(idea_id) == IdeaStatus(status)
    assert "2026-04-09" in panel.page(f"/ideas/{idea_id}")


def test_a_talked_over_idea_goes_through_its_stages(panel):
    idea_id = panel.talking()
    page = panel.page(f"/ideas/{idea_id}")
    assert 'name="shown" value="talk"' in page and f"/ideas/{idea_id}/brief.md" in page
    assert panel.post(f"/ideas/{idea_id}/stage", stage="worth", shown="talk").status_code == 303
    assert panel.ideas.get(idea_id).stage == Stage.WORTH
    stale = panel.post(f"/ideas/{idea_id}/stage", stage="build", shown="talk")
    assert stale.status_code == 409 and panel.status(idea_id) == IdeaStatus.TALKING
    assert panel.post(f"/ideas/{idea_id}/stage", stage="build", shown="worth").status_code == 303
    assert panel.status(idea_id) == IdeaStatus.BUILDING
    assert panel.post(f"/ideas/{idea_id}/stage", stage="worth", shown="build").status_code == 409
    assert panel.post(f"/ideas/{idea_id}/stage", stage="nonsense", shown="build").status_code == 400


def test_an_idea_in_building_takes_its_release(panel):
    idea_id = panel.building()
    assert 'name="by"' in panel.page(f"/ideas/{idea_id}")
    for fields in ({"by": "version", "version": ""}, {"by": "version", "version": "a b"},
                   {"by": "day", "day": "2099-01-01"}, {"by": "day", "day": "2020-01-01"}, {"by": "day", "day": "no"}):
        assert panel.post(f"/ideas/{idea_id}/release", shown="|", **fields).status_code == 400, fields
    assert panel.ideas.get(idea_id).release_version is None
    assert panel.post(f"/ideas/{idea_id}/release", by="version", version=" 2.0.1 ", shown="|").status_code == 303
    assert "2.0.1" in panel.page(f"/ideas/{idea_id}")
    assert panel.post(f"/ideas/{idea_id}/release", by="day", day="2026-03-09", shown="2.0.1|").status_code == 303
    assert panel.ideas.get(idea_id).release_day.isoformat() == "2026-03-09"
    other = panel.opened()
    assert panel.post(f"/ideas/{other}/release", by="version", version="1", shown="|").status_code == 409


def test_the_file_is_offered_only_while_talked_over_or_built(panel):
    for idea_id in (panel.waiting(), panel.drafted(), panel.opened(), panel.closed(), panel.measuring()):
        assert "brief.md" not in panel.page(f"/ideas/{idea_id}")
        assert panel.client.get(f"/ideas/{idea_id}/brief.md").status_code == 404
    for idea_id in (panel.talking(), panel.building()):
        assert f'href="/ideas/{idea_id}/brief.md"' in panel.page(f"/ideas/{idea_id}")
        answer = panel.client.get(f"/ideas/{idea_id}/brief.md")
        assert answer.status_code == 200
        assert answer.headers["content-type"] == "text/markdown; charset=utf-8"
        assert answer.headers["content-disposition"] == f'attachment; filename="idea-{idea_id}.md"'
        assert f"Kazimiesh-Idea: demo-shop/{idea_id}" in answer.text
        assert "More visitors finish an order, at least 5 of 100." in answer.text


def test_a_failed_draft_offers_to_fill_it_in_or_try_again(panel):
    idea_id = panel.waiting()
    panel.ideas.failed(idea_id, "growth_budget_reached", panel.clock(), counts=False)
    page = panel.text(f"/ideas/{idea_id}")
    assert "limit for ideas is used up" in page
    assert f'action="/ideas/{idea_id}/again"' in page and f'action="/ideas/{idea_id}/publish"' in page
    # Folded, or on a phone the long form pushes the reason and the retry button off the screen.
    assert "<details open>" not in page
    assert panel.post(f"/ideas/{idea_id}/again").status_code == 303
    assert panel.ideas.get(idea_id).failure is None


def test_an_unknown_failure_code_does_not_break_the_page(panel):
    idea_id = panel.waiting()
    panel.ideas.failed(idea_id, "some_new_code", panel.clock(), counts=True)
    assert "some_new_code" in panel.page(f"/ideas/{idea_id}")


def test_an_idea_whose_drafts_were_all_interrupted_offers_to_try_again(panel):
    idea_id = panel.waiting()
    for _ in range(3):
        panel.ideas.start_try(idea_id, panel.clock())
    # The third may still be writing: nothing is called interrupted before it had its time.
    assert "not written the card yet" in panel.page(f"/ideas/{idea_id}")
    panel.clock.pass_time(hours=1)
    page = panel.text(f"/ideas/{idea_id}")
    assert "was interrupted" in page and "not written the card yet" not in page
    assert f'action="/ideas/{idea_id}/again"' in page
    assert "przerwane" in panel.text(f"/ideas/{idea_id}", "pl")
    assert panel.post(f"/ideas/{idea_id}/again").status_code == 303
    assert panel.ideas.get(idea_id).tries == 0


@pytest.mark.parametrize("code", [
    "budget_reached", "own_budget_reached", "growth_budget_reached", "cost_not_written", "wrong_application",
    "no_answer", "refusal", "model_context_window_exceeded", "connection", "status_401", "status_529", "bad_answer",
    "failed", "code_missing", "not_started",
])
@pytest.mark.parametrize("language", ["en", "pl"])
def test_every_failure_of_a_draft_reads_as_a_sentence(panel, code, language):
    idea_id = panel.waiting()
    panel.ideas.failed(idea_id, code, panel.clock(), counts=False)
    page = panel.text(f"/ideas/{idea_id}", language)
    said = re.search(r'<p class="alert">(.*?)</p>', page, re.S).group(1)
    assert "_" not in said and "idea.failure" not in said, said
    assert not said.rstrip().endswith("."  + code)


def test_an_owner_can_fill_in_a_card_without_a_model(panel):
    idea_id = panel.waiting()
    assert panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(size="large", risk="low")).status_code == 303
    idea = panel.ideas.get(idea_id)
    assert idea.status == IdeaStatus.OPEN
    assert (idea.draft.size, idea.draft.risk) == (Size.MEDIUM, Risk.MEDIUM)
    assert idea.draft.seen == "Seen by me." and idea.draft.language == "en"


def test_the_kind_of_a_card_filled_in_by_hand_sets_its_size(panel):
    idea_id = panel.waiting()
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(change="function"))
    assert panel.ideas.get(idea_id).draft.size == Size.LARGE


def test_an_empty_card_says_that_there_are_no_data(panel):
    idea_id = panel.waiting()
    fields = panel.card_fields(seen="", serves="", alternative="", why_unsure="")
    assert panel.post(f"/ideas/{idea_id}/publish", **fields).status_code == 303
    card = panel.ideas.get(idea_id).draft
    assert "No data" in card.seen and card.alternative == "Do nothing."


def test_the_owner_cannot_make_a_card_look_smaller_or_safer(panel):
    idea_id = panel.drafted(size=Size.LARGE, risk=Risk.HIGH, change=ChangeKind.FUNCTION)
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(change="text", size="medium", risk="low"))
    card = panel.ideas.get(idea_id).draft
    assert (card.size, card.risk, card.change) == (Size.LARGE, Risk.HIGH, ChangeKind.TEXT)


def test_a_draft_that_lands_while_the_owner_types_keeps_its_size_and_risk(panel):
    idea_id = panel.waiting()
    assert "publish" in panel.page(f"/ideas/{idea_id}")
    panel.ideas.save_draft(idea_id, draft(size=Size.LARGE, risk=Risk.HIGH))
    assert panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields()).status_code == 303
    card = panel.ideas.get(idea_id).draft
    assert (card.size, card.risk) == (Size.LARGE, Risk.HIGH)


def test_saving_a_card_twice_changes_nothing(panel):
    idea_id = panel.waiting()
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields())
    again = panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(proposal="Other.", shown="waiting"))
    assert again.status_code == 409 and panel.ideas.get(idea_id).draft.proposal == "Add example searches."


def test_the_draft_of_a_model_is_the_start_of_the_form(panel):
    idea_id = panel.drafted(expected=SHARE)
    page = panel.text(f"/ideas/{idea_id}")
    assert "Show three example searches." in page and 'value="step_share:buy:product:order" selected' in page
    assert re.search(r'name="target"[^>]*value="5"', page)
    for decision in ("yes", "talk", "later"):
        assert f'name="decision" value="{decision}"' in page


@pytest.mark.parametrize("measure, target, expected", [
    ("step_share:buy:product:cart", "12,5", (MeasureKind.STEP_SHARE, "buy", 0.125)),
    ("action_use:add-to-cart", "40", (MeasureKind.ACTION_USE, "add-to-cart", 40)),
    ("metric:load-time", "0", (MeasureKind.METRIC, "load-time", 0)),
])
def test_the_owner_picks_a_measure_and_a_target(panel, measure, target, expected):
    idea_id = panel.waiting()
    assert panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(measure=measure, target=target)).status_code == 303
    got = panel.ideas.get(idea_id).draft.expected
    assert (got.measure.kind, got.measure.name, got.target) == expected


@pytest.mark.parametrize("measure, target", [
    ("step_share:buy:product:cart", "101"), ("step_share:buy:product:cart", "0"), ("action_use:add-to-cart", "-1"),
    ("action_use:add-to-cart", "nan"), ("action_use:add-to-cart", ""), ("action_use:other", "4"),
])
def test_a_wrong_target_is_explained_and_the_card_is_not_lost(panel, measure, target):
    idea_id = panel.waiting()
    answer = panel.post(f"/ideas/{idea_id}/publish",
                        **panel.card_fields(proposal="My long proposal.", measure=measure, target=target))
    assert answer.status_code == 400 and "My long proposal." in answer.text
    assert panel.status(idea_id) == IdeaStatus.WAITING


def test_a_card_keeps_a_measure_the_model_chose_for_a_new_function(panel):
    idea_id = panel.drafted(expected=USE.__class__(USE.measure.__class__(MeasureKind.OPERATION_USE, "search_examples"), 3))
    panel.post(f"/ideas/{idea_id}/publish",
               **panel.card_fields(measure="operation_use:search_examples", target="7"))
    got = panel.ideas.get(idea_id).draft.expected
    assert (got.measure.name, got.target) == ("search_examples", 7)


def test_long_texts_of_a_model_survive_the_form(panel):
    long = "ż" * 2000
    idea_id = panel.waiting()
    fields = panel.card_fields(seen=long, proposal=long + "\n\n- a/file.py", serves=long, alternative=long,
                               why_unsure=long)
    assert panel.post(f"/ideas/{idea_id}/publish", **fields).status_code == 303


def test_a_drafted_idea_can_be_dropped(panel):
    idea_id = panel.drafted()
    assert panel.post(f"/ideas/{idea_id}/decide", decision="no", reason="bad_idea", shown="open").status_code == 303
    assert panel.status(idea_id) == IdeaStatus.REJECTED


def test_an_idea_with_markup_is_shown_as_text(panel):
    attack = '<script>alert("x")</script>'
    idea_id = panel.opened(words=attack, seen=attack, proposal=attack, serves=attack, alternative=attack,
                           why_unsure=attack)
    for path in (f"/ideas/{idea_id}", "/projects/demo-shop/ideas", "/"):
        page = panel.page(path)
        assert "<script" not in page and "&lt;script&gt;" in page


def test_the_words_of_an_idea_reach_no_log(panel, caplog):
    secret = "only-in-the-idea"
    idea_id = panel.opened(words=secret, proposal=secret)
    panel.page(f"/ideas/{idea_id}")
    panel.post(f"/ideas/{idea_id}/decide", decision="yes", shown="nonsense")
    panel.post("/projects/demo-shop/ideas", words=secret * 200)
    assert secret not in caplog.text


def test_a_release_form_drawn_before_another_record_changes_nothing(panel):
    idea_id = panel.building()
    assert 'name="shown" value="|"' in panel.page(f"/ideas/{idea_id}")
    # The night run, or another tab, records the version while this page is open.
    panel.ideas.set_release(idea_id, version="2.0.1")
    answer = panel.post(f"/ideas/{idea_id}/release", by="day", day="2026-03-09", shown="|")
    assert answer.status_code == 409
    idea = panel.ideas.get(idea_id)
    assert (idea.release_version, idea.release_day) == ("2.0.1", None)


def test_the_home_page_says_that_an_idea_waits_for_a_judgment(panel):
    panel.closed(Verdict.NOT_ENOUGH_DATA, before=None, after=None)
    waiting = panel.text("/")
    waiting = waiting[waiting.index('id="waiting"'):waiting.index('id="projects"')]
    assert "Waiting for your judgment" in waiting and "Finished" not in waiting


def test_measured_numbers_are_rounded(panel):
    page = panel.text(f"/ideas/{panel.closed(Verdict.HELPED, before=0.0412371134, after=0.0666666667)}")
    assert "4.1%" in page and "6.7%" in page and "4.12" not in page


def test_an_open_idea_waits_on_the_home_page(panel):
    card = panel.card()
    idea_id = panel.opened(words="Show example searches.")
    page = panel.text("/")
    assert f'href="/ideas/{idea_id}"' in page and f'href="/cards/{card.id}"' in page
    waiting = page[page.index('id="waiting"'):page.index('id="projects"')]
    assert "Idea" in waiting and f"/ideas/{idea_id}" in waiting
    assert "Waiting for you: 2" in page


def test_what_needs_the_owner_is_counted(panel):
    panel.opened(), panel.drafted(), panel.closed(Verdict.NOT_ENOUGH_DATA), panel.talking()
    assert "Waiting for you: 3" in panel.text("/projects/demo-shop")
    assert "Waiting for you: 3" in panel.text("/")


def test_without_something_waiting_the_ideas_stay_quiet(panel):
    building, waiting = panel.building(), panel.waiting()
    page = panel.text("/")
    assert "Nothing waits for you" in page and 'id="waiting"' not in page
    # The one in building is under way; the one without a card is only in the history.
    under_way = page[page.index('id="running"'):]
    under_way = under_way[:under_way.index("</section>")]
    assert f'/ideas/{building}"' in under_way and f'/ideas/{waiting}"' not in under_way


def test_the_list_of_ideas_is_grouped_by_what_happens(panel):
    open_, later, building = panel.opened(), panel.opened(), panel.building()
    panel.ideas.decide(later, IdeaDecision.LATER, panel.clock())
    page = panel.page("/projects/demo-shop/ideas")
    assert page.index(f"/ideas/{open_}\"") < page.index(f"/ideas/{building}\"") < page.index(f"/ideas/{later}\"")
    assert "/ideas/" not in panel.page("/projects/my-app/ideas").split("</form>")[-1]


def test_the_owners_judgment_is_not_called_a_measurement(panel):
    idea_id = panel.closed(Verdict.NOT_ENOUGH_DATA, before=None, after=None)
    page = panel.text(f"/ideas/{idea_id}")
    assert f'action="/ideas/{idea_id}/verdict"' in page and 'value="not_enough_data"' not in page
    assert panel.post(f"/ideas/{idea_id}/verdict", verdict="not_enough_data").status_code == 400
    assert panel.post(f"/ideas/{idea_id}/verdict", verdict="helped").status_code == 303
    page = panel.text(f"/ideas/{idea_id}")
    assert "Your judgment: Helped" in page and "Measured" not in page.split("Your judgment")[1][:200]
    assert panel.post(f"/ideas/{idea_id}/verdict", verdict="worse").status_code == 409


def test_a_measured_result_shows_before_and_after(panel):
    page = panel.text(f"/ideas/{panel.closed(Verdict.HELPED, before=0.04, after=0.06)}")
    assert "Helped" in page and "4%" in page and "6%" in page and "Your judgment" not in page


@pytest.mark.parametrize("more", [
    {"expected": USE, "change": ChangeKind.FUNCTION, "size": Size.LARGE}, {"expected": USE},
])
def test_an_unused_function_gets_three_ways_on(panel, more):
    idea_id = panel.waiting()
    panel.ideas.publish(idea_id, draft(**more))
    panel.ideas.decide(idea_id, IdeaDecision.TALK, panel.clock())
    panel.ideas.set_stage(idea_id, Stage.BUILD)
    panel.ideas.start_measuring(idea_id, panel.clock().date() - timedelta(days=61))
    day = panel.clock().date()
    from kazimiesh.growth.types import Judged
    panel.ideas.close(idea_id, Judged(Verdict.NO_CHANGE, None, 0.5), day - timedelta(days=89), day, panel.clock())
    page = panel.text(f"/ideas/{idea_id}")
    assert "improve it, show it better, or remove it" in page


def test_a_result_of_a_path_offers_no_three_ways(panel):
    assert "show it better" not in panel.page(f"/ideas/{panel.closed(Verdict.NO_CHANGE)}")


def test_the_result_names_other_releases_of_that_time(panel):
    idea_id = panel.closed()
    other = panel.building()
    panel.ideas.set_release(other, day=panel.clock().date() - timedelta(days=5))
    card = panel.card()
    panel.approve(card)
    panel.cards.set_release(card.id, day=panel.clock().date() - timedelta(days=4))
    old = panel.card(operation="old.op")
    panel.approve(old)
    panel.cards.set_release(old.id, day=panel.clock().date() - timedelta(days=90))
    for days, version in ((20, "1.0.0"), (3, "1.1.0")):
        panel.fetched(version=version, at=panel.clock() - timedelta(days=days))
    page = panel.text(f"/ideas/{idea_id}")
    part = page[page.index("Other releases of that time"):]
    assert f"/ideas/{other}" in part and f"/cards/{card.id}" in part and "1.1.0" in part
    assert f"/cards/{old.id}" not in part


def test_an_idea_without_a_measure_says_so(panel):
    page = panel.text(f"/ideas/{panel.opened(expected=None)}")
    assert "No measure" in page


def test_the_pages_work_in_polish(panel):
    ids = [panel.waiting(), panel.drafted(), panel.opened(), panel.talking(), panel.building(),
           panel.measuring(), panel.closed(), panel.refused(panel.opened())]
    for idea_id in ids:
        assert '<html lang="pl">' in panel.page(f"/ideas/{idea_id}", "pl")
    assert "Pomysły" in panel.text("/projects/demo-shop/ideas", "pl")


def test_a_removed_part_keeps_its_ideas_reachable(tmp_path):
    panel = Ideas(tmp_path)
    idea_id = panel.opened(app_id="my-app")
    gone = configured()
    gone = gone.__class__(apps=gone.apps[:1], profiles=gone.profiles)
    again = Screen(tmp_path, gone, ideas=True).sign_in()
    assert 'href="/ideas/' in again.page("/")
    assert "not in the settings" in again.page("/projects/my-app/ideas")
    assert again.page(f"/ideas/{idea_id}")


def test_without_ideas_the_panel_is_as_before(tmp_path):
    panel = Screen(tmp_path, configured()).sign_in()
    for path in ("/projects/demo-shop/ideas", "/ideas/1"):
        assert panel.client.get(path).status_code == 404, path
    assert "/ideas" not in panel.page("/projects/demo-shop") and "/ideas" not in panel.page("/")


def test_the_page_of_an_idea_takes_the_styles_of_a_card(panel):
    for idea_id in (panel.drafted(), panel.opened()):
        assert '<main id="main" class="area-card area-idea">' in panel.page(f"/ideas/{idea_id}")


def test_sensitive_words_typed_by_the_owner_make_the_card_high_risk(panel):
    idea_id = panel.waiting()
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(proposal="Show the price earlier."))
    assert panel.ideas.get(idea_id).draft.risk == Risk.HIGH


def test_sensitive_words_of_the_idea_make_a_hand_filled_card_high_risk(panel):
    idea_id = panel.waiting("Usuń stare konto.")
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields())
    assert panel.ideas.get(idea_id).draft.risk == Risk.HIGH


def test_an_edit_that_adds_sensitive_words_raises_the_risk_of_the_draft(panel):
    idea_id = panel.drafted()
    panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(serves="Fewer refunds."))
    assert panel.ideas.get(idea_id).draft.risk == Risk.HIGH


def test_texts_saved_as_the_model_wrote_them_are_not_judged_again(panel):
    # The measured sentence names steps of a path, and was judged when the card was drafted.
    idea_id = panel.drafted(seen="Measured: 5 of 10 went from cart to payment.")
    draft_ = panel.ideas.get(idea_id).draft
    fields = panel.card_fields(**{name: getattr(draft_, name)
                                  for name in ("seen", "proposal", "serves", "alternative", "why_unsure")})
    panel.post(f"/ideas/{idea_id}/publish", **fields)
    assert panel.ideas.get(idea_id).draft.risk == Risk.LOW


def test_a_card_filled_in_by_hand_has_no_kind_chosen_for_the_owner(panel):
    idea_id = panel.waiting()
    page = panel.page(f"/ideas/{idea_id}")
    select = page[page.index('name="change"'):]
    select = select[:select.index("</select>")]
    assert '<option value="" selected' in select and select.count("selected") == 1
    answer = panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(change=""))
    assert answer.status_code == 400 and "Choose the kind of change." in answer.text
    assert panel.status(idea_id) == IdeaStatus.WAITING


def test_an_unreadable_idea_says_so_and_breaks_no_other_page(panel, caplog):
    broken, sound = panel.waiting("A secret wish."), panel.waiting("Another one.")
    panel.conn.execute("UPDATE ideas SET draft = '{' WHERE id = ?", (broken,))
    listing = panel.text("/projects/demo-shop/ideas")
    assert "Another one." in listing and "A secret wish." not in listing
    assert panel.client.get("/").status_code == 200
    answer = panel.client.get(f"/ideas/{broken}", headers={"accept-language": "en"})
    assert "cannot be read" in answer.text and "secret" not in answer.text
    assert panel.client.get(f"/ideas/{broken}/brief.md").status_code == answer.status_code >= 400
    assert "secret" not in caplog.text and str(broken) in caplog.text


def test_a_release_given_by_day_does_not_name_its_own_version_as_another(panel):
    idea_id = panel.closed()
    released = panel.ideas.get(idea_id).release_day
    # The version that went out on that day is first downloaded on the night after it.
    for day, version in ((-5, "1.0.0"), (1, "2.0.0"), (9, "2.1.0")):
        moment = datetime.combine(released + timedelta(days=day), time(3), UTC)
        panel.fetched(version=version, at=moment)
    part = panel.text(f"/ideas/{idea_id}")
    part = part[part.index("Other releases of that time"):]
    assert "2.1.0" in part and "2.0.0" not in part


def test_a_card_that_arrived_while_the_owner_typed_is_shown_before_theirs_is_saved(panel):
    idea_id = panel.waiting()
    assert 'name="shown" value="waiting"' in panel.page(f"/ideas/{idea_id}")
    panel.ideas.save_draft(idea_id, draft(proposal="The proposal of the model."))
    typed = panel.card_fields(proposal="What I typed.", seen="", shown="waiting")
    answer = panel.post(f"/ideas/{idea_id}/publish", **typed)
    assert answer.status_code == 409 and panel.status(idea_id) == IdeaStatus.OPEN
    assert panel.ideas.get(idea_id).draft.proposal == "The proposal of the model."
    page = html.unescape(answer.text)
    assert "The proposal of the model." in page and "What I typed." in page
    assert 'name="shown" value="open"' in answer.text
    # Only what was typed is kept: a field left empty must not wipe what the model has just written.
    assert re.search(r'<textarea id="f-seen"[^>]*>\n(.*?)</textarea>', answer.text, re.S).group(1) == draft().seen
    assert re.search(r'<option value="step_share:buy:product:order" selected', answer.text)
    assert panel.post(f"/ideas/{idea_id}/publish", **{**typed, "shown": "open"}).status_code == 303
    assert panel.ideas.get(idea_id).draft.proposal == "What I typed."


def test_a_draft_that_lands_while_the_card_is_being_saved_is_not_overwritten(panel, monkeypatch):
    idea_id = panel.waiting()
    real = SqliteIdeas.publish

    def publish(self, number, card, **kwargs):
        self.save_draft(number, draft(proposal="The proposal of the model."))
        return real(self, number, card, **kwargs)

    monkeypatch.setattr(SqliteIdeas, "publish", publish)
    answer = panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(proposal="What I typed.", shown="waiting"))
    assert answer.status_code == 409 and panel.status(idea_id) == IdeaStatus.OPEN
    assert "What I typed." in answer.text


def test_a_card_form_without_the_state_it_was_drawn_from_is_refused(panel):
    idea_id = panel.waiting()
    for shown in ("", "nonsense"):
        answer = panel.post(f"/ideas/{idea_id}/publish", **panel.card_fields(shown=shown))
        assert answer.status_code == 409 and panel.status(idea_id) == IdeaStatus.WAITING


def test_the_file_of_the_panel_names_the_paths_of_the_settings(tmp_path):
    base = configured()
    shop = replace(base.apps[0], sensitive_paths=("shop/admin*",), closed_paths=("shop/billing/*",))
    panel = Screen(tmp_path, replace(base, apps=(shop, *base.apps[1:])), ideas=True).sign_in()
    idea_id = panel.ideas.create("demo-shop", "Show example searches.", panel.clock()).id
    panel.ideas.publish(idea_id, draft())
    panel.ideas.decide(idea_id, IdeaDecision.TALK, panel.clock())
    brief = panel.page(f"/ideas/{idea_id}/brief.md")
    assert "shop/admin*" in brief and "shop/billing/*" in brief


@pytest.mark.parametrize("language, said", [("en", "was taken back"), ("pl", "została wycofana")])
def test_an_idea_closed_because_its_change_was_taken_back_has_no_verdict(panel, language, said):
    idea_id = panel.measuring()
    panel.ideas.take_back_release(idea_id, 1, panel.clock())
    page = panel.text(f"/ideas/{idea_id}", language)
    assert said in page and "verdict." not in page
    panel.page("/")
    panel.page("/projects/demo-shop/ideas")
