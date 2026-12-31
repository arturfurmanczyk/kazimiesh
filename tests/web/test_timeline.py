"""The history of all applications, read from the tables that are already there."""

from datetime import date, timedelta, timezone

import pytest
from panel_data_helpers import (APP, OTHER, card, change, database, decision, diagnosis, fetch, insert, model_call,
                                order, problem, step, verdict)

from kazimiesh.web import timeline
from kazimiesh.web.timeline import Kind, Tone

WARSAW_WINTER = timezone(timedelta(hours=1))


@pytest.fixture
def conn(tmp_path):
    conn = database(tmp_path)
    yield conn
    conn.close()


def kinds(page):
    return [event.kind for event in page.events]


def test_an_empty_database_has_no_history(conn):
    page = timeline.read(conn)
    assert page.events == () and page.older is None


def test_every_source_becomes_an_event_newest_first(conn):
    fetch(conn, "2026-03-01T02:00:00Z")
    found = problem(conn)
    diagnosis_id = diagnosis(conn, problem_id=found)
    model_call(conn, diagnosis_id, 410_000)
    card_id = card(conn, found, status="in_repair", at="2026-03-02T06:05:00Z")
    conn.execute("UPDATE diagnoses SET card_id = ?", (card_id,))
    decision(conn, card_id, "2026-03-03T09:00:00Z", "yes")
    change_id = change(conn, card_id, "2026-03-03T10:00:00Z")
    order(conn, card_id, change_id, "approve", "2026-03-03T11:00:00Z")
    step(conn, change_id, "merging", "2026-03-03T12:00:00Z")
    step(conn, change_id, "healthy", "2026-03-03T13:00:00Z")
    verdict(conn, card_id, "2026-03-20T03:00:00Z")
    insert(conn, "app_pauses", app_id=APP, paused=1, changed_by="owner", changed_at="2026-03-21T03:00:00Z")
    insert(conn, "automation_switches", app_id=APP, switched_on=1, switched_by="owner", after_step=0,
           after_verdict=0, switched_at="2026-03-22T03:00:00Z")

    page = timeline.read(conn)

    assert kinds(page) == [Kind.AUTOMATION, Kind.PAUSE, Kind.VERDICT, Kind.RELEASE_STEP, Kind.RELEASE_STEP,
                           Kind.ORDER, Kind.CHANGE, Kind.DECISION, Kind.CARD, Kind.DIAGNOSIS, Kind.DATA]
    assert [event.at for event in page.events] == sorted((e.at for e in page.events), reverse=True)
    by_kind = {event.kind: event for event in page.events}
    assert by_kind[Kind.DIAGNOSIS].data == {"problems": 1, "cards": 1, "cost_usd": 0.41, "failure": None}
    assert by_kind[Kind.VERDICT].tone == Tone.GOOD
    assert by_kind[Kind.VERDICT].data["before"] == 14.0 and by_kind[Kind.VERDICT].data["after"] == 1.0
    assert by_kind[Kind.CARD].card_id == card_id and by_kind[Kind.CARD].app_id == APP
    assert by_kind[Kind.CHANGE].data["commit"] == "a" * 40
    assert by_kind[Kind.PAUSE].data == {"paused": True}
    assert by_kind[Kind.AUTOMATION].data == {"on": True, "by": "owner"}


def test_a_decision_keeps_its_reason_and_note(conn):
    card_id = card(conn, status="rejected")
    decision(conn, card_id, "2026-03-03T09:00:00Z", "no", reason="not_a_problem", note="It is fine.")
    event = timeline.read(conn).events[0]
    assert event.data == {"decision": "no", "reason": "not_a_problem", "note": "It is fine.",
                          "automatic": False}


def test_tones_say_what_needs_the_owner_and_what_went_wrong(conn):
    waiting = card(conn, status="open", at="2026-03-02T06:00:00Z")
    fetch(conn, "2026-03-03T02:00:00Z", error="timeout")
    repaired = card(conn, status="in_repair", at="2026-03-04T06:00:00Z")
    change_id = change(conn, repaired, "2026-03-05T06:00:00Z")
    failed = change(conn, card(conn, status="in_repair", at="2026-03-05T07:00:00Z"), "2026-03-06T06:00:00Z",
                    commit="c" * 40, tests_passed=0)
    events = {(e.kind, e.card_id): e for e in timeline.read(conn).events}
    assert events[Kind.CARD, waiting].tone == Tone.TURN
    assert events[Kind.CARD, repaired].tone == Tone.PLAIN
    assert events[Kind.DATA_FAILED, None].tone == Tone.BAD
    assert events[Kind.DATA_FAILED, None].data == {"code": "timeout"}
    assert events[Kind.CHANGE, repaired].tone == Tone.TURN
    assert [e.tone for e in events.values() if e.kind == Kind.CHANGE and e.card_id != repaired] == [Tone.BAD]
    assert change_id != failed


def test_a_change_that_has_an_answer_no_longer_asks(conn):
    card_id = card(conn, status="in_repair")
    change_id = change(conn, card_id, "2026-03-05T06:00:00Z")
    order(conn, card_id, change_id, "reject", "2026-03-05T07:00:00Z")
    found = [e for e in timeline.read(conn).events if e.kind == Kind.CHANGE]
    assert found[0].tone == Tone.RUN


def test_deploys_that_the_server_put_off_are_not_listed(conn):
    change_id = change(conn, card(conn, status="in_repair"), "2026-03-03T10:00:00Z")
    step(conn, change_id, "merging", "2026-03-03T11:00:00Z")
    step(conn, change_id, "merged", "2026-03-03T11:01:00Z")
    for minute in range(2, 40, 2):
        step(conn, change_id, "deployed", f"2026-03-03T11:{minute:02d}:00Z")
        step(conn, change_id, "merged", f"2026-03-03T11:{minute + 1:02d}:00Z")
    step(conn, change_id, "deployed", "2026-03-03T12:00:00Z")
    step(conn, change_id, "rolled_back", "2026-03-03T13:00:00Z")
    steps = [e.data["step"] for e in timeline.read(conn).events if e.kind == Kind.RELEASE_STEP]
    assert steps == ["rolled_back", "deployed", "merged", "merging"]


def test_a_release_recorded_by_hand_is_an_event_on_its_day(conn):
    card_id = card(conn, status="measuring", release_day="2026-03-08")
    event = timeline.read(conn, tz=WARSAW_WINTER).events[0]
    assert event.kind == Kind.RELEASE and event.card_id == card_id
    assert event.day == date(2026, 3, 8)
    assert event.data == {"version": None, "date_only": True}


def test_a_release_recognised_by_version_is_dated_by_the_first_download_of_it(conn):
    fetch(conn, "2026-03-07T02:00:00Z", version="1.1")
    fetch(conn, "2026-03-09T02:00:00Z", version="1.2")
    fetch(conn, "2026-03-10T02:00:00Z", version="1.2")
    card_id = card(conn, status="in_repair", release_version="1.2")
    events = [e for e in timeline.read(conn).events if e.kind == Kind.RELEASE]
    assert [(e.card_id, e.day, e.data) for e in events] == [
        (card_id, date(2026, 3, 9), {"version": "1.2", "date_only": False})]


def test_a_release_the_service_made_is_told_by_its_steps_only(conn):
    card_id = card(conn, status="measuring", release_day="2026-03-08")
    change_id = change(conn, card_id, "2026-03-08T10:00:00Z")
    step(conn, change_id, "healthy", "2026-03-08T11:00:00Z")
    assert Kind.RELEASE not in kinds(timeline.read(conn))


def test_a_week_that_failed_without_a_diagnosis_is_still_told(conn):
    insert(conn, "week_apps", slot="2026-03-02T06:00:00Z", app_id=APP, failure="model_unavailable")
    event = timeline.read(conn).events[0]
    assert event.kind == Kind.DIAGNOSIS and event.tone == Tone.BAD
    assert event.data == {"problems": 0, "cards": 0, "cost_usd": 0.0, "failure": "model_unavailable"}


def test_a_week_without_failure_and_without_work_says_nothing(conn):
    insert(conn, "week_apps", slot="2026-03-02T06:00:00Z", app_id=APP, failure=None)
    assert timeline.read(conn).events == ()


def test_the_downloads_of_one_day_are_one_event(conn):
    fetch(conn, "2026-03-01T02:00:00Z", app=APP, rows=3)
    fetch(conn, "2026-03-01T02:05:00Z", app=OTHER, rows=4, rejected="[2]")
    event, = timeline.read(conn).events
    assert event.data == {"apps": (APP, OTHER), "rows": 7, "rejected": 1}
    assert event.app_id is None and event.at.minute == 5


def test_quiet_nights_in_a_row_are_one_event_with_their_days(conn):
    for day in range(1, 7):
        fetch(conn, f"2026-03-{day:02d}T02:00:00Z")
    fetch(conn, "2026-03-07T02:00:00Z", error="timeout")
    fetch(conn, "2026-03-08T02:00:00Z")
    page = timeline.read(conn)
    assert kinds(page) == [Kind.DATA, Kind.DATA_FAILED, Kind.QUIET]
    quiet = page.events[-1]
    assert quiet.data == {"first": date(2026, 3, 1), "last": date(2026, 3, 6), "nights": 6}
    assert quiet.tone == Tone.PLAIN and quiet.day == date(2026, 3, 6)


def test_a_day_without_a_download_ends_a_quiet_run(conn):
    for day in (1, 2, 4, 5):
        fetch(conn, f"2026-03-{day:02d}T02:00:00Z")
    page = timeline.read(conn)
    assert [(e.data["first"].day, e.data["last"].day) for e in page.events] == [(4, 5), (1, 2)]


def test_a_day_with_rejected_rows_or_another_event_is_not_quiet(conn):
    fetch(conn, "2026-03-01T02:00:00Z")
    fetch(conn, "2026-03-02T02:00:00Z", rejected="[4]")
    fetch(conn, "2026-03-03T02:00:00Z")
    card(conn, at="2026-03-03T06:00:00Z")
    assert kinds(timeline.read(conn)) == [Kind.CARD, Kind.DATA, Kind.DATA, Kind.DATA]


def test_days_follow_the_time_zone(conn):
    fetch(conn, "2026-03-01T23:30:00Z", error="timeout")
    assert timeline.read(conn).events[0].day == date(2026, 3, 1)
    assert timeline.read(conn, tz=WARSAW_WINTER).events[0].day == date(2026, 3, 2)


def test_events_are_grouped_by_day(conn):
    fetch(conn, "2026-03-01T02:00:00Z", error="a")
    fetch(conn, "2026-03-02T02:00:00Z", error="b")
    fetch(conn, "2026-03-02T03:00:00Z", error="c")
    groups = timeline.by_day(timeline.read(conn).events)
    assert [(day.day, [e.data["code"] for e in events]) for day, events in groups] == [
        (2, ["c", "b"]), (1, ["a"])]


def test_one_application_can_be_chosen(conn):
    fetch(conn, "2026-03-01T02:00:00Z", app=APP, error="timeout")
    fetch(conn, "2026-03-02T02:00:00Z", app=OTHER, error="timeout")
    card(conn, app=OTHER)
    page = timeline.read(conn, app_id=APP)
    assert [e.app_id for e in page.events] == [APP]


def test_one_card_has_only_its_own_events(conn):
    fetch(conn, "2026-03-01T02:00:00Z")
    found = problem(conn)
    mine = card(conn, found, status="in_repair")
    diagnosis(conn, problem_id=found, card_id=mine)
    diagnosis(conn, problem_id=99)
    decision(conn, mine, "2026-03-03T09:00:00Z")
    other = card(conn, status="rejected")
    decision(conn, other, "2026-03-04T09:00:00Z", "no", reason="not_worth_it")
    page = timeline.read(conn, card_id=mine)
    assert kinds(page) == [Kind.DECISION, Kind.DIAGNOSIS, Kind.CARD]
    assert {e.card_id for e in page.events} == {mine}
    assert page.events[1].data["problems"] == 1


def test_pages_go_back_in_time_without_gaps_or_repeats(conn):
    for hour in range(24):
        fetch(conn, f"2026-03-01T{hour:02d}:00:00Z", error=f"e{hour}")
    seen, before, sizes = [], None, []
    while True:
        page = timeline.read(conn, limit=10, before=before)
        sizes.append(len(page.events))
        seen += [e.data["code"] for e in page.events]
        before = page.older
        if before is None:
            break
    assert sizes == [10, 10, 4]
    assert seen == [f"e{hour}" for hour in reversed(range(24))]


def test_events_of_the_same_second_are_not_lost_between_pages(conn):
    for _ in range(5):
        fetch(conn, "2026-03-01T02:00:00Z", error="x")
    first = timeline.read(conn, limit=3)
    second = timeline.read(conn, limit=3, before=first.older)
    assert len(first.events) == 3 and len(second.events) == 2 and second.older is None


def test_a_cursor_that_was_not_given_out_is_refused(conn):
    with pytest.raises(ValueError):
        timeline.read(conn, before="yesterday")


def test_the_history_of_the_demo_shop_reads_from_beginning_to_end(tmp_path):
    from datetime import UTC, datetime

    from kazimiesh.demo.run import build

    demo, _, _ = build(tmp_path, datetime(2026, 3, 10, 12, tzinfo=UTC))
    try:
        page = timeline.read(demo, limit=1000)
    finally:
        demo.close()
    found = set(kinds(page))
    assert {Kind.DATA, Kind.DIAGNOSIS, Kind.CARD, Kind.DECISION, Kind.CHANGE, Kind.ORDER, Kind.RELEASE_STEP,
            Kind.VERDICT} <= found
    assert page.older is None


def test_a_yes_given_by_the_rules_is_not_shown_as_the_owners(conn):
    mine = card(conn, status="in_repair")
    ruled = card(conn, status="in_repair")
    decision(conn, mine, "2026-03-03T09:00:00Z")
    decision(conn, ruled, "2026-03-03T10:00:00Z")
    insert(conn, "automatic_decisions", app_id=APP, card_id=ruled, result="passed", rules="{}",
           engine_version="1", decided_at="2026-03-03T10:00:01Z")
    found = {e.card_id: e.data["automatic"] for e in timeline.read(conn).events if e.kind == Kind.DECISION}
    assert found == {mine: False, ruled: True}


def test_an_outdated_change_no_longer_asks(conn):
    change_id = change(conn, card(conn, status="in_repair"), "2026-03-05T06:00:00Z")
    insert(conn, "release_tries", change_id=change_id, code="stale", last_order=0, tried_at="2026-03-05T07:00:00Z")
    assert [e.tone for e in timeline.read(conn).events if e.kind == Kind.CHANGE] == [Tone.RUN]


def test_a_second_release_by_hand_after_one_that_was_taken_back_is_told(conn):
    card_id = card(conn, status="measuring", release_day="2026-03-09")
    change_id = change(conn, card_id, "2026-03-05T10:00:00Z")
    step(conn, change_id, "healthy", "2026-03-05T11:00:00Z")
    step(conn, change_id, "rolled_back", "2026-03-06T11:00:00Z")
    assert [e.day for e in timeline.read(conn).events if e.kind == Kind.RELEASE] == [date(2026, 3, 9)]


def test_a_diagnosis_that_was_run_again_counts_its_problem_once(conn):
    found = problem(conn)
    mine = card(conn, found)
    diagnosis(conn, problem_id=found, ended=None, reason=None)
    diagnosis(conn, problem_id=found, card_id=mine)
    event = next(e for e in timeline.read(conn).events if e.kind == Kind.DIAGNOSIS)
    assert event.data["problems"] == 1 and event.data["cards"] == 1


def switch_on(conn, at, after_step=0, after_verdict=0):
    insert(conn, "automation_switches", app_id=APP, switched_on=1, switched_by="owner", after_step=after_step,
           after_verdict=after_verdict, switched_at=at)


def test_automation_that_switched_itself_off_is_in_the_history(conn):
    switch_on(conn, "2026-03-01T06:00:00Z")
    card_id = card(conn, status="in_repair")
    change_id = change(conn, card_id, "2026-03-02T10:00:00Z")
    step(conn, change_id, "failed", "2026-03-02T11:00:00Z")
    found = [e for e in timeline.read(conn).events if e.kind == Kind.AUTOMATION]
    assert [(e.data["on"], e.data["by"], e.card_id, e.tone) for e in found] == [
        (False, "failure", card_id, Tone.BAD), (True, "owner", None, Tone.PLAIN)]


def test_a_rollback_the_owner_asked_for_does_not_switch_automation_off(conn):
    switch_on(conn, "2026-03-01T06:00:00Z")
    card_id = card(conn, status="in_repair")
    change_id = change(conn, card_id, "2026-03-02T10:00:00Z")
    order(conn, card_id, change_id, "roll_back", "2026-03-02T11:00:00Z")
    step(conn, change_id, "rolled_back", "2026-03-02T12:00:00Z")
    assert len([e for e in timeline.read(conn).events if e.kind == Kind.AUTOMATION]) == 1


def test_a_release_that_made_things_worse_switches_automation_off_once(conn):
    switch_on(conn, "2026-03-01T06:00:00Z")
    card_id = card(conn, status="closed")
    change_id = change(conn, card_id, "2026-03-02T10:00:00Z")
    step(conn, change_id, "healthy", "2026-03-02T11:00:00Z")
    verdict(conn, card_id, "2026-03-20T03:00:00Z", result="worse")
    switch_on(conn, "2026-03-21T06:00:00Z", after_step=99, after_verdict=99)
    found = [e for e in timeline.read(conn).events if e.kind == Kind.AUTOMATION]
    assert [(e.data["on"], e.at.day) for e in found] == [(True, 21), (False, 20), (True, 1)]
