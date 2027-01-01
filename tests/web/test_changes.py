"""The finished change in the panel, over the real store."""

import re
from datetime import timedelta

import pytest
from change_helpers import APP, NOW, add_card, cards_of, change, commit
from fastapi.testclient import TestClient
from web_helpers import BASE, HASH, Clock, Panel

from dataclasses import replace

from kazimiesh.changes.desk import ChangeDesk, reason_text
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import Material, ReleaseStep as Step
from kazimiesh.core.db import connect
from kazimiesh.core.settings import ReleaseSettings, Settings, WorkshopSettings
from kazimiesh.release.gate import Code
from kazimiesh.web.app import WebConfig, create_app
from kazimiesh.web.diff import parse
from kazimiesh.web.texts import _TEXTS

B, C = commit("b"), commit("c")
HOSTILE = (
    "diff --git a/shop/cart.py b/shop/cart.py\nindex 1..2 100644\n--- a/shop/cart.py\n+++ b/shop/cart.py\n@@ -1 +1,3 @@\n"
    "-old = 1\n+<script>alert(1)</script>\n+</pre><form action='https://evil.invalid'>\n"
    "+x = '\u202e\u200b'\rdiff --git a/fake b/fake\n+++ not a header\n"
)


class RealPanel(Panel):
    def __init__(self, folder, *, workshop=True, release=True):
        self.clock = Clock()
        self.clock.now = NOW
        app = replace(APP, workshop=WorkshopSettings(enabled=workshop),
                      release=ReleaseSettings(enabled=release, remote="shared"))
        settings = Settings(apps=(app,))
        # The test client answers in a thread of its own.
        self.folder = folder
        self.conn = connect(folder / "kazimiesh.db")
        self.store = SqliteChanges(self.conn)
        self.settings = settings
        add_card(self.conn, settings=settings)
        self.app = None

    def open(self):
        import sqlite3

        conn = sqlite3.connect(self.folder / "kazimiesh.db", isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self.app = create_app(cards_of(conn, self.settings), WebConfig(password_hash=HASH, public_url=BASE), self.clock,
                              desk=ChangeDesk(conn, self.settings))
        self.client = TestClient(self.app, base_url=BASE, follow_redirects=False)
        assert self.sign_in().status_code == 303
        return self

    def save(self, letter="b", diff=HOSTILE, review="Looks <b>right</b>.", **values):
        self.store.save(change(letter, **values), NOW, Material(self.folder, diff, review))
        return self

    def decide(self, decision, of=B, card=1):
        return self.post(f"/cards/{card}/changes/{of}/decision", decision=decision)


@pytest.fixture
def real(tmp_path):
    return RealPanel(tmp_path).save().open()


URL = f"/cards/1/changes/{B}"


def test_the_change_is_shown_and_nothing_in_it_runs(real):
    page = real.client.get(URL)
    assert page.status_code == 200 and "script" not in re.sub("&lt;/?script&gt;", "", page.text)
    assert "<form action='https" not in page.text and "&lt;/pre&gt;" in page.text
    assert "\u202e" not in page.text and "\\u202e\\u200b" in page.text and "Looks &lt;b&gt;right" in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
    for text in (B, "Passed. The new test failed", "Release this change?", "model-a", "Low"):
        assert text in page.text
    assert URL in real.client.get("/cards/1").text


def test_content_cannot_pose_as_another_file():
    (file,) = parse(HOSTILE)
    assert file.name == "shop/cart.py" and (file.added, file.removed) == (4, 1)
    (file,) = parse("diff --git a/x b/x\nnew file mode 120000\n@@ -0,0 +1 @@\n+/etc/passwd\n")
    assert ("hunk", "new file mode 120000") in file.lines


@pytest.mark.parametrize("language", ["en", "pl"])
def test_warnings(tmp_path, language):
    panel = RealPanel(tmp_path).save(has_migration=True, files=("shop/checkout.py", "db/migrations/1.py")).open()
    panel.client.headers["accept-language"] = language
    page = panel.client.get(URL).text
    assert page.count('class="warning"') == 2 and "<li><code>shop/checkout.py</code></li>" in page
    assert ("touches the database" if language == "en" else "dotyka bazy danych") in page


def test_a_yes_is_for_the_commit_in_the_address(real):
    page = real.decide("approve")
    assert "Saved: yes" in page.text and real.store.approved("demo-shop", B)
    real.save("c")
    assert not real.store.approved("demo-shop", B)
    assert "was not saved" in real.decide("approve").text  # the page of the old one was still open
    assert not real.store.approved("demo-shop", C)
    assert "Replaced by a newer one" in real.client.get(URL).text


@pytest.mark.parametrize("address, status", [
    (f"/cards/1/changes/{C}", 404), ("/cards/1/changes/bbbb", 404), (f"/cards/2/changes/{B}", 404),
    (f"/cards/9/changes/{B}", 404), (f"/cards/1/changes/{B.upper()}", 404), (f"/cards/1/changes/{B}%0a", 404),
])
def test_only_the_exact_address_shows_a_change(real, address, status):
    add_card(real.conn, name="other", settings=real.settings)
    assert real.client.get(address).status_code == status
    assert real.client.post(f"{address}/decision", data={"csrf": real.csrf(), "decision": "approve"}).status_code == 404
    assert not real.store.approved("demo-shop", B)


def test_without_a_session_or_token_nothing_changes(real):
    token = real.csrf()
    for path in (f"{URL}/decision", "/cards/1/again"):
        assert real.client.post(path, data={"decision": "approve"}).status_code == 403
        assert real.client.post(path, data={"decision": "approve", "csrf": "x"}).status_code == 403
        assert real.client.get(path).status_code == 405
    stranger = TestClient(real.app, base_url=BASE, follow_redirects=False)
    for path in (URL, f"{URL}/patch"):
        assert stranger.get(path).headers["location"].startswith("/login")
    assert stranger.get(URL).headers["location"] == f"/login?next={URL}"
    answer = stranger.post(f"{URL}/decision", data={"decision": "approve", "csrf": token})
    assert answer.status_code == 303 and "lost=1" in answer.headers["location"]
    assert not real.store.approved("demo-shop", B)


@pytest.mark.parametrize("decision", ["", "yes", "again", "healthy"])
def test_a_strange_answer_changes_nothing(real, decision):
    assert "not understood" in real.decide(decision).text
    assert real.store.view("demo-shop", B).answer is None


@pytest.mark.parametrize("wrong", [{"tests_passed": False}, {"review_passed": False}])
def test_an_unfit_change_takes_no_yes(tmp_path, wrong):
    panel = RealPanel(tmp_path).save(**wrong).open()
    assert 'value="approve"' not in panel.client.get(URL).text
    assert "was not saved" in panel.decide("approve").text and not panel.store.approved("demo-shop", B)


def test_with_releases_off_there_is_only_the_file(tmp_path):
    panel = RealPanel(tmp_path, release=False).save().open()
    page = panel.client.get(URL).text
    assert "Releases are switched off" in page and 'value="approve"' not in page
    assert "was not saved" in panel.decide("approve").text and not panel.store.approved("demo-shop", B)
    patch = panel.client.get(f"{URL}/patch")
    assert patch.text == HOSTILE and patch.headers["content-type"].startswith("text/plain")
    assert "attachment" in patch.headers["content-disposition"]


def test_the_release_and_the_way_back(real):
    real.decide("approve")
    for step in (Step.MERGING, Step.MERGED, Step.DEPLOYED, Step.HEALTHY):
        assert "was not saved" in real.decide("roll_back").text
        real.store.record_step("demo-shop", B, step, NOW)
        assert ('value="reject"' in real.client.get(URL).text) == (step in (Step.MERGING, Step.MERGED))
    assert "was not saved" in real.decide("reject").text
    page = real.client.get(URL).text
    assert page.count('<li class="step-') == 4 and "12:00 UTC" in page and "Take back" in page
    assert "will be taken back" in real.decide("roll_back").text
    assert real.store.view("demo-shop", B).rollback_asked
    assert 'value="roll_back"' not in real.client.get(URL).text


def test_a_release_on_its_way_can_be_stopped(real):
    real.decide("approve")
    real.store.record_step("demo-shop", B, Step.MERGING, NOW)
    real.decide("reject")
    page = real.client.get(URL).text
    assert "You asked to take this change back" in page and 'name="decision"' not in page


def test_a_no_offers_another_fix(real):
    real.conn.execute("INSERT INTO repairs (card_id, order_id, started_at, finished_at, reason, attempts) VALUES"
                      " (1, 0, '2026-01-05T12:00:00Z', '2026-01-05T12:01:00Z', 'ready', 1)")
    assert "Write another fix" not in real.client.get("/cards/1").text
    assert "cannot take this card" in real.post("/cards/1/again").text
    real.decide("reject")
    assert "Write another fix" in real.client.get("/cards/1").text
    assert "will write another fix" in real.post("/cards/1/again").text
    assert "waits for its turn" in real.client.get("/cards/1").text
    assert "cannot take this card" in real.post("/cards/1/again").text


@pytest.mark.parametrize("on, hint", [(True, "The workshop writes and tests a fix"), (False, "You get a file with the task")])
def test_the_first_yes_says_what_follows(tmp_path, on, hint):
    panel = RealPanel(tmp_path, workshop=on)
    add_card(panel.conn, name="other", decision=None, settings=panel.settings)
    panel.open()
    assert hint in panel.client.get("/cards/2").text
    assert ("workshop will write" in panel.post("/cards/2/decision", decision="yes").text) == on
    assert ('id="workshop"' in panel.client.get("/cards/2").text) == on


def test_every_code_has_a_text_in_both_languages():
    from kazimiesh.changes import desk

    assert set(_TEXTS["en"]) == set(_TEXTS["pl"])
    needed = {f"code.{code}" for code in Code if code != Code.NOT_APPROVED} | {f"step.{step}" for step in Step}
    needed |= {f"change.state.{step}" for step in Step} | {f"repair.{reason}" for reason in desk.REASONS}
    needed |= {f"repair.{reason_text(code)}" for code in ("model_connection", "bad_path", "git_failed", "no_test")}
    needed |= {f"work.{state}" for state in ("waiting", "working", "later", "stopped", "ready")}
    assert needed <= set(_TEXTS["en"])


def test_a_finished_change_stands_first_in_the_list_until_it_is_answered(real):
    listed = real.client.get("/").text
    assert "Finished change" in listed and "One card waits" in listed and f'href="{URL}"' in listed and "Nothing waits" not in listed
    assert "A finished change waits for you" in real.client.get("/cards/1").text
    real.decide("approve")
    listed = real.client.get("/").text
    assert "Finished change" not in listed and "Nothing waits" in listed and 'href="/cards/1"' in listed


def test_the_owner_is_not_asked_for_a_version_of_what_the_workshop_releases(real):
    real.clock.now = NOW + timedelta(days=90)
    real.sign_in()
    assert "You approved" not in real.client.get("/").text


def test_the_change_has_the_layout_of_its_card(real):
    page = real.client.get(URL).text
    assert "<h1>Change: Card 1 · demo-shop</h1>" in page
    places = [page.index(part) for part in ('<ol class="path"', "<h2>What it changes</h2>", "<h2>Changed files: ", 'id="decision"')]
    assert places == sorted(places)
    assert 'class="now turn" aria-current="step"' in page and 'class="sheet turn"' in page
    real.decide("approve")
    page = real.client.get(URL).text
    assert 'class="now" aria-current="step"' in page and 'class="sheet turn"' not in page


def test_only_the_yes_to_a_change_looks_like_the_main_button(real):
    page = real.client.get(URL).text
    assert '<button class="primary" name="decision" value="approve">' in page
    assert '<button class="stop" name="decision" value="reject">' in page
    real.decide("approve")
    page = real.client.get(URL).text
    assert '<button class="stop" name="decision" value="reject">' in page and 'class="primary"' not in page


def test_the_yes_names_the_version_that_was_shown(real):
    page = real.client.get(URL).text
    asked = page[page.index('id="decision"'):]
    assert f'action="/cards/1/changes/{B}/decision"' in asked and B[:12] in asked
    assert B in page[:page.index('id="decision"')]


def test_an_older_change_does_not_ask(real):
    real.save("c")
    page = real.client.get(URL).text
    assert 'class="sheet turn"' not in page and 'id="decision"' not in page
    assert 'class="sheet turn"' in real.client.get(f"/cards/1/changes/{C}").text


def test_signs_that_show_nothing_are_written_out(tmp_path):
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n+a\u3164\ufe0f = 1\n"
    page = RealPanel(tmp_path).save(diff=diff, review="Good\u202e\nand \u2800fine").open().client.get(URL).text
    assert "a\\u3164\\ufe0f = 1" in page and "Good\\u202e\nand \\u2800fine" in page
