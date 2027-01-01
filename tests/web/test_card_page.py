"""The page of a card: its plain title, its way, its story and the decision beside it."""

import re
from dataclasses import replace
from datetime import UTC, date, timedelta

import pytest
from change_helpers import change
from fake_cards import needs_data_draft
from projects_helpers import Screen, settings
from web_helpers import Panel

from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import Material, ReleaseStep
from kazimiesh.core.contracts import CardRecord, CardResult
from kazimiesh.core.types import CardStatus, Decision, RejectReason, Verdict
from kazimiesh.web.config import WebConfig
from kazimiesh.web.place import place_of
from kazimiesh.web.texts import LANGUAGES, text

B = "b" * 40


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


def way(page):
    """The present step of the path with its tone, as (classes, words)."""
    found = re.search(r'<li class="(now[^"]*)" aria-current="step"><span>([^<]*)', page)
    return found.groups() if found else None


def post(screen, path, language="en", **fields):
    csrf = re.search(r'name="csrf" value="([^"]+)"', screen.page("/history")).group(1)
    return screen.client.post(path, data={"csrf": csrf, **fields}, follow_redirects=True,
                              headers={"accept-language": language})


def release_form(page):
    start = page.index('action="/cards/3/release"')
    return page[start:page.index("</form>", start)]


# The head


def test_the_title_is_a_plain_sentence_and_the_code_stands_small_below(screen):
    card = screen.card(cause="The search has no guard. It breaks.")
    page = screen.page(f"/cards/{card.id}")
    assert "<h1>The search has no guard</h1>" in page
    assert "<title>The search has no guard" in page
    assert re.search(rf"<small[^>]*>Card {card.id} · demo-shop · search.query · internal_error</small>", page)


def test_the_title_is_plain_also_without_projects(panel):
    assert "<h1>An empty query is not handled before the search index is asked</h1>" in panel.client.get("/cards/1").text
    assert "<h1>thumbnail.make does the same work again and again</h1>" in panel.client.get("/cards/2").text


def test_the_way_back_names_the_project(screen):
    card = screen.card()
    assert '<p class="back"><a href="/projects/demo-shop">Demo shop</a></p>' in screen.page(f"/cards/{card.id}")


def test_rejecting_a_card_does_not_look_like_the_yes(screen):
    page = screen.page(f"/cards/{screen.card().id}")
    assert '<button class="stop" name="decision" value="no">' in page
    assert page.count('class="primary"') == 1 and '<button class="primary" name="decision" value="yes">' in page


# The way of the card


@pytest.mark.parametrize("status, expected", [
    (CardStatus.OPEN, ("now turn", "Your decision")),
    (CardStatus.LATER, ("now stopped", "Decision")),
    (CardStatus.REJECTED, ("now stopped", "Decision")),
    (CardStatus.IN_REPAIR, ("now", "Fix")),
    (CardStatus.MEASURING, ("now", "Measurement")),
    (CardStatus.CLOSED, None),
])
def test_the_path_follows_the_state_of_the_card(panel, status, expected):
    panel.cards.set_status(1, status)
    page = panel.client.get("/cards/1").text
    assert way(page) == expected
    assert '<ol class="path"' in page


def test_a_recorded_release_moves_the_card_to_the_release(panel):
    panel.cards.set_release(3, version="2.4.1")
    assert way(panel.client.get("/cards/3").text) == ("now", "Release")


class TestInTheWorkshop:
    """Where a card stands while the workshop and the release part have it."""

    @pytest.fixture
    def repaired(self, screen, tmp_path):
        app = screen.settings.apps[0]
        card = screen.card()
        screen.approve(card)
        store = SqliteChanges(screen.conn)

        class Repaired:
            pass

        found = Repaired()
        found.card, found.store, found.app, found.screen = card, store, app, screen
        found.save = lambda **values: store.save(
            change("b", card_id=card.id, **values), screen.clock(), Material(tmp_path, "diff --git a/x b/x\n+new\n", "Fine."))
        found.way = lambda: way(screen.page(f"/cards/{card.id}"))
        found.ran = lambda reason: screen.conn.execute(
            "INSERT INTO repairs (card_id, order_id, started_at, finished_at, reason, attempts) VALUES"
            " (?, 0, '2026-03-09T12:00:00Z', '2026-03-09T12:01:00Z', ?, 1)", (card.id, reason))
        return found

    def test_the_fix_is_being_written(self, repaired):
        assert repaired.way() == ("now", "Fix")

    def test_the_workshop_gave_up(self, repaired):
        repaired.ran("tests_fail")
        assert repaired.way() == ("now stopped", "Fix")

    def test_a_finished_change_is_the_turn_of_the_owner(self, repaired):
        repaired.ran("ready")
        repaired.save()
        assert repaired.way()[0] == "now turn" and repaired.way()[1].startswith("Release")
        page = repaired.screen.page(f"/cards/{repaired.card.id}")
        assert 'class="sheet turn"' in page
        assert re.search(rf'<a class="button primary" href="/cards/{repaired.card.id}/changes/{B}">Look and decide</a>', page)

    def test_a_change_that_did_not_pass(self, repaired):
        repaired.ran("tests_fail")
        repaired.save(tests_passed=False)
        assert repaired.way() == ("now stopped", "Fix")

    def test_a_no_to_the_change(self, repaired):
        repaired.ran("ready")
        repaired.save()
        repaired.store.reject("demo-shop", B, repaired.screen.clock())
        assert repaired.way() == ("now stopped", "Fix")

    def test_the_release_goes_on_or_stops(self, repaired):
        now = repaired.screen.clock()
        repaired.ran("ready")
        repaired.save()
        repaired.store.approve("demo-shop", B, now)
        assert repaired.way() == ("now", "Release")
        for step in (ReleaseStep.MERGING, ReleaseStep.DEPLOYED, ReleaseStep.HEALTHY, ReleaseStep.ROLLING_BACK):
            repaired.store.record_step("demo-shop", B, step, now)
            assert repaired.way() == ("now", "Release"), step
        for step in (ReleaseStep.FAILED, ReleaseStep.ROLLED_BACK):
            repaired.store.record_step("demo-shop", B, step, now)
            assert repaired.way() == ("now stopped", "Release"), step
        repaired.store.ask_again(repaired.card.id, now)
        assert repaired.way() == ("now", "Fix")


    def test_a_rollback_that_failed_is_not_shown_as_a_release_that_goes_on(self, repaired):
        now = repaired.screen.clock()
        repaired.ran("ready")
        repaired.save()
        repaired.store.approve("demo-shop", B, now)
        for step in (ReleaseStep.MERGING, ReleaseStep.DEPLOYED, ReleaseStep.HEALTHY):
            repaired.store.record_step("demo-shop", B, step, now)
        # The service writes the day of a healthy release on the card, and only a rollback that succeeds clears it.
        repaired.screen.conn.execute("UPDATE cards SET release_day = '2026-03-10' WHERE id = ?", (repaired.card.id,))
        assert repaired.way() == ("now", "Release")
        assert "The card moves on at night" in repaired.screen.page(f"/cards/{repaired.card.id}")
        for step in (ReleaseStep.ROLLING_BACK, ReleaseStep.FAILED):
            repaired.store.record_step("demo-shop", B, step, now)
        assert repaired.way() == ("now stopped", "Release")
        # Nothing may calm the owner here: this release is stopped and needs a person.
        page = repaired.screen.page(f"/cards/{repaired.card.id}")
        assert "The card moves on at night" not in page and '<p class="alert">The release stopped and needs you.' in page
        row = repaired.screen.page("/projects/demo-shop")
        assert "Stopped" in row and "The card moves on at night" not in row
        # A fix that made things worse closes the card, and the broken release is still there.
        repaired.screen.conn.execute("UPDATE cards SET status = 'closed' WHERE id = ?", (repaired.card.id,))
        for page in (f"/cards/{repaired.card.id}", "/projects/demo-shop"):
            assert re.search(r'class="tag bad"[^>]*>Stopped<', repaired.screen.page(page)), page

    def states(self, repaired):
        """What the card and its row in the list of the project say about it."""
        page = repaired.screen.page(f"/cards/{repaired.card.id}")
        tags = page[page.index('class="tags"'):]
        row = repaired.screen.page("/projects/demo-shop").split('class="rows"')[1]
        return [re.search(r'class="(tag(?: [^"]*)?)"[^>]*>([^<]*)<', part).groups() for part in (tags, row)]

    def test_the_card_and_the_list_name_the_state_that_the_path_shows(self, repaired):
        now = repaired.screen.clock()
        assert self.states(repaired) == [("tag run", "In repair")] * 2
        repaired.ran("ready")
        repaired.save()
        assert self.states(repaired) == [("tag turn", "A finished change waits for you")] * 2
        repaired.store.approve("demo-shop", B, now)
        assert self.states(repaired) == [("tag run", "Being released")] * 2
        for step in (ReleaseStep.MERGING, ReleaseStep.ROLLED_BACK):
            repaired.store.record_step("demo-shop", B, step, now)
        assert self.states(repaired) == [("tag bad", "Stopped")] * 2

    @pytest.mark.parametrize("case, words", [
        ("gave_up", "The workshop has no fix"), ("rejected", "rejected or taken back"),
        ("rolled_back", "rejected or taken back"), ("failed", "The release stopped"),
    ])
    def test_a_card_that_stopped_says_so_above_its_story(self, repaired, case, words):
        now, address = repaired.screen.clock(), f"/cards/{repaired.card.id}"
        assert 'class="alert"' not in repaired.screen.page(address)
        repaired.ran("tests_fail" if case == "gave_up" else "ready")
        if case != "gave_up":
            repaired.save()
        if case == "rejected":
            repaired.store.reject("demo-shop", B, now)
        elif case in ("rolled_back", "failed"):
            repaired.store.approve("demo-shop", B, now)
            repaired.store.record_step("demo-shop", B, ReleaseStep.MERGING, now)
            repaired.store.record_step("demo-shop", B, ReleaseStep(case), now)
        page = repaired.screen.page(address)
        told = re.search(r'<p class="alert">([^<]*)</p>', page)
        assert told and words in told.group(1) and told.start() < page.index('class="cols"')

    def test_with_releases_off_the_card_promises_no_release(self, repaired):
        repaired.ran("ready")
        repaired.save()  # the settings of this panel release nothing
        page = repaired.screen.page(f"/cards/{repaired.card.id}")
        assert "Releases are switched off" in page and "goes out only after your yes" not in page


AGAIN = "Write another fix"


@pytest.mark.parametrize("app_id, asks", [("demo-shop", True), ("my-app", False)])  # the second has no workshop
@pytest.mark.parametrize("case, words", [
    ("rejected", "rejected or taken back"), ("unfit", "The workshop has no fix"), ("outdated", "out of date"),
])
def test_what_the_card_says_about_a_stop_is_there_on_the_page(screen, tmp_path, app_id, asks, case, words):
    now, store, card = screen.clock(), SqliteChanges(screen.conn), screen.card(app_id)
    screen.approve(card)
    store.save(change("b", card_id=card.id, app_id=app_id, tests_passed=case != "unfit"), now,
               Material(tmp_path, "diff --git a/x b/x\n+new\n", "Fine."))
    screen.conn.execute(
        "INSERT INTO repairs (card_id, order_id, started_at, finished_at, reason, attempts) VALUES"
        " (?, 0, '2026-03-09T12:00:00Z', '2026-03-09T12:01:00Z', ?, 1)", (card.id, "tests_fail" if case == "unfit" else "ready"))
    if case == "rejected":
        store.reject(app_id, B, now)
    if case == "outdated":
        screen.conn.execute("INSERT INTO release_tries (change_id, code, last_order, tried_at)"
                            " SELECT id, 'stale', 0, '2026-03-09T12:02:00Z' FROM changes")
    page = screen.page(f"/cards/{card.id}")
    told = re.search(r'<p class="alert">([^<]*)</p>', page)
    if case == "outdated" and asks:
        assert told is None  # the workshop writes it again by itself
        return
    # Without the workshop nobody writes another fix, whatever happened to the last one.
    assert (words if asks else "has to be fixed by hand") in told.group(1)
    assert ("ask for a new fix" in told.group(1)) == (AGAIN in page) == asks
    if case == "unfit":
        assert text("en", "repair.tests_fail") in page[page.index('id="workshop"'):]
    if case == "outdated":
        assert "has to be fixed by hand" in screen.page() and "taken back" not in screen.page()


def test_yellow_is_only_for_what_waits_for_the_owner(panel):
    for status in CardStatus:
        panel.cards.set_status(1, status)
        page = panel.client.get("/cards/1").text
        content = page[page.index("<main"):page.index("</main>")]
        assert bool(re.search(r'class="[^"]*\bturn\b', content)) == (status == CardStatus.OPEN), status


def test_the_place_is_known_without_a_workshop(panel):
    from kazimiesh.web.panel import Panel as Shared
    from web_helpers import BASE, HASH

    shared = Shared(panel.cards, WebConfig(HASH, BASE), panel.clock)
    assert place_of(shared, panel.cards.get(1)) == ("decision", "turn", None)
    assert place_of(shared, panel.cards.get(3)) == ("fix", "run", None)


# The story


@pytest.mark.parametrize("language", LANGUAGES)
def test_the_story_answers_four_questions_in_order(panel, language):
    panel.client.headers["accept-language"] = language
    page = panel.client.get("/cards/1").text
    places = [page.index(f"<h2>{text(language, key)}</h2>")
              for key in ("card.evidence", "story.why", "story.fix", "story.proof")]
    assert places == sorted(places)
    assert places[-1] < page.index('id="decision"')  # on a phone it is read first, then decided


def test_a_card_that_needs_data_says_what_comes_of_it(panel):
    page = panel.client.get("/cards/2").text
    assert "<h2>What to record</h2>" in page and "<h2>What I propose</h2>" not in page
    assert "The next diagnosis looks for the cause" in page


def test_the_chart_shows_the_problem_of_the_card(screen):
    screen.fetched()
    card = screen.card()
    page = screen.page(f"/cards/{card.id}")
    start = page.index('class="chart-box"')
    chart = page[start:page.index("</svg>", start)]
    assert "chart-large" in chart and f"Card {card.id}" in chart and "Errors per day" in chart
    assert page.index("<h2>What we see</h2>") < page.index('class="chart-box"') < page.index("<h2>Why it happens</h2>")


def test_the_chart_of_an_old_card_still_reaches_the_days_before_it(screen):
    card = screen.card()
    screen.clock.now += timedelta(days=60)
    screen.sign_in()
    page = screen.page(f"/cards/{card.id}")
    first = re.search(r'<text class="axis-label"[^>]*text-anchor="start">([0-9-]+)<', page).group(1)
    assert date.fromisoformat(first) < card.created_at.astimezone(UTC).date() - timedelta(days=7)


def test_the_history_tells_only_of_this_card_and_has_no_link_to_itself(screen):
    card, other = screen.card(), screen.card(operation="cart.add")
    screen.cards.decide(card.id, Decision.NO, screen.clock(), RejectReason.NOT_WORTH_IT)
    page = screen.page(f"/cards/{card.id}")
    history = page[page.index('id="history"'):page.index("</section>", page.index('id="history"'))]
    assert f"New card {card.id}" in history and f"Card {card.id} rejected by you" in history
    assert f"card {other.id}" not in history.lower() and "<a " not in history


def test_without_projects_there_is_no_chart_and_no_history(panel):
    page = panel.client.get("/cards/1").text
    assert "chart-box" not in page and 'id="history"' not in page


def test_the_result_stands_with_the_promise(panel):
    panel.cards.set_status(1, CardStatus.CLOSED)
    panel.cards.records[1] = CardRecord(None, None, date(2026, 1, 20), CardResult(
        Verdict.WORSE, 0.075, 0.1, 1000, 900, date(2026, 2, 2), date(2026, 2, 20)))
    page = panel.client.get("/cards/1").text
    assert '<span class="tag bad">Worse</span>' in page
    assert page.index("<h2>How you will know it helped</h2>") < page.index("Failed calls: 7.5% before, 10% after.")


# The decision


def test_the_buttons_say_what_they_do(panel):
    assert "Yes, fix it" in panel.client.get("/cards/1").text
    assert "Yes, record it" in panel.client.get("/cards/2").text


def test_a_no_without_a_reason_keeps_the_note(panel):
    answer = panel.post("/cards/1/decision", decision="no", note="Only <b>once</b> a year")
    page = answer.text
    assert str(answer.url).endswith("/cards/1#decision")
    assert page.count("Choose a reason for No") == 1  # beside the form, not at the top as well
    assert re.search(r"<details[^>]* open", page)
    assert "Only &lt;b&gt;once&lt;/b&gt; a year</textarea>" in page
    assert "a year" not in panel.client.get("/cards/1").text  # said once


def test_a_note_that_is_too_long_is_given_back(panel):
    page = panel.post("/cards/1/decision", decision="no", reason="not_worth_it", note="x" * 501).text
    assert "x" * 501 in page and re.search(r'value="not_worth_it" required checked', page)
    page = panel.post("/cards/1/cause", rating="no", note="y" * 501).text
    assert "y" * 501 in page and "too long" in page


# The release


def test_the_owner_chooses_a_version_or_a_day(panel):
    form = release_form(panel.client.get("/cards/3").text)
    assert re.search(r'type="radio" name="by" value="version" checked', form)
    assert re.search(r'type="radio" name="by" value="day"(?! checked)', form)
    assert "<legend>" in form


def test_the_browser_does_not_block_the_form_over_the_field_it_hides(panel):
    page = panel.client.get("/cards/3").text
    assert re.search(r'<form[^>]*action="/cards/3/release"[^>]* novalidate', page)


@pytest.mark.parametrize("path, fields, name", [
    ("/cards/1/decision", {"decision": "no"}, "decision"),
    ("/cards/1/cause", {"rating": "no", "note": "x" * 501}, "cause"),
])
def test_a_refusal_is_tied_to_its_field(panel, path, fields, name):
    page = panel.post(path, **fields).text
    assert f'id="{name}-error"' in page and f'aria-describedby="{name}-error"' in page
    assert "aria-describedby" not in panel.client.get("/cards/1").text


def test_the_choice_begins_with_what_the_settings_say(tmp_path):
    known = settings()
    screen = Screen(tmp_path, replace(known, apps=(replace(known.apps[0], release_by="date"), *known.apps[1:]))).sign_in()
    card = screen.card()
    screen.approve(card)
    assert re.search(r'name="by" value="day" checked', screen.page(f"/cards/{card.id}"))


@pytest.mark.parametrize("by, saved", [("version", (3, "2.4.1", None)), ("day", (3, None, date(2026, 3, 9)))])
def test_only_the_chosen_field_counts(panel, by, saved):
    answer = panel.post("/cards/3/release", by=by, version="2.4.1", day="2026-03-09")
    assert "Saved the release" in answer.text
    assert panel.cards.releases == [saved]


@pytest.mark.parametrize("fields, message", [
    ({"by": "version", "version": "", "day": "2026-03-09"}, "Write the version"),
    ({"by": "day", "version": "2.4.1", "day": ""}, "Choose the day"),
    ({"by": "day", "version": "2.4.1", "day": "2026-03-11"}, "cannot be in the future"),
    ({"by": "day", "version": "", "day": "2025-01-01"}, "more than 92 days ago"),
    ({"by": "version", "version": "v" * 101, "day": ""}, "too long"),
    ({"by": "other", "version": "2.4.1", "day": ""}, "not understood"),
])
def test_a_refused_release_keeps_what_was_written(panel, fields, message):
    answer = panel.post("/cards/3/release", **fields)
    form = release_form(answer.text)
    assert str(answer.url).endswith("/cards/3#release") and answer.text.count(message) == 1
    assert message in form and 'role="alert"' in form
    assert f'name="version" value="{fields["version"]}"' in form
    assert f'name="day" value="{fields["day"]}"' in form
    if fields["by"] != "other":
        assert re.search(rf'name="by" value="{fields["by"]}" checked', form)
    assert panel.cards.releases == []


def test_a_refused_change_of_a_saved_release_stays_open(panel):
    panel.cards.set_release(3, version="2.4.1")
    assert not re.search(r"<details[^>]* open", panel.client.get("/cards/3").text)
    page = panel.post("/cards/3/release", by="day", version="", day="").text
    assert re.search(r"<details[^>]* open", page)


def test_what_was_written_for_one_card_is_not_shown_on_another(panel):
    csrf = panel.csrf()
    panel.cards.decide(1, Decision.YES, panel.clock())
    panel.client.post("/cards/3/release", data={"csrf": csrf, "by": "day", "version": "9.9.9", "day": ""})
    page = panel.client.get("/cards/1").text
    assert "9.9.9" not in page and "Choose the day" in page  # the message itself is not lost


def test_what_was_written_is_only_text(panel):
    attack = '"><script>x</script>'
    page = panel.post("/cards/3/release", by="day", version=attack, day=attack).text
    assert "<script" not in page and "&lt;script&gt;" in page


# Every state


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_state_renders_with_projects(screen, language):
    screen.fetched()
    cards = [screen.card(), screen.card(operation="cart.add")]
    problem = screen.problem(state="has_card", operation="thumbnail.make")
    cards.append(screen.cards.create("demo-shop", needs_data_draft(problem), screen.clock()))
    for status in CardStatus:
        for card in cards:
            screen.conn.execute("UPDATE cards SET status = ? WHERE id = ?", (status, card.id))
            page = screen.page(f"/cards/{card.id}", language)
            assert text(language, f"status.{status}") in page
            assert not re.search(r"<script|\sstyle=", page)
            numbers = re.findall(r'\sid="([^"]+)"', page)
            assert len(numbers) == len(set(numbers)), "an id repeats"


def test_the_demo_mark_and_the_fake_panel_still_work():
    panel = Panel(demo=True)
    panel.sign_in()
    assert "Demo:" in panel.client.get("/cards/1").text
