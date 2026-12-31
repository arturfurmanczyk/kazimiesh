"""The shared parts of the pages, as the templates of the areas call them."""

import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, StrictUndefined

import kazimiesh.web.app as web_app
from kazimiesh.web.texts import text

TEMPLATES = Path(web_app.__file__).parent / "templates"


def made(source, language="en", **values):
    environment = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True, undefined=StrictUndefined)
    template = environment.from_string('{% import "parts.html" as ui with context %}' + source)
    return template.render(t=lambda key, **more: text(language, key, **more), **values)


@pytest.mark.parametrize("language, names", [
    ("en", ("Found", "Cause", "Decision", "Fix", "Release", "Measurement")),
    ("pl", ("Wykryte", "Przyczyna", "Decyzja", "Poprawka", "Wdrożenie", "Pomiar"))])
def test_the_path_has_six_stops_and_one_of_them_is_now(language, names):
    html = made('{{ ui.path("fix", notes={"found": "28.12"}) }}', language)
    items = re.findall(r"<li.*?</li>", html, re.S)
    assert len(items) == 6 and all(name in item for name, item in zip(names, items))
    assert ["done" in item for item in items] == [True] * 3 + [False] * 3
    assert html.count('aria-current="step"') == 1 and 'aria-current="step"' in items[3]
    assert "28.12" in items[0]


def test_the_path_says_when_it_is_the_turn_of_the_owner():
    assert 'class="now turn"' in made('{{ ui.path("decision", tone="turn") }}')
    assert "Your decision" in made('{{ ui.path("decision", tone="turn") }}')
    assert "Your decision" not in made('{{ ui.path("decision", tone="stopped") }}')


def test_the_path_says_aloud_what_its_colours_show():
    assert ", stopped</span>" in made('{{ ui.path("release", tone="stopped") }}')
    assert ", waits for you</span>" in made('{{ ui.path("release", tone="turn") }}')
    assert "waits for you" not in made('{{ ui.path("decision", tone="turn") }}')  # "Your decision" says it


def test_a_path_that_is_over_has_no_present_stop():
    html = made('{{ ui.path("done") }}')
    assert html.count('class="done"') == 6 and "aria-current" not in html


def test_a_wrong_stop_is_an_error_and_not_an_empty_path():
    with pytest.raises(ValueError):
        made('{{ ui.path("nope") }}')


def test_a_tag():
    assert made('{{ ui.tag("Waits", "turn") }}').strip() == '<span class="tag turn">Waits</span>'
    assert made('{{ ui.tag("Rejected") }}').strip() == '<span class="tag">Rejected</span>'


def test_a_row_has_one_link_with_a_short_name():
    html = made('{% call ui.row("Title", "/cards/1", "Card 1") %}{{ ui.tag("x") }}{% endcall %}')
    assert re.findall(r"<a [^>]*>(.*?)</a>", html) == ["Title"]
    assert "Card 1" in html and 'class="tag"' in html and "wide" not in html
    assert '<li class="wide">' in made('{% call ui.row("T", "/", wide=true) %}{% endcall %}')


def test_the_timeline():
    days = [{"label": "Today", "entries": [{"text": "Collected", "time": "3:30"},
                                           {"text": "Card 4 waits", "tone": "turn", "href": "/cards/4", "time": "6:04"}]},
            {"label": "", "entries": [{"text": "Quiet nights", "tone": "quiet"}]}]
    html = made("{{ ui.timeline(days) }}", days=days)
    assert "<h3>Today</h3>" in html and html.count("<h3>") == 1
    assert '<li class="turn"><a href="/cards/4">Card 4 waits</a>' in html
    assert html.count('class="time"') == 2 and '<li class="quiet">Quiet nights</li>' in html
    assert "<h2>Today</h2>" in made('{{ ui.timeline(days, heading="h2") }}', days=days)


def test_the_sheet_the_buttons_and_the_tabs():
    html = made('{% call ui.sheet("Fix it?", id="decision", turn=true) %}<p>x</p>{% endcall %}')
    assert '<section class="sheet turn" id="decision">' in html and "<h2>Fix it?</h2>" in html and "<p>x</p>" in html
    assert made('{{ ui.button("Yes", "decision", "yes", main=true) }}').strip() == (
        '<button class="primary" name="decision" value="yes">Yes</button>')
    assert made('{{ ui.button("Save") }}').strip() == "<button>Save</button>"
    assert made('{{ ui.link_button("Look", "/cards/1", main=true) }}').strip() == (
        '<a class="button primary" href="/cards/1">Look</a>')
    html = made('{{ ui.tabs("Parts", [("Cards", "/a", true), ("Costs", "/b", false)]) }}')
    assert '<nav class="tabs" aria-label="Parts">' in html and html.count("aria-current") == 1
    assert '<a href="/a" aria-current="page">Cards</a>' in html


def test_what_a_part_is_given_is_only_text():
    bad = "<b onclick=x>"
    html = made('{{ ui.tag(bad) }}{{ ui.path("fix", notes={"fix": bad}) }}{{ ui.button(bad, bad, bad) }}'
                '{{ ui.tabs(bad, [(bad, bad, true)]) }}{{ ui.timeline([{"label": bad, "entries": [{"text": bad, "time": bad}]}]) }}'
                '{% call ui.row(bad, bad, bad) %}{% endcall %}{% call ui.sheet(bad) %}{% endcall %}', bad=bad)
    assert "<b" not in html.replace("<button", "")
