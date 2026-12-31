"""The home page lists the connected applications; each has a page of its own."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from projects_helpers import HOST, USER, Screen, settings, when

from kazimiesh.core.settings import AppSettings


@pytest.fixture
def screen(tmp_path):
    screen = Screen(tmp_path).sign_in()
    yield screen
    screen.conn.close()


@pytest.mark.parametrize("path", ["/", "/projects/demo-shop"])
def test_only_the_signed_in_owner_sees_the_projects(tmp_path, path):
    answer = Screen(tmp_path).client.get(path)
    assert answer.status_code == 303 and answer.headers["location"].startswith("/login")


def test_signing_in_returns_to_the_project(tmp_path):
    screen = Screen(tmp_path)
    assert screen.client.get("/projects/my-app").headers["location"] == "/login?next=/projects/my-app"


def test_the_home_page_lists_every_application_of_the_settings(screen):
    page = screen.page()
    for app_id, name in (("demo-shop", "Demo shop"), ("my-app", "My app"), ("new-app", "New app")):
        assert name in screen.part(page, app_id)
        assert f'href="/projects/{app_id}"' in screen.part(page, app_id)
    assert page.index("Demo shop") < page.index("My app") < page.index("New app")


def test_the_home_page_says_what_each_application_needs(screen):
    screen.fetched(version="2.3.1", at=when("2026-03-10T02:30:00Z"))
    first = screen.card()
    second = screen.card(operation="cart.add")
    screen.approve(second)
    screen.cost("demo-shop", 1.25)
    screen.cost("demo-shop", 7, at=when("2026-02-27T10:00:00Z"))  # not this month
    page = screen.page()
    part = screen.part(page, "demo-shop")
    assert "2026-03-10, 02:30 UTC" in part
    assert "2.3.1" in part
    assert "Waits for you" in part and "Card under way" in part
    assert "Last download failed" not in part
    assert f'href="/cards/{first.id}"' in page and f'href="/cards/{second.id}"' in page
    project = screen.page("/projects/demo-shop")
    assert "1.25 USD" in project and "Writing fixes: on" in project and "Releasing: off" in project


def test_an_application_without_data_says_so(screen):
    part = screen.part(screen.page(), "new-app")
    assert "No data yet" in part
    assert "Waits for you" not in part


def test_a_failed_download_is_shown_with_the_last_good_one(screen):
    screen.fetched("my-app", version="0.9", at=when("2026-03-08T02:30:00Z"))
    screen.failed("my-app", "timeout", at=when("2026-03-10T02:30:00Z"))
    part = screen.part(screen.page(), "my-app")
    assert "Last download failed" in part and "took too long" in part
    assert "0.9" in part and "02:30 UTC" in part
    assert "No data yet" not in part


def test_a_download_that_always_failed_is_not_an_empty_page(screen):
    screen.failed("my-app", "exit_255")
    part = screen.part(screen.page(), "my-app")
    assert "Last download failed" in part and "exit_255" in part
    assert "No data yet" in part
    page = screen.page("/projects/my-app")
    assert "Last download failed" in page and "exit_255" in page


def test_a_success_after_a_failure_clears_the_error(screen):
    screen.failed("my-app", "timeout", at=when("2026-03-08T02:30:00Z"))
    screen.fetched("my-app")
    assert "Last download failed" not in screen.part(screen.page(), "my-app")


def test_the_home_page_tells_how_to_add_an_application(screen):
    page = screen.page()
    assert "How to add an application" in page and "apps" in page


def test_the_total_cost_is_shown_against_the_limit(screen):
    screen.cost("demo-shop", 1.5)
    screen.cost("my-app", 2)
    assert "3.5 of 10 USD" in screen.page()


def test_cards_of_an_application_that_left_the_settings_stay_reachable(screen):
    screen.card("old-app")
    page = screen.page()
    assert 'href="/projects/old-app"' in page
    assert "not in the settings" in screen.part(page, "old-app")
    page = screen.page("/projects/old-app")
    assert "search.query" in page


def test_the_project_page_shows_only_its_own_cards_by_state(screen):
    screen.card()
    other = screen.card("my-app", operation="only.mine")
    page = screen.page("/projects/demo-shop")
    assert "Waiting for you" in page and "search.query" in page
    assert "only.mine" not in page
    assert f'href="/cards/{other.id}"' in screen.page("/projects/my-app")


def test_a_card_leads_back_to_its_project(screen):
    card = screen.card()
    assert 'href="/projects/demo-shop"' in screen.page(f"/cards/{card.id}")


def test_an_unknown_project(screen):
    for path in ("/projects/nope", "/projects/NOPE", "/projects/" + "a" * 60):
        answer = screen.client.get(path)
        assert answer.status_code == 404 and "There is no such application" in answer.text


def test_the_project_page_shows_the_downloads_and_runs(screen):
    screen.fetched(version="2.3.1")
    screen.failed("demo-shop", "too_large")
    screen.conn.execute("INSERT INTO runs (job, started_at, finished_at, failure) VALUES"
                        " ('week', '2026-03-09T05:00:00Z', '2026-03-09T05:10:00Z', 'model_unavailable')")
    screen.conn.execute("INSERT INTO week_apps (slot, app_id, failure) VALUES"
                        " ('2026-03-09T05:00:00Z', 'demo-shop', 'no_data')")
    problem = screen.problem(state="queued")
    screen.diagnosed("demo-shop", problem, when("2026-03-09T05:01:00Z"), "too_small")
    page = screen.page("/projects/demo-shop/history")
    assert "2.3.1" in page and "too_large" in page
    assert "model_unavailable" in page
    assert "Too small to halve" in page


def test_the_settings_are_shown_without_secrets_hosts_or_keys(screen):
    page = screen.page("/projects/demo-shop/settings")
    assert "forbidden" in page
    for secret in (HOST, USER, "2222", "SECRET", "git.demo-shop.invalid", "/srv/demo-shop"):
        assert secret not in page, secret


def test_the_home_page_shows_no_hosts(screen):
    page = screen.page()
    assert HOST not in page and USER not in page


def test_the_costs_of_a_project_by_month(screen):
    screen.cost("demo-shop", 2, at=when("2026-02-10T10:00:00Z"))
    screen.cost("demo-shop", 0.5, repair_id=1)
    screen.cost("demo-shop", 1)
    screen.cost("my-app", 9)
    page = screen.page("/projects/demo-shop/costs")
    costs = page[page.index('id="costs"'):page.index("</main>")]
    assert "2026-03" in costs and "2026-02" in costs
    for amount in ("1.5 USD", "1 USD", "0.5 USD", "2 USD"):
        assert amount in costs, amount
    assert "9 USD" not in costs


def queue_part(page):
    return page[page.index('id="queue"'):page.index("</main>")]


def test_a_queued_problem_waits_for_the_weekly_diagnosis(screen):
    screen.fetched()
    screen.queue.refresh("demo-shop", screen.clock().date())
    part = queue_part(screen.page("/projects/demo-shop/problems"))
    assert "search.query" in part and "internal_error" in part
    assert "Waits for the diagnosis" in part and "2026-03-16" in part


@pytest.mark.parametrize("case, words", [
    ("quiet", "Not enough errors"),
    ("no_new_data", "records more about it"),
    ("cards_full", "as many cards"),
    ("budget", "monthly limit"),
    ("resting", "no card"),
    ("week_full", "already diagnosed"),
])
def test_a_queued_problem_says_why_it_waits(tmp_path, case, words):
    configured = settings()
    if case == "cards_full":
        configured = replace(configured, max_open_cards=1)
    if case == "budget":
        configured = replace(configured, monthly_limit_usd=Decimal("1"))
    if case == "week_full":
        configured = replace(configured, problems_per_diagnosis=1)
    screen = Screen(tmp_path, configured).sign_in()
    screen.fetched()
    screen.queue.refresh("demo-shop", screen.clock().date())
    problem = screen.conn.execute("SELECT id FROM problems").fetchone()[0]
    if case == "quiet":
        screen.conn.execute("DELETE FROM covered_days")
        screen.fetched(errors=0)
    if case == "no_new_data":
        screen.conn.execute(
            "INSERT INTO cards (app_id, problem_id, kind, evidence, fix, risk, status, created_at, release_day)"
            " VALUES ('demo-shop', ?, 'needs_data', 'e', 'f', 'low', 'closed', '2026-03-01T05:00:00Z', ?)",
            (problem, screen.clock().date().isoformat()))
    if case == "cards_full":
        screen.card("my-app")
    if case == "budget":
        screen.cost("demo-shop", 1)
    if case == "resting":
        screen.cost("demo-shop", 0.1, at=screen.clock() - timedelta(days=1), problem_id=problem)
    if case == "week_full":
        other = screen.problem(state="queued", operation="other")
        screen.diagnosed("demo-shop", other, when("2026-03-09T05:00:00Z"), slot=when("2026-03-09T05:00:00Z"))
    assert words in queue_part(screen.page("/projects/demo-shop/problems"))


@pytest.mark.parametrize("state, words", [("manual", "by hand"), ("rejected", "rejected")])
def test_problems_that_will_not_be_diagnosed_say_why(screen, state, words):
    screen.problem(state=state)
    assert words in queue_part(screen.page("/projects/demo-shop/problems"))


def test_solved_and_carded_problems_are_not_in_the_queue(screen):
    screen.problem(state="solved", operation="gone.one")
    screen.card(operation="has.card")
    part = queue_part(screen.page("/projects/demo-shop/problems"))
    assert "gone.one" not in part and "has.card" not in part
    assert "The queue is empty" in part


@pytest.mark.parametrize("language", ["en", "pl"])
def test_every_page_renders_in_both_languages_with_everything_on_it(screen, language):
    screen.fetched()
    screen.failed("my-app", "future_period")
    screen.queue.refresh("demo-shop", screen.clock().date())
    card = screen.card()
    screen.cost("demo-shop", 1)
    screen.conn.execute("INSERT INTO repairs (card_id, order_id, started_at, finished_at, reason, attempts)"
                        " VALUES (?, 0, '2026-03-09T05:00:00Z', '2026-03-09T06:00:00Z', 'tests_fail', 2)", (card.id,))
    screen.diagnosed("demo-shop", 1, when("2026-03-09T05:01:00Z"), "card_fix", card.id)
    for path in ("/", "/projects/demo-shop", "/projects/my-app", "/projects/new-app"):
        assert f'<html lang="{language}">' in screen.page(path, language)


def test_the_language_change_stays_on_the_project(screen):
    csrf = screen.page("/projects/my-app").split('name="csrf" value="')[1].split('"')[0]
    answer = screen.client.post("/language", data={"csrf": csrf, "lang": "pl", "next": "/projects/my-app"})
    assert answer.headers["location"] == "/projects/my-app"


def test_script_in_a_name_is_shown_as_text(tmp_path):
    base = settings()
    apps = (replace(base.apps[0], name="<script>x</script>"), *base.apps[1:])
    screen = Screen(tmp_path, replace(base, apps=apps)).sign_in()
    for path in ("/", "/projects/demo-shop"):
        page = screen.page(path)
        assert "<script" not in page and "&lt;script&gt;" in page


def test_the_newest_diagnosis_comes_first_however_it_was_stored(screen):
    newer = screen.problem(operation="newer.one")
    older = screen.problem(operation="older.one")
    screen.diagnosed("demo-shop", newer, when("2026-03-09T05:00:00Z"))
    screen.diagnosed("demo-shop", older, when("2026-03-02T05:00:00Z"))
    page = screen.page("/projects/demo-shop/history")
    runs = page[page.index('id="runs"'):page.index("</main>")]
    assert runs.index("newer.one") < runs.index("older.one")


# --- Kazimiesh itself ------------------------------------------------------------------------------

@pytest.fixture
def own_screen(tmp_path):
    known = settings()
    own = AppSettings("kazimiesh", "Kazimiesh", None, "/app/src", own=True)
    screen = Screen(tmp_path, replace(known, apps=(*known.apps, own))).sign_in()
    yield screen
    screen.conn.close()


def test_its_own_part_of_the_limit_is_shown(own_screen):
    own_screen.cost("kazimiesh", 0.5)
    own_screen.cost("demo-shop", 3)
    home = own_screen.page()
    assert "0.5 of 2 USD" in own_screen.part(home, "kazimiesh")
    assert "of 2 USD" not in own_screen.part(home, "demo-shop")
    assert "It writes no change to itself" in own_screen.page("/projects/kazimiesh")
    page = own_screen.page("/projects/kazimiesh/settings")
    assert "Of this for Kazimiesh itself" in page and "2 USD" in page
    assert "0,5 z 2 USD" in own_screen.page("/projects/kazimiesh", "pl")


def test_the_settings_say_nothing_of_it_when_it_does_not_watch_itself(screen):
    assert "Kazimiesh itself" not in screen.page("/projects/demo-shop/settings")


def test_why_its_own_problems_wait(own_screen):
    def why():
        return own_screen.page("/projects/kazimiesh/problems").split('id="queue"')[1].split("</section>")[0]

    own_screen.fetched("kazimiesh")
    own_screen.problem("kazimiesh")
    assert "one card about itself" not in why()
    own_screen.card("kazimiesh", operation="cart.add")
    assert "one card about itself at a time" in why()
    own_screen.cost("kazimiesh", 2)
    assert "may use for itself is used up" in why()


def test_the_closed_paths_are_shown(tmp_path):
    known = settings()
    screen = Screen(tmp_path, replace(known, apps=(replace(known.apps[0], closed_paths=("*.sql",)),))).sign_in()
    assert "Paths that no fix may change" in screen.page("/projects/demo-shop/settings") and "*.sql" in screen.page("/projects/demo-shop/settings")
    screen.conn.close()
