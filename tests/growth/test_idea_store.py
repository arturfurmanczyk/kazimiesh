from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest

from kazimiesh.core.db import connect
from kazimiesh.core.settings import load_settings
from kazimiesh.core.types import Confidence, NotAllowed, Risk, Verdict
from kazimiesh.growth.store import IdeaNotFound, IdeaRecord, IdeaUnreadable, SqliteIdeas
from kazimiesh.growth.types import (
    ChangeKind, IdeaDecision, IdeaDraft, IdeaReject, IdeaStatus, Judged, Size, Stage,
)

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
TODAY = NOW.date()

SETTINGS = load_settings("""\
apps:
  - id: demo-shop
    name: Demo shop
    project: demo
    source: {host: demo.example, user: kazimiesh}
    code_path: code
  - id: demo-site
    name: Demo site
    project: demo
""")

DRAFT = IdeaDraft(
    seen="Measured: 90 of 240.", proposal="Show examples.", serves="More orders.", alternative="Do nothing.",
    change=ChangeKind.LAYOUT, size=Size.MEDIUM, risk=Risk.LOW, confidence=Confidence.LOW, why_unsure="Unknown why.",
    expected=None, language="en",
)
LARGE = replace(DRAFT, change=ChangeKind.FUNCTION, size=Size.LARGE)


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "kazimiesh.db")
    yield connection
    connection.close()


@pytest.fixture
def ideas(conn):
    return SqliteIdeas(conn, SETTINGS)


def waiting(ideas, words="Show three examples.", app="demo-shop"):
    return ideas.create(app, words, NOW).id


def opened(ideas, draft=DRAFT):
    number = waiting(ideas)
    ideas.publish(number, draft)
    return number


def building(ideas, app="demo-shop"):
    number = waiting(ideas, app=app)
    ideas.publish(number, DRAFT)
    ideas.decide(number, IdeaDecision.YES, NOW)
    return number


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_a_new_idea_waits_and_belongs_to_the_project_of_its_part(ideas):
    idea = ideas.create("demo-site", "  Faster pages.\n", NOW)
    assert (idea.project, idea.app_id, idea.words) == ("demo", "demo-site", "Faster pages.")
    assert (idea.status, idea.stage, idea.draft, idea.tries, idea.failure) == (IdeaStatus.WAITING, None, None, 0, None)
    assert idea.created_at == NOW and ideas.get(idea.id) == idea


def test_ideas_are_listed_by_project_and_status(ideas):
    first, second = waiting(ideas), opened(ideas)
    assert [idea.id for idea in ideas.list()] == [first, second]
    assert [idea.id for idea in ideas.list(project="demo", status=IdeaStatus.OPEN)] == [second]
    assert ideas.list(project="other") == []


def test_the_card_of_the_model_waits_for_a_decision_and_the_owner_may_correct_it(ideas):
    number = waiting(ideas)
    assert ideas.save_draft(number, DRAFT).status == IdeaStatus.OPEN
    assert ideas.get(number).draft == DRAFT
    with pytest.raises(NotAllowed):
        ideas.save_draft(number, LARGE)
    assert ideas.publish(number, LARGE).draft == LARGE
    ideas.decide(number, IdeaDecision.YES, NOW)
    with pytest.raises(NotAllowed):
        ideas.publish(number, DRAFT)


def test_a_card_that_waits_for_later_is_not_published_again(ideas):
    number = opened(ideas)
    ideas.decide(number, IdeaDecision.LATER, NOW)
    with pytest.raises(NotAllowed):
        ideas.publish(number, DRAFT)


def test_a_yes_starts_the_building(ideas):
    idea = ideas.decide(opened(ideas), IdeaDecision.YES, NOW)
    assert (idea.status, idea.stage) == (IdeaStatus.BUILDING, Stage.BUILD)


def test_a_large_idea_is_built_with_or_without_a_talk(ideas):
    idea = ideas.decide(opened(ideas, LARGE), IdeaDecision.YES, NOW)
    assert (idea.status, idea.stage) == (IdeaStatus.BUILDING, Stage.BUILD)
    talked = opened(ideas, LARGE)
    assert ideas.decide(talked, IdeaDecision.TALK, NOW).stage == Stage.TALK
    assert ideas.decide(talked, IdeaDecision.YES, NOW).status == IdeaStatus.BUILDING


def test_the_second_of_two_equal_forms_changes_nothing(ideas, conn):
    number = opened(ideas)
    ideas.decide(number, IdeaDecision.NO, NOW, IdeaReject.TOO_EXPENSIVE)
    with pytest.raises(NotAllowed):
        ideas.decide(number, IdeaDecision.YES, NOW)
    assert count(conn, "idea_decisions") == 1 and ideas.get(number).status == IdeaStatus.REJECTED


@pytest.mark.parametrize("decision", [IdeaDecision.YES, IdeaDecision.TALK, IdeaDecision.LATER])
def test_the_same_decision_twice_is_written_once(ideas, conn, decision):
    number = opened(ideas)
    first = ideas.decide(number, decision, NOW)
    with pytest.raises(NotAllowed):
        ideas.decide(number, decision, NOW + timedelta(days=1))
    assert ideas.get(number) == first and count(conn, "idea_decisions") == 1


def test_a_no_needs_a_reason(ideas, conn):
    number = opened(ideas)
    with pytest.raises(ValueError):
        ideas.decide(number, IdeaDecision.NO, NOW)
    with pytest.raises(ValueError):
        ideas.decide(number, IdeaDecision.YES, NOW, IdeaReject.BAD_IDEA)
    with pytest.raises(ValueError):
        ideas.decide(number, IdeaDecision.NO, NOW, IdeaReject.BAD_IDEA, "x" * 501)
    assert count(conn, "idea_decisions") == 0


def test_the_record_holds_the_last_decision_and_its_note(ideas):
    number = opened(ideas)
    assert ideas.record(number) == IdeaRecord(None, None, None, None, None, None, None)
    ideas.decide(number, IdeaDecision.TALK, NOW)
    ideas.decide(number, IdeaDecision.NO, NOW, IdeaReject.ALREADY_THERE, "  We have it. ")
    record = ideas.record(number)
    assert (record.decision, record.reason, record.note) == (
        IdeaDecision.NO, IdeaReject.ALREADY_THERE, "We have it.")


def test_the_owner_can_fill_in_an_idea_the_model_never_answered(ideas):
    number = waiting(ideas)
    ideas.failed(number, "growth_budget_reached", NOW, counts=False)
    assert (ideas.get(number).failure, ideas.get(number).tries) == ("growth_budget_reached", 0)
    idea = ideas.publish(number, DRAFT)
    assert (idea.status, idea.failure) == (IdeaStatus.OPEN, None)


def test_failed_tries_are_counted_until_the_owner_asks_again(ideas, conn):
    number = waiting(ideas)
    for _ in range(3):
        ideas.failed(number, "no_answer", NOW, counts=True)
    assert ideas.get(number).tries == 3
    idea = ideas.try_again(number)
    assert (idea.tries, idea.failure) == (0, None)
    assert conn.execute("SELECT tried_at FROM ideas").fetchone()[0] is None


def test_a_draft_clears_the_failure(ideas):
    number = waiting(ideas)
    ideas.failed(number, "no_answer", NOW, counts=True)
    assert ideas.save_draft(number, DRAFT).failure is None


def test_only_a_waiting_idea_has_tries(ideas):
    number = opened(ideas)
    with pytest.raises(NotAllowed):
        ideas.failed(number, "no_answer", NOW, counts=True)
    with pytest.raises(NotAllowed):
        ideas.try_again(number)


def test_an_idea_for_an_unknown_part_is_refused(ideas, conn):
    with pytest.raises(LookupError):
        ideas.create("other-app", "Words.", NOW)
    assert count(conn, "ideas") == 0


@pytest.mark.parametrize("words", ["", "  \n", "x" * 2001, "a\0b"])
def test_words_are_from_1_to_2000_characters(ideas, words):
    with pytest.raises(ValueError):
        ideas.create("demo-shop", words, NOW)


def test_the_longest_words_are_kept(ideas):
    assert len(ideas.create("demo-shop", "ż" * 2000, NOW).words) == 2000


def test_an_unknown_idea_is_not_found(ideas):
    assert ideas.get(9) is None
    for change in (lambda: ideas.publish(9, DRAFT), lambda: ideas.decide(9, IdeaDecision.YES, NOW),
                   lambda: ideas.record(9), lambda: ideas.try_again(9)):
        with pytest.raises(IdeaNotFound):
            change()


def test_the_stages_of_a_talk_end_in_building(ideas):
    number = opened(ideas, LARGE)
    with pytest.raises(NotAllowed):
        ideas.set_stage(number, Stage.WORTH)
    ideas.decide(number, IdeaDecision.TALK, NOW)
    for stage in (Stage.WORTH, Stage.REQUIREMENTS):
        assert ideas.set_stage(number, stage).stage == stage
    idea = ideas.set_stage(number, Stage.BUILD)
    assert (idea.status, idea.stage) == (IdeaStatus.BUILDING, Stage.BUILD)
    with pytest.raises(NotAllowed):
        ideas.set_stage(number, Stage.TALK)


def test_the_owner_says_what_was_released(ideas):
    number = building(ideas)
    with pytest.raises(ValueError):
        ideas.set_release(number)
    with pytest.raises(ValueError):
        ideas.set_release(number, version="1.2", day=TODAY)
    with pytest.raises(ValueError):
        ideas.set_release(number, version="two words")
    assert ideas.set_release(number, version=" 1.2 ").release_version == "1.2"
    idea = ideas.set_release(number, day=TODAY)
    assert (idea.release_version, idea.release_day) == (None, TODAY)


def test_only_an_idea_in_building_takes_a_release(ideas):
    with pytest.raises(NotAllowed):
        ideas.set_release(opened(ideas), day=TODAY)


def test_a_mark_in_the_running_code_is_recognised(ideas):
    known, other, earlier = building(ideas), building(ideas, "demo-site"), building(ideas)
    released = building(ideas)
    ideas.set_release(released, version="1.0")
    marks = {known: NOW, other: NOW, earlier: NOW - timedelta(days=1), released: NOW, 99: NOW}
    assert ideas.recognise("demo-shop", marks, "1.2", TODAY) == [known]
    assert (ideas.get(known).release_version, ideas.get(known).release_day) == ("1.2", None)
    assert ideas.get(released).release_version == "1.0"


def test_without_a_version_the_day_is_recorded(ideas):
    number = building(ideas)
    assert ideas.recognise("demo-shop", {number: NOW}, "not a version", TODAY) == [number]
    assert (ideas.get(number).release_version, ideas.get(number).release_day) == (None, TODAY)


def measuring(ideas):
    number = building(ideas)
    ideas.start_measuring(number, TODAY)
    return number


def test_a_measured_idea_closes_with_its_verdict(ideas):
    number = measuring(ideas)
    assert (ideas.get(number).status, ideas.get(number).release_day) == (IdeaStatus.MEASURING, TODAY)
    idea = ideas.close(number, Judged(Verdict.HELPED, 0.3, 0.5), date(2026, 2, 1), TODAY, NOW)
    assert (idea.status, idea.stage) == (IdeaStatus.CLOSED, None)
    record = ideas.record(number)
    assert (record.verdict, record.given_by, record.before, record.after) == (Verdict.HELPED, "measured", 0.3, 0.5)
    with pytest.raises(NotAllowed):
        ideas.close(number, Judged(Verdict.WORSE, 0.3, 0.1), date(2026, 2, 1), TODAY, NOW)


def test_the_owner_judges_only_what_the_numbers_could_not(ideas, conn):
    helped = measuring(ideas)
    ideas.close(helped, Judged(Verdict.HELPED, 0.3, 0.5), TODAY, TODAY, NOW)
    with pytest.raises(NotAllowed):
        ideas.owner_verdict(helped, Verdict.WORSE, NOW)

    unsure = measuring(ideas)
    with pytest.raises(NotAllowed):
        ideas.owner_verdict(unsure, Verdict.HELPED, NOW)
    ideas.close(unsure, Judged(Verdict.NOT_ENOUGH_DATA, None, None), TODAY, TODAY, NOW)
    with pytest.raises(ValueError):
        ideas.owner_verdict(unsure, Verdict.NOT_ENOUGH_DATA, NOW)
    ideas.owner_verdict(unsure, Verdict.HELPED, NOW)
    assert (ideas.record(unsure).verdict, ideas.record(unsure).given_by) == (Verdict.HELPED, "owner")
    with pytest.raises(NotAllowed):
        ideas.owner_verdict(unsure, Verdict.WORSE, NOW)
    assert count(conn, "idea_verdicts") == 3


def test_an_idea_for_later_comes_back_after_30_days(ideas):
    number = opened(ideas)
    idea = ideas.decide(number, IdeaDecision.LATER, NOW)
    assert (idea.status, idea.hidden_until) == (IdeaStatus.LATER, TODAY + timedelta(days=30))
    assert ideas.wake(TODAY + timedelta(days=29)) == 0
    assert ideas.wake(TODAY + timedelta(days=30)) == 1
    assert (ideas.get(number).status, ideas.get(number).hidden_until) == (IdeaStatus.OPEN, None)


def test_an_old_form_changes_nothing(ideas, conn):
    """Each form says which state it was drawn from."""
    number = opened(ideas)
    ideas.decide(number, IdeaDecision.YES, NOW, shown=IdeaStatus.OPEN)
    with pytest.raises(NotAllowed):
        ideas.decide(number, IdeaDecision.NO, NOW, IdeaReject.BAD_IDEA, shown=IdeaStatus.OPEN)
    talked = opened(ideas)
    ideas.decide(talked, IdeaDecision.TALK, NOW, shown=IdeaStatus.OPEN)
    with pytest.raises(NotAllowed):
        ideas.decide(talked, IdeaDecision.YES, NOW, shown=IdeaStatus.OPEN)
    assert (ideas.get(number).status, ideas.get(talked).status) == (IdeaStatus.BUILDING, IdeaStatus.TALKING)
    assert count(conn, "idea_decisions") == 2


def test_an_old_form_does_not_move_a_stage_back(ideas):
    number = opened(ideas)
    ideas.decide(number, IdeaDecision.TALK, NOW)
    ideas.set_stage(number, Stage.REQUIREMENTS, shown=Stage.TALK)
    with pytest.raises(NotAllowed):
        ideas.set_stage(number, Stage.WORTH, shown=Stage.TALK)
    assert ideas.get(number).stage == Stage.REQUIREMENTS


def test_line_breaks_of_a_browser_count_once(ideas):
    idea = ideas.create("demo-shop", "x\r\n" * 900 + "y" * 200, NOW)
    assert len(idea.words) == 2000 and "\r" not in idea.words


def test_publishing_never_lowers_the_risk_or_the_size_of_a_draft_that_landed_meanwhile(ideas):
    number = waiting(ideas)
    ideas.save_draft(number, replace(LARGE, risk=Risk.HIGH))  # by another process, after the form was read
    card = ideas.publish(number, DRAFT).draft
    assert (card.risk, card.size) == (Risk.HIGH, Size.LARGE)


def test_publishing_may_raise_the_risk_and_the_size(ideas):
    number = waiting(ideas)
    ideas.save_draft(number, DRAFT)
    card = ideas.publish(number, replace(LARGE, risk=Risk.MEDIUM)).draft
    assert (card.risk, card.size) == (Risk.MEDIUM, Size.LARGE)


@pytest.mark.parametrize("draft", ["{", "[]", "{}", '{"expected": null, "change": "unheard_of"}'])
def test_one_unreadable_idea_does_not_take_the_list_with_it(ideas, conn, caplog, draft):
    broken, sound = waiting(ideas, "A secret wish."), waiting(ideas)
    conn.execute("UPDATE ideas SET draft = ? WHERE id = ?", (draft, broken))
    assert [idea.id for idea in ideas.list()] == [sound]
    assert str(broken) in caplog.text and "secret" not in caplog.text
    with pytest.raises(IdeaUnreadable):
        ideas.get(broken)
