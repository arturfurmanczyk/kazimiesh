"""Where what an idea does by itself stops: what may change unasked, and what is closed when a run died."""

import pytest
from idea_helpers import (
    BUILT_TEST, PAGE, TESTS, IdeaWorld, approval, built_alone, draft, judged, started, submit, unmet,
)

from kazimiesh.changes.messages import READY
from kazimiesh.core.changes import ReleaseStep as Step
from kazimiesh.core.changes import Subject
from kazimiesh.core.db import transaction, utc_text
from kazimiesh.core.types import NotAllowed
from kazimiesh.growth.guard import touches
from kazimiesh.growth.types import IdeaStatus, shown_file
from kazimiesh.release.gate import ChangedFile, Code
from kazimiesh.workshop.repair import remove


@pytest.fixture
def world(tmp_path):
    return IdeaWorld(tmp_path)


def patch_of(path, *lines):
    return (f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,{len(lines)} @@\n"
            + "".join(line + "\n" for line in lines))


def allowed(world, number, path, *lines):
    judged(world, number, [ChangedFile(path)], patch_of(path, *lines))
    return "only_plain_lines" not in unmet(world, number)


# Nobody looked at what started alone: only what is listed may change.


@pytest.mark.parametrize("line", [
    '+<form action="x">', '+<iframe></iframe>', '+<img src="x?d=1">', '+<meta http-equiv="refresh">', "+<base>",
    "+<svg/onload=go>", '+<a href="java&#115;cript:go">x</a>', "+{{ config }}", "+<?php echo 1 ?>", "+<% a %>",
    "+{% if false %}", "+{# note", "+${secret}", "+@include('x')", "+See www.elsewhere.example now.",
    "+Write to mailto:x", "+Go to //elsewhere.example", "+&lt;script&gt;", "+<p>a&#8203;b</p>",
    "+<p onclick='go'>x</p>", '+<p style="display:none">', "+<p", "+--></p>", '+class="hint"',
    "+fetch(document.cookie)", "+location = name", "+alert`1`", "+<!-- x -->", '-<a href="/help">Help</a>',
    "-<script>guard()</script>", "-{% endif %}", '+<p class="{{ config }}">x</p>', '+<p id="{{ go() }}">x</p>',
    "+<p class='{% if false %}'>x</p>", '+<p class="&#123;&#123; q &#125;&#125;">x</p>',
])
def test_a_page_line_that_is_not_plain_words_asks(world, line):
    number = built_alone(world)
    assert not allowed(world, number, PAGE, line)


@pytest.mark.parametrize("line", [
    "+<p>Try a shorter word.</p>", '+<p class="hint" id="h"><strong>Try</strong> again, or <em>not</em>.</p>',
    "+<h2>Nothing found</h2>", "+<ul><li>One</li></ul><br/>", "+Spróbuj krótszego słowa.", "-</div>", "+",
])
def test_plain_words_in_a_page_do_not_ask(world, line):
    number = built_alone(world)
    assert allowed(world, number, PAGE, line)


@pytest.mark.parametrize("line", [
    '+@import "x.css";', "+  background: url(x.png);", "+  display: none;", "+  content: 'x';",
    "+  visibility: hidden;", "+  width: 0;", "+  height: 0px;", "+  margin-left: -9999px;",
    "+  margin-top: 99999px;", "+  color: transparent;", "+  color: rgba(0, 0, 0, 0);", "+  font-size: 0;",
    "+  width: expression(go);", "+  color: r\\65 d;", "+.hint {", "+}", "+  position: absolute;",
    "-  color: red; } body {",
])
def test_a_style_line_outside_the_list_asks(world, line):
    number = built_alone(world)
    assert not allowed(world, number, "shop/static/shop.css", line)


@pytest.mark.parametrize("line", [
    "+  color: #333;", "+  margin: 0 auto; padding-top: 1rem;", "+  border-radius: 4px", "+",
    "+  width: calc(100% - 2rem);", "+  background-color: rgba(0, 0, 0, 0.5);",
])
def test_a_style_line_of_the_list_does_not_ask(world, line):
    number = built_alone(world)
    assert allowed(world, number, "shop/static/shop.css", line)


@pytest.mark.parametrize("path, line, fine", [
    ("shop/locale/en/page.po", '+msgid "Try again"', True),
    ("shop/locale/en/page.po", '+msgstr "Try a shorter word."', True),
    ("shop/locale/en/page.po", '+msgstr "Go to www.elsewhere.example"', False),
    ("shop/locale/en/page.po", '+msgstr "<a href=x>here</a>"', False),
    ("shop/locale/en/page.ftl", "+hint = Try a shorter word.", True),
    ("shop/locale/en/page.ftl", "+hint = { $name }", False),
    ("shop/locale/en/Page.strings", '+"hint" = "Try again.";', True),
    ("shop/help.md", "+## Search", True),
    ("shop/help.md", "+[here](elsewhere)", False),
])
def test_a_text_file_holds_plain_text(world, path, line, fine):
    number = built_alone(world)
    assert allowed(world, number, path, line) == fine


@pytest.mark.parametrize("page", [
    "<script>\n<p>x</p>\n</script>\n<p>Try.</p>\n",
    "<style>\np {}\n</style>\n<p>Try.</p>\n",
    '<a\n  title="x">\n<p>Try.</p>\n',
    "<!--\n<p>Try.</p>\n",
    "{% if user.known\n   or user.plain\n%}\n<p>Try.</p>\n{% endif %}\n",
    "{{ page\n}}\n<p>Try.</p>\n",
    "{#\n<p>Try.</p>\n#}\n",
])
def test_a_page_with_code_or_cut_tags_asks(world, page):
    number = built_alone(world)
    (view,) = world.views(number)
    (view.material.path / PAGE).write_text(page, encoding="utf-8")
    assert not allowed(world, number, PAGE, "+<p>Try.</p>")


def test_template_code_closed_on_its_line_does_not_make_the_page_ask(world):
    number = built_alone(world)
    (view,) = world.views(number)
    (view.material.path / PAGE).write_text("{% if a %}\n{{ b }}{# c #}\n{% endif %}\n<p>Try.</p>\n", encoding="utf-8")
    assert allowed(world, number, PAGE, "+<p>Try.</p>")


@pytest.mark.parametrize("path, shown", [
    ("shop/search.html", True), ("shop/search.html.j2", True), ("shop/search.twig", True), ("shop/mail.txt.jinja", True),
    ("deploy/app.yml.j2", False), ("deploy/web.conf.j2", False), ("shop/page.js.jinja2", False),
    ("shop/all.sql.jinja", False),
])
def test_a_template_of_something_else_than_a_page_is_not_shown(path, shown):
    assert shown_file(path) == shown


def test_a_frame_that_started_alone_does_not_go_out_unasked(world):
    page = '<p class="hint">Try a shorter word.</p>\n<iframe></iframe>\n'
    world.author.replies = [submit({PAGE: page}, BUILT_TEST)]
    number = started(world)
    assert world.build().reason == "ready"
    world.release()
    assert world.views(number)[0].steps == () and world.messages(number) == ["idea_started", READY]


# After the owner's yes: what the words and the reviewer say.


@pytest.mark.parametrize("text", [
    "Now 10 zł", "10zł", "25 PLN", "5 €", "€5", "5 EUR", "$5", "5 USD", "20% off", "cennik", "Taryfa", "tariff",
    "Price list", "wyloguj", "logged in", "Zarejestruj", "moderator", "warunki korzystania",
    "relationship(User)", "Field(default=1)", "ForeignKey",
])
def test_more_words_that_call_for_the_owner(text):
    assert touches([f"+<p>{text}</p>"])


@pytest.mark.parametrize("text", ["a plan", "a higher level", "Try 3 shorter words.", "the battlefield (left)"])
def test_broad_words_do_not(text):
    assert not touches([text])


def test_words_of_lines_that_did_not_change_do_not_ask(world):
    number = world.built()
    judged(world, number, patch="@@ -1,2 +1,3 @@\n <p>10 zł, consent</p>\n+<p>Try.</p>\n <p>terms</p>\n")
    assert not {"no_sensitive_words", "no_legal_text"} & unmet(world, number)


def test_words_of_removed_lines_ask(world):
    number = world.built()
    assert judged(world, number, patch="-<p>10 zł</p>\n") == Code.NOT_APPROVED
    assert "no_sensitive_words" in unmet(world, number)


@pytest.mark.parametrize("path, line, asks", [
    ("shop/static/page.css", "  width: 100%;", False), ("shop/static/page.css", "  color: hsl(10, 20%, 30%);", False),
    ("shop/static/page.css", "  content: '20% off';", True), ("shop/static/page.css", "  /* now 10 zł */", True),
    ("shop/hints.html", "<p>20% off</p>", True),
])
def test_a_percentage_in_a_style_sheet_is_a_length(world, path, line, asks):
    number = world.built()
    judged(world, number, patch=f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1,2 @@\n a\n+{line}\n")
    assert ("no_sensitive_words" in unmet(world, number)) == asks


@pytest.mark.parametrize("path, asks", [
    ("shop/locale/de/page.po", True), ("shop/locale/de_DE/LC_MESSAGES/page.po", True), ("shop/i18n/fr.json", True),
    ("shop/lang/page.de.ftl", True), ("shop/locale/pl/page.po", False), ("shop/locale/en_US/page.po", False),
    ("shop/i18n/pl-PL.strings", False), ("shop/hints.py", False),
])
def test_a_language_the_owner_may_not_read_asks(world, path, asks):
    number = world.built(draft(("shop/hints.py", path)))
    judged(world, number, [ChangedFile("shop/hints.py", added=True), ChangedFile(path)])
    assert ("known_languages" in unmet(world, number)) == asks


# A run that died.


def cut_off(world, number, runs=1):
    with transaction(world.conn):
        for _ in range(runs):
            world.conn.execute(
                "INSERT INTO repairs (idea_id, order_id, started_at) VALUES (?, ?, ?)",
                (number, world.store.last_again(Subject("idea", number)), utc_text(world.now)))


def test_a_saved_change_without_its_copy_of_the_code_is_built_again(world):
    number = world.built()
    (view,) = world.views(number)
    with transaction(world.conn):
        world.conn.execute("UPDATE repairs SET finished_at = NULL, reason = NULL")
    remove(view.material.path)
    # Two equal commits within one second of the real clock would be one and the same.
    world.author.replies = [submit(tests={path: text + '# again\n' for path, text in TESTS.items()})]
    again = world.build(days=1)
    assert again is not None and again.reason == "ready" and len(world.views(number)) == 2


def test_a_release_does_not_begin_for_an_idea_that_takes_no_change(world):
    number = world.built()
    (view,) = world.views(number)
    with transaction(world.conn):
        world.conn.execute("UPDATE ideas SET status = ? WHERE id = ?", (IdeaStatus.TALKING, number))
    with pytest.raises(NotAllowed):
        world.store.record_step("demo-shop", view.change.commit, Step.MERGING, world.now)


def test_a_build_stops_when_the_owner_takes_the_idea_over(world):
    number = world.new_idea()

    def reply():
        world.ideas.hold(number, world.now)
        return approval()

    world.reviewer.replies = [reply]
    world.build()
    assert world.ideas.held(number) and world.views(number) == [] and world.build(days=2) is None


def test_the_owner_cannot_take_over_what_is_released(world):
    number = world.built()
    (view,) = world.views(number)
    for step in (Step.MERGING, Step.MERGED, Step.DEPLOYED):
        world.store.record_step("demo-shop", view.change.commit, step, world.now)
    with pytest.raises(NotAllowed):
        world.ideas.hold(number, world.now)


def test_a_changed_line_cannot_pass_itself_off_as_a_new_test(world):
    number = built_alone(world)
    patch = patch_of(PAGE, "+++ b/tests/test_more.py", "+<iframe></iframe>")
    judged(world, number, [ChangedFile(PAGE), ChangedFile("tests/test_more.py", added=True)], patch)
    assert "only_plain_lines" in unmet(world, number)
