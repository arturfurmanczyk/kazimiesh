import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from kazimiesh.core.db import connect, utc_text
from kazimiesh.core.export import parse_export
from kazimiesh.core.observations import Observation, ObservationKind
from kazimiesh.core.pauses import set_pause
from kazimiesh.core.profiles import with_profiles
from kazimiesh.core.settings import load_settings
from kazimiesh.core.types import Confidence, Risk, Verdict
from kazimiesh.diagnosis.model import ModelError, Reply, ToolCall, Usage
from kazimiesh.demo.world import calls, export
from kazimiesh.growth.jobs import MOST_TRIES, draft_next, measure_ideas, next_idea
from kazimiesh.growth.observations import SqliteObservations
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import (
    ChangeKind, Expected, IdeaDecision, IdeaDraft, IdeaStatus, Measure, MeasureKind, Size,
)
from kazimiesh.signals.store import SqliteSignals

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
TODAY = NOW.date()

BASE = load_settings("""\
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
PROFILE = """\
name: Demo shop
goal: More visitors finish an order.
paths:
  buy: {app: demo-shop, steps: [product, order]}
actions: {demo-shop: [add-to-cart]}
metrics:
  load-time: {app: demo-shop, better: lower}
"""

SHARE = Measure(MeasureKind.STEP_SHARE, "buy", "product", "order")
PRESSES = Measure(MeasureKind.ACTION_USE, "add-to-cart")
LOAD = Measure(MeasureKind.METRIC, "load-time")

ANSWER = {
    "seen": "Most people leave.", "proposal": "Show three examples.", "serves": "More finished orders.",
    "alternative": "Ask five people first.", "change": "layout", "larger": False, "files": [], "risk": "low",
    "confidence": "low", "why_unsure": "Nobody was asked.", "measure": "step_share:buy:product:order",
    "operation": "", "target": 0.5,
}


class Script:
    """A scripted model: gives its turns in order and repeats the last one."""

    name = "claude-sonnet-5-6"

    def __init__(self, *turns):
        self.turns, self.requests = list(turns or [ANSWER]), []
        self.before = lambda: None

    def turn(self, request):
        self.requests.append(request)
        self.before()
        turn = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]
        if isinstance(turn, BaseException):
            raise turn
        if turn == "reads":
            call = ToolCall("t", "list_files", {"folder": ""})
        else:
            call = ToolCall("t", "write_idea", turn)
        content = [{"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}]
        return Reply(content, (call,), "tool_use", Usage(1000, 100))


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "cart.py").write_text("def add():\n    pass\n", encoding="utf-8")
    base = replace(BASE, apps=(replace(BASE.apps[0], code_path=str(tmp_path / "code")), BASE.apps[1]))
    return with_profiles(base, {"demo": PROFILE})


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "kazimiesh.db")
    yield connection
    connection.close()


@pytest.fixture
def ideas(conn, settings):
    return SqliteIdeas(conn, settings)


def waiting(ideas, words="Show three examples.", app_id="demo-shop"):
    return ideas.create(app_id, words, NOW - timedelta(days=1)).id


def card(expected, **more):
    values = dict(
        seen="Seen.", proposal="Show examples.", serves="More orders.", alternative="Do nothing.",
        change=ChangeKind.LAYOUT, size=Size.MEDIUM, risk=Risk.LOW, confidence=Confidence.LOW, why_unsure="",
        expected=expected, language="en",
    )
    return IdeaDraft(**{**values, **more})


def building(ideas, expected, released_days_ago=None, app_id="demo-shop"):
    number = ideas.create(app_id, "Show three examples.", NOW - timedelta(days=100)).id
    ideas.publish(number, card(expected))
    ideas.decide(number, IdeaDecision.YES, NOW - timedelta(days=99))
    if released_days_ago is not None:
        ideas.set_release(number, day=TODAY - timedelta(days=released_days_ago))
    return number


def observed(conn, first, last, rows_of, app_id="demo-shop"):
    """What the application counted on each day from `first` to `last` days ago."""
    days = [TODAY - timedelta(days=ago) for ago in range(first, last - 1, -1)]
    SqliteObservations(conn).save(app_id, "app", days[0], days[-1], [row for day in days for row in rows_of(day)])


def steps(of_whole, of_part):
    def rows(day):
        return [Observation(ObservationKind.STEP_COUNT, day, "buy", step=step, device="phone", count=count)
                for step, count in (("product", of_whole), ("order", of_part)) if count]
    return rows


def presses(count):
    def rows(day):
        return [Observation(ObservationKind.ACTION_COUNT, day, "add-to-cart", device="phone", count=count,
                            succeeded=count)] if count else []
    return rows


def spend(conn, usd, *, idea_id=None, app_id="demo-shop"):
    conn.execute(
        "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at, idea_id)"
        " VALUES (?, 'claude-sonnet-5-6', 1, 1, ?, ?, ?)",
        (app_id, int(Decimal(usd) * 1_000_000), utc_text(NOW), idea_id))


def count(conn, query):
    return conn.execute(query).fetchone()[0]


# The draft.

def test_a_new_idea_is_due_and_a_drafted_one_is_not(conn, settings, ideas):
    number = waiting(ideas)
    assert next_idea(conn, settings, NOW).id == number
    assert draft_next(settings, conn, Script(), Clock()) == number
    assert ideas.get(number).status == IdeaStatus.DRAFT
    assert next_idea(conn, settings, NOW) is None
    assert draft_next(settings, conn, Script(), Clock()) is None


def test_the_card_gets_the_numbers_of_the_last_28_days_with_data(conn, settings, ideas):
    observed(conn, 60, 31, steps(10, 1))
    observed(conn, 28, 1, steps(10, 3))
    number = waiting(ideas)
    draft_next(settings, conn, Script(), Clock())
    assert ideas.get(number).draft.seen.startswith("Measured: 84 of 280")


def test_the_cost_of_a_draft_is_booked_on_the_idea(conn, settings, ideas):
    number = waiting(ideas)
    draft_next(settings, conn, Script(), Clock())
    assert count(conn, f"SELECT count(*) FROM model_calls WHERE idea_id = {number}") == 1
    assert count(conn, "SELECT count(*) FROM runs") == 0  # not a job with a slot


def test_a_part_without_code_is_drafted_without_a_reader(conn, settings, ideas):
    waiting(ideas, app_id="demo-site")
    model = Script({**ANSWER, "measure": "none", "target": 0})
    draft_next(settings, conn, model, Clock())
    assert [tool["name"] for tool in model.requests[0].tools] == ["write_idea"]


def test_a_part_with_code_is_read(conn, settings, ideas):
    waiting(ideas)
    model = Script()
    draft_next(settings, conn, model, Clock())
    assert "read_file" in [tool["name"] for tool in model.requests[0].tools]


def test_a_failed_try_is_repeated_after_an_hour(conn, settings, ideas):
    number = waiting(ideas)
    assert draft_next(settings, conn, Script(ModelError("model_unavailable")), Clock()) == number
    assert (ideas.get(number).tries, ideas.get(number).failure) == (1, "model_unavailable")
    assert next_idea(conn, settings, NOW + timedelta(minutes=59)) is None
    assert next_idea(conn, settings, NOW + timedelta(hours=1)).id == number


def test_after_three_failures_an_idea_rests_until_the_owner_asks(conn, settings, ideas):
    number = waiting(ideas)
    for hours in range(MOST_TRIES):
        draft_next(settings, conn, Script(RuntimeError()), Clock(NOW + timedelta(hours=hours)))
    assert (ideas.get(number).tries, ideas.get(number).failure) == (MOST_TRIES, "failed")
    assert next_idea(conn, settings, NOW + timedelta(days=3)) is None
    ideas.try_again(number)
    assert next_idea(conn, settings, NOW).id == number


@pytest.mark.parametrize("spent, idea_id, reason", [
    ("3", 99, "growth_budget_reached"), ("10", None, "budget_reached"),
])
def test_a_spent_limit_waits_for_the_next_month_and_counts_no_try(conn, settings, ideas, spent, idea_id, reason):
    spend(conn, spent, idea_id=idea_id)
    number = waiting(ideas)
    model = Script()
    draft_next(settings, conn, model, Clock())
    assert model.requests == []
    assert (ideas.get(number).tries, ideas.get(number).failure) == (0, reason)
    assert next_idea(conn, settings, NOW + timedelta(days=20)) is None
    assert next_idea(conn, settings, datetime(2026, 4, 1, 0, 30, tzinfo=UTC)).id == number


def test_a_limit_reached_in_the_middle_of_a_draft_keeps_the_try_that_was_paid_for(conn, settings, ideas):
    number = waiting(ideas)
    model = Script("reads")
    model.before = lambda: spend(conn, "3", idea_id=99)  # another draft used the rest meanwhile
    draft_next(settings, conn, model, Clock())
    assert len(model.requests) == 1
    assert (ideas.get(number).tries, ideas.get(number).failure) == (1, "growth_budget_reached")


def test_a_draft_that_never_fits_its_limit_is_paid_for_three_times_and_no_more(conn, settings, ideas):
    number, younger = waiting(ideas), waiting(ideas, "Show a search tip.")
    for month in (3, 4, 5):
        now = datetime(2026, month, 10, 12, tzinfo=UTC)
        model = Script("reads")
        model.before = lambda now=now: conn.execute(
            "INSERT INTO model_calls (app_id, model, input_tokens, output_tokens, cost_microusd, called_at, idea_id)"
            " VALUES ('demo-shop', 'claude-sonnet-5-6', 1, 1, 3000000, ?, 99)", (utc_text(now),))
        assert draft_next(settings, conn, model, Clock(now)) == number
    assert ideas.get(number).tries == MOST_TRIES
    assert next_idea(conn, settings, datetime(2026, 6, 10, tzinfo=UTC)).id == younger


def test_code_that_is_not_here_yet_costs_no_try(conn, settings, ideas, tmp_path):
    away = replace(settings.apps[0], code_path=str(tmp_path / "not-downloaded"), code_remote="git@git.invalid:demo.git")
    settings = replace(settings, apps=(away, settings.apps[1]))
    number, model = waiting(ideas), Script()
    assert draft_next(settings, conn, model, Clock()) == number
    assert model.requests == []
    assert (ideas.get(number).tries, ideas.get(number).failure) == (0, "code_missing")
    assert next_idea(conn, settings, NOW + timedelta(minutes=59)) is None


@pytest.mark.parametrize("meanwhile", ["published", "no_database"])
def test_a_try_that_cannot_be_written_down_calls_nothing_and_books_nothing(
    conn, settings, ideas, monkeypatch, meanwhile,
):
    number = waiting(ideas)
    own = card(None, proposal="Written by the owner.")
    real = SqliteIdeas.start_try

    def start_try(self, idea_id, now):
        if meanwhile == "no_database":
            raise sqlite3.OperationalError("database is locked")
        ideas.publish(number, own)
        return real(self, idea_id, now)

    monkeypatch.setattr(SqliteIdeas, "start_try", start_try)
    model = Script()
    assert draft_next(settings, conn, model, Clock()) == number
    assert model.requests == []
    assert count(conn, "SELECT count(*) FROM model_calls") == 0
    assert count(conn, "SELECT count(*) FROM reservations") == 0
    idea = ideas.get(number)
    if meanwhile == "published":
        assert (idea.status, idea.draft) == (IdeaStatus.OPEN, own)
    else:
        assert (idea.status, idea.tries, idea.failure) == (IdeaStatus.WAITING, 0, "not_started")


def test_a_process_killed_while_drafting_counts_as_a_try(conn, settings, ideas):
    number = waiting(ideas)
    with pytest.raises(SystemExit):
        draft_next(settings, conn, Script(SystemExit()), Clock())
    assert ideas.get(number).tries == 1
    assert next_idea(conn, settings, NOW) is None  # not at once again


@pytest.mark.parametrize("turn", [ANSWER, ModelError("model_unavailable")])
@pytest.mark.parametrize("done, status", [("publish", IdeaStatus.OPEN), ("reject", IdeaStatus.REJECTED)])
def test_what_the_owner_did_while_the_model_wrote_stays(conn, settings, ideas, turn, done, status):
    number = waiting(ideas)
    model = Script(turn)
    own = card(None, proposal="Written by the owner.")
    model.before = (lambda: ideas.publish(number, own)) if done == "publish" else (
        # A waiting idea has no button for "no" yet; the store's table of moves allows it all the same.
        lambda: conn.execute("UPDATE ideas SET status = 'rejected' WHERE id = ?", (number,)))
    assert draft_next(settings, conn, model, Clock()) == number
    assert ideas.get(number).status == status
    assert ideas.get(number).draft == (own if done == "publish" else None)


def test_an_idea_of_a_paused_part_waits(conn, settings, ideas):
    waiting(ideas)
    set_pause(conn, "demo-shop", True, "owner", NOW)
    assert next_idea(conn, settings, NOW) is None


def test_an_idea_of_a_part_that_left_the_settings_waits(conn, settings, ideas):
    waiting(ideas)
    assert next_idea(conn, replace(settings, apps=settings.apps[1:]), NOW) is None


def test_no_text_of_the_idea_reaches_the_log(conn, settings, ideas, caplog):
    caplog.set_level("DEBUG")
    waiting(ideas, "A secret wish.")
    draft_next(settings, conn, Script(RuntimeError("A secret wish.")), Clock())
    assert "secret" not in caplog.text


# The measure.

def test_nothing_happens_without_a_release_or_before_the_days_are_over(conn, settings, ideas):
    built, early = building(ideas, Expected(SHARE, 0.5)), building(ideas, Expected(SHARE, 0.5), 28)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []
    assert ideas.get(built).status == IdeaStatus.BUILDING
    assert ideas.get(early).status == IdeaStatus.MEASURING


def test_a_share_that_reached_its_target_helped(conn, settings, ideas):
    number = building(ideas, Expected(SHARE, 0.5), 29)
    observed(conn, 57, 30, steps(10, 2))
    observed(conn, 28, 1, steps(10, 6))
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == [number]
    record = ideas.record(number)
    assert (record.verdict, record.given_by, record.before, record.after) == (Verdict.HELPED, "measured", 0.2, 0.6)
    days = conn.execute("SELECT first_day, last_day FROM idea_verdicts").fetchone()
    assert tuple(days) == ("2026-02-10", "2026-03-09")  # neither the release day nor today


def test_the_day_of_the_release_and_days_not_heard_of_are_left_out(conn, settings, ideas):
    number = building(ideas, Expected(PRESSES, 5), 40)
    observed(conn, 68, 41, presses(0))
    observed(conn, 40, 40, presses(1000))  # the day of the release
    observed(conn, 39, 30, presses(6))
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == [number]
    assert (ideas.record(number).verdict, ideas.record(number).after) == (Verdict.HELPED, 6.0)


def test_a_lower_metric_is_judged_by_the_profile(conn, settings, ideas):
    number = building(ideas, Expected(LOAD, 2), 29)
    metric = lambda value: lambda day: [Observation(ObservationKind.METRIC, day, "load-time", device="phone",  # noqa: E731
                                                    value=value)]
    observed(conn, 57, 30, metric(3.0))
    observed(conn, 28, 1, metric(1.5))
    measure_ideas(conn, settings, "demo-shop", TODAY)
    assert ideas.record(number).verdict == Verdict.HELPED


def test_an_idea_without_a_measure_asks_the_owner_after_28_days(conn, settings, ideas):
    number = building(ideas, None, 28)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []
    assert measure_ideas(conn, settings, "demo-shop", TODAY + timedelta(days=1)) == [number]
    assert ideas.record(number).verdict == Verdict.NOT_ENOUGH_DATA
    ideas.owner_verdict(number, Verdict.HELPED, NOW)


def test_a_release_named_by_its_version_starts_when_it_was_first_seen(conn, settings, ideas):
    number = building(ideas, Expected(SHARE, 0.5))
    ideas.set_release(number, version="2.0.0")
    measure_ideas(conn, settings, "demo-shop", TODAY)
    assert ideas.get(number).status == IdeaStatus.BUILDING
    text = export(TODAY - timedelta(days=5), 3, lambda day: calls(day, "search", 1), version="2.0.0")
    SqliteSignals(conn).save("demo-shop", parse_export(text), NOW - timedelta(days=5))
    measure_ideas(conn, settings, "demo-shop", TODAY)
    idea = ideas.get(number)
    assert (idea.status, idea.release_day) == (IdeaStatus.MEASURING, TODAY - timedelta(days=5))


def refused_names(conn, first_ago, last_ago, app_id="demo-shop"):
    conn.execute(
        "INSERT INTO fetches (app_id, fetched_at, row_count, rejected, error, first_day, last_day,"
        " observations_refused) VALUES (?, ?, 0, '[]', NULL, ?, ?, ?)",
        (app_id, utc_text(NOW), (TODAY - timedelta(days=first_ago)).isoformat(),
         (TODAY - timedelta(days=last_ago)).isoformat(), json.dumps({"unknown_name": 3})))


@pytest.mark.parametrize("expected, rows_before, rows_after", [
    (Expected(PRESSES, 5), presses(0), presses(0)),  # renamed: reads as never used
    (Expected(PRESSES, 50), presses(9), presses(1)),  # partly renamed: reads as worse
    (Expected(SHARE, 0.5), steps(100, 40), steps(100, 0)),
])
def test_a_use_is_not_called_unused_or_worse_while_names_are_refused(
    conn, settings, ideas, expected, rows_before, rows_after,
):
    number = building(ideas, expected, 61)
    observed(conn, 88, 62, rows_before)
    observed(conn, 60, 1, rows_after)
    refused_names(conn, 35, 1)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == [number]
    assert ideas.record(number).verdict == Verdict.NOT_ENOUGH_DATA


def test_with_names_refused_the_verdict_waits_until_the_last_day(conn, settings, ideas):
    number = building(ideas, Expected(SHARE, 0.5), 29)
    observed(conn, 57, 30, steps(10, 4))
    observed(conn, 28, 1, steps(10, 1))
    refused_names(conn, 28, 1)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []
    assert ideas.get(number).status == IdeaStatus.MEASURING


def test_names_refused_before_the_measured_days_change_nothing(conn, settings, ideas):
    number = building(ideas, Expected(PRESSES, 5), 61)
    observed(conn, 88, 62, presses(0))
    observed(conn, 60, 1, presses(0))
    refused_names(conn, 92, 62)
    measure_ideas(conn, settings, "demo-shop", TODAY)
    assert ideas.record(number).verdict == Verdict.NO_CHANGE


def a_fetch(conn, first_ago, last_ago, refused=None, error=None):
    conn.execute(
        "INSERT INTO fetches (app_id, fetched_at, row_count, rejected, error, first_day, last_day,"
        " observations_refused) VALUES ('demo-shop', ?, 0, '[]', ?, ?, ?, ?)",
        (utc_text(NOW), error, (TODAY - timedelta(days=first_ago)).isoformat(),
         (TODAY - timedelta(days=last_ago)).isoformat(), None if refused is None else json.dumps(refused)))


@pytest.mark.parametrize("expected, rows_before, rows_after", [
    (Expected(PRESSES, 5), presses(0), presses(9)),  # the button was in the profile only after the release
    (Expected(SHARE, 0.5), steps(10, 1), steps(10, 6)),
])
def test_a_change_is_not_called_helpful_when_names_were_refused_before_it(
    conn, settings, ideas, expected, rows_before, rows_after,
):
    number = building(ideas, expected, 29)
    observed(conn, 57, 30, rows_before)
    observed(conn, 28, 1, rows_after)
    refused_names(conn, 57, 30)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []
    assert measure_ideas(conn, settings, "demo-shop", TODAY + timedelta(days=32)) == [number]
    assert ideas.record(number).verdict == Verdict.NOT_ENOUGH_DATA


def test_a_night_that_was_downloaded_again_no_longer_blocks_the_verdict(conn, settings, ideas):
    number = building(ideas, Expected(SHARE, 0.5), 29)
    observed(conn, 57, 30, steps(10, 4))
    observed(conn, 28, 1, steps(10, 1))
    a_fetch(conn, 57, 1, {"unknown_name": 3})
    a_fetch(conn, 57, 1)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == [number]
    assert ideas.record(number).verdict == Verdict.WORSE


@pytest.mark.parametrize("refused, error", [({"bad_value": 1}, None), (None, "timeout")])
def test_a_download_that_replaced_nothing_lifts_no_block(conn, settings, ideas, refused, error):
    building(ideas, Expected(SHARE, 0.5), 29)
    observed(conn, 57, 30, steps(10, 4))
    observed(conn, 28, 1, steps(10, 1))
    a_fetch(conn, 57, 1, {"unknown_name": 3})
    a_fetch(conn, 57, 1, refused, error)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []


def test_a_release_corrected_while_it_was_read_is_not_overwritten(conn, settings, ideas, monkeypatch):
    number = building(ideas, Expected(SHARE, 0.5), 29)
    corrected = TODAY - timedelta(days=3)
    real = SqliteIdeas.start_measuring

    def start_measuring(self, idea_id, day, **kwargs):
        ideas.set_release(idea_id, day=corrected)
        return real(self, idea_id, day, **kwargs)

    monkeypatch.setattr(SqliteIdeas, "start_measuring", start_measuring)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == []
    idea = ideas.get(number)
    assert (idea.status, idea.release_day) == (IdeaStatus.BUILDING, corrected)


def test_one_idea_that_cannot_be_measured_does_not_stop_the_others(conn, settings, ideas, monkeypatch):
    first, second = building(ideas, Expected(PRESSES, 5), 40), building(ideas, None, 40)
    monkeypatch.setattr("kazimiesh.growth.jobs.days_of", lambda *_: 1 / 0)
    assert measure_ideas(conn, settings, "demo-shop", TODAY) == [second]
    assert ideas.get(first).status == IdeaStatus.MEASURING
