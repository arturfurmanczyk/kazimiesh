"""The whole loop on the demo shop, day by day."""

from datetime import timedelta

import pytest
from loop_helpers import START, URL, Calendar, Shop, search_fix

from kazimiesh import service
from kazimiesh.core.types import CardKind, CardStatus, Decision, Verdict
from kazimiesh.demo.model import ScriptedModel
from kazimiesh.nightly import night, week


class Messages:
    def __init__(self):
        self.sent = []

    def cards_waiting(self, count, panel_url):
        self.sent.append(("cards", count, panel_url))
        return True

    def releases_waiting(self, count, panel_url):
        self.sent.append(("releases", count, panel_url))
        return True


def approve_first_card(calendar):
    calendar.pass_days(1)
    (card,) = calendar.waiting()
    assert card.draft.kind == CardKind.FIX
    calendar.cards.decide(card.id, Decision.YES, calendar.at(9))
    order = calendar.cards.work_order(card.id)
    assert "Do not merge or release without the owner." in order
    return card


def release(calendar, card, change, by_version=False):
    """The owner releases something some days later and tells the panel."""
    calendar.pass_days(3)
    day = calendar.today
    if change is not None:
        calendar.shop.changes[day] = change
    if by_version:
        calendar.cards.set_release(card.id, version="1.5.0")
    else:
        calendar.cards.set_release(card.id, day=day)


def until_closed(calendar, card):
    calendar.pass_days(70, until=lambda: calendar.cards.get(card.id).status == CardStatus.CLOSED)
    assert calendar.cards.get(card.id).status == CardStatus.CLOSED
    return calendar.cards.record(card.id).result.verdict


@pytest.mark.parametrize("by_version", [False, True])
def test_a_real_fix_helps(tmp_path, by_version):
    messages = Messages()
    calendar = Calendar(tmp_path, notifier=messages)
    card = approve_first_card(calendar)
    release(calendar, card, (300, 0, "1.5.0"), by_version)
    assert until_closed(calendar, card) == Verdict.HELPED
    assert calendar.problem_state(card.draft.problem_id) == "solved"
    assert messages.sent == [("cards", 1, URL)]
    calendar.pass_days(60)
    assert calendar.waiting() == [] and calendar.verdicts() == ["helped"]


@pytest.mark.parametrize(
    "change",
    [
        None,  # nothing was released although the owner says so
        (300, 30, "1.5.0"),  # released, the errors stay
        (300, 24, "1.5.0"),  # a little better
        (300, 60, "1.5.0"),  # worse
        (0, 0, "1.5.0"),  # the application is switched off
        (30, 3, "1.5.0"),  # much less used, the same share of errors
    ],
    ids=["no release", "same", "little", "worse", "off", "less used"],
)
def test_without_a_real_fix_it_never_helped(tmp_path, change):
    calendar = Calendar(tmp_path)
    card = approve_first_card(calendar)
    release(calendar, card, change)
    assert until_closed(calendar, card) != Verdict.HELPED
    assert calendar.problem_state(card.draft.problem_id) != "solved"
    # The next card for the same problem, released again without a fix, does not help either.
    calendar.pass_days(30, until=lambda: bool(calendar.waiting()))
    for again in calendar.waiting():
        calendar.cards.decide(again.id, Decision.YES, calendar.at(9))
        release(calendar, again, None)
        until_closed(calendar, again)
    assert "helped" not in calendar.verdicts()


def test_errors_that_stopped_by_themselves_before_the_release_are_not_the_fix(tmp_path):
    calendar = Calendar(tmp_path)
    card = approve_first_card(calendar)
    calendar.shop.changes[calendar.today] = (300, 0, "1.4.0")
    calendar.pass_days(12)
    release(calendar, card, None)
    assert until_closed(calendar, card) != Verdict.HELPED


def test_an_approved_card_without_a_release_is_reminded_once(tmp_path):
    messages = Messages()
    calendar = Calendar(tmp_path, notifier=messages)
    card = approve_first_card(calendar)
    calendar.pass_days(70)
    assert messages.sent == [("cards", 1, URL), ("releases", 1, URL)]
    assert calendar.cards.get(card.id).status == CardStatus.IN_REPAIR


def test_a_release_dated_92_days_back_is_measured(tmp_path):
    day = START + timedelta(days=9)
    shop = Shop(changes={day: (300, 0, "1.5.0")})
    calendar = Calendar(tmp_path, shop=shop)
    calendar.pass_days((day - START).days + 92)
    (card,) = calendar.waiting()
    assert calendar.today - day == timedelta(days=92)
    calendar.cards.decide(card.id, Decision.YES, calendar.at(9))
    calendar.cards.set_release(card.id, day=day)
    assert until_closed(calendar, card) == Verdict.HELPED


class Cut(ScriptedModel):
    """Stops the process during its first call, as a restart would."""

    cut = True

    def turn(self, request):
        if self.cut:
            self.cut = False
            raise service.Interrupted(0)
        return super().turn(request)


def diagnose_at(calendar, moment):
    return week(calendar.settings, calendar.conn, calendar.model, moment)


def test_a_diagnosis_cut_off_by_a_restart_is_made_up(tmp_path):
    calendar = Calendar(tmp_path, model=Cut({"search.query": search_fix()}))
    night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30))
    with pytest.raises(service.Interrupted):
        diagnose_at(calendar, calendar.at(5, 0))
    assert diagnose_at(calendar, calendar.at(5, 2)).made == 1


def test_a_failed_diagnosis_rests_for_two_weekly_runs(tmp_path):
    calendar = Calendar(tmp_path, model=ScriptedModel({}))  # every diagnosis fails, and costs
    night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30))
    first = calendar.at(5, 0) + timedelta(seconds=5)
    calls = []
    for days in (0, 7, 14):
        diagnose_at(calendar, first + timedelta(days=days, seconds=-1 if days else 0))
        calls.append(calendar.conn.execute("SELECT count(*) FROM model_calls").fetchone()[0])
    # The run that failed and the next one pass without a card; the one after takes it again.
    assert calls[0] > 0 and calls[1] == calls[0] and calls[2] > calls[1]


class CutWhileTelling(Messages):
    cut = True

    def cards_waiting(self, count, panel_url):
        if self.cut:
            self.cut = False
            raise service.Interrupted(0)
        return super().cards_waiting(count, panel_url)


def test_the_message_about_new_cards_is_not_lost_with_an_interrupted_run(tmp_path):
    messages = CutWhileTelling()
    calendar = Calendar(tmp_path, notifier=messages)
    night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30))

    def again(minute):
        return week(calendar.settings, calendar.conn, calendar.model, calendar.at(5, minute),
                    notifier=messages, panel_url=URL)

    with pytest.raises(service.Interrupted):
        again(0)
    assert calendar.cards.open_count() == 1 and messages.sent == []
    assert again(2).made == 0 and messages.sent == [("cards", 1, URL)]
    again(4)
    assert messages.sent == [("cards", 1, URL)]  # told once


def test_the_night_compares_an_export_with_the_time_after_the_fetch(tmp_path):
    calendar = Calendar(tmp_path)
    started = calendar.at(2, 30) - timedelta(days=1, hours=2, minutes=30, seconds=10)
    report = night(calendar.settings, calendar.conn, calendar.fetch_of, started,
                   clock=lambda: calendar.at(0, 0))
    assert report.failed == ()


class Unsent(Messages):
    works = False

    def cards_waiting(self, count, panel_url):
        super().cards_waiting(count, panel_url)
        return self.works

    def releases_waiting(self, count, panel_url):
        super().releases_waiting(count, panel_url)
        return self.works


def test_a_message_that_was_not_sent_goes_with_the_next_night(tmp_path):
    messages = Unsent()
    calendar = Calendar(tmp_path, notifier=messages)

    def a_night():
        night(calendar.settings, calendar.conn, calendar.fetch_of, calendar.at(2, 30),
              notifier=messages, panel_url=URL)

    a_night()
    week(calendar.settings, calendar.conn, calendar.model, calendar.at(5, 0),
         notifier=messages, panel_url=URL)
    calendar.today += timedelta(days=1)
    messages.sent.clear()
    a_night()  # still cannot be sent
    messages.works = True
    a_night()
    a_night()
    assert messages.sent == [("cards", 1, URL)] * 2

    approve_first_card(calendar)
    calendar.today += timedelta(days=61)
    messages.works = False
    messages.sent.clear()
    a_night()
    messages.works = True
    a_night()
    a_night()
    assert [m for m in messages.sent if m[0] == "releases"] == [("releases", 1, URL)] * 2
