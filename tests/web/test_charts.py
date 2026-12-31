"""Charts drawn on the server: SVG without scripts and without style attributes."""

from datetime import date, timedelta
from xml.etree import ElementTree

import pytest

from kazimiesh.web import charts
from kazimiesh.web.charts import Label
from kazimiesh.web.series import MarkKind, Point

FIRST = date(2026, 3, 1)
NS = "{http://www.w3.org/2000/svg}"


def points(*values):
    return tuple(Point(FIRST + timedelta(days=n), value) for n, value in enumerate(values))


def day_text(day):
    return f"{day.day}.{day.month:02d}"


def parse(svg):
    text = str(svg)
    assert "<script" not in text and " style=" not in text and "fill=" not in text and "stroke=" not in text
    return ElementTree.fromstring(text.replace("<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1))


def bars(tree):
    return [e for e in tree.iter(f"{NS}rect") if "bar" in e.get("class", "").split()]


def heights(tree):
    return [float(bar.get("height")) for bar in bars(tree)]


@pytest.fixture(params=["spark", "large"])
def draw(request):
    if request.param == "spark":
        return lambda found, **more: charts.sparkline(found, label="Errors", **more)
    return lambda found, **more: charts.chart(found, label="Errors", format_day=day_text, **more)


def test_it_is_an_image_that_says_what_it_shows(draw):
    tree = parse(draw(points(1, 2)))
    assert tree.get("role") == "img" and tree.get("aria-label") == "Errors"
    assert tree.get("viewBox") and "chart" in tree.get("class").split()


def test_every_day_with_data_has_a_bar_and_a_day_without_has_another_mark(draw):
    tree = parse(draw(points(5, 0, None, 3)))
    assert len(bars(tree)) == 3
    missing = [e for e in tree.iter(f"{NS}rect") if e.get("class") == "no-data"]
    assert len(missing) == 1
    zero = bars(tree)[1]
    assert "bar-zero" in zero.get("class") and float(zero.get("height")) == 1


def test_a_few_errors_do_not_fill_the_small_chart():
    tree = parse(charts.sparkline(points(0, 3, 1), label="Errors"))
    assert max(heights(tree)) < float(tree.get("viewBox").split()[3]) / 4


def test_many_errors_fill_the_small_chart():
    tree = parse(charts.sparkline(points(0, 300, 150), label="Errors"))
    top = float(tree.get("viewBox").split()[3])
    assert max(heights(tree)) > top * 0.9
    assert heights(tree)[2] == pytest.approx(max(heights(tree)) / 2, abs=0.6)


def test_the_highlighted_period_has_another_class(draw):
    tree = parse(draw(points(5, 5, 5, 5), highlight=(FIRST + timedelta(days=2), FIRST + timedelta(days=3))))
    assert ["bar-highlight" in bar.get("class") for bar in bars(tree)] == [False, False, True, True]


def test_bars_stay_inside_the_picture_also_for_a_year(draw):
    tree = parse(draw(points(*range(365))))
    width = float(tree.get("viewBox").split()[2])
    assert all(0 <= float(b.get("x")) and float(b.get("x")) + float(b.get("width")) <= width + 0.01
               for b in bars(tree))
    assert all(float(b.get("width")) > 0 for b in bars(tree))


def test_no_days_give_an_empty_picture(draw):
    assert bars(parse(draw(()))) == []


def test_the_large_chart_has_an_axis_with_round_numbers_and_days():
    tree = parse(charts.chart(points(0, 611, 100), label="Errors", format_day=day_text))
    texts = [e.text for e in tree.iter(f"{NS}text")]
    assert texts[:5] == ["0", "200", "400", "600", "800"]
    assert day_text(FIRST) in texts and day_text(FIRST + timedelta(days=2)) in texts
    assert [e for e in tree.iter(f"{NS}line") if e.get("class") == "gridline"]


def test_the_large_chart_keeps_a_floor_too():
    tree = parse(charts.chart(points(1, 0), label="Errors", format_day=day_text))
    assert max(heights(tree)) < float(tree.get("viewBox").split()[3]) / 4


def test_marks_are_lines_with_their_words():
    labels = (Label(FIRST + timedelta(days=1), "Card 4", MarkKind.CARD),
              Label(FIRST + timedelta(days=1), "Yes", MarkKind.DECISION),
              Label(FIRST + timedelta(days=30), "Outside", MarkKind.RELEASE))
    tree = parse(charts.chart(points(1, 2, 3), label="Errors", format_day=day_text, marks=labels))
    lines = [e for e in tree.iter(f"{NS}line") if "marker" in e.get("class", "").split()]
    assert [line.get("class") for line in lines] == ["marker marker-card", "marker marker-decision"]
    words = [e.text for e in tree.iter(f"{NS}text") if e.get("class") == "marker-label"]
    assert words == ["Card 4", "Yes"]
    ys = [e.get("y") for e in tree.iter(f"{NS}text") if e.get("class") == "marker-label"]
    assert ys[0] != ys[1]


def test_each_bar_of_the_large_chart_names_its_day_and_number():
    tree = parse(charts.chart(points(7), label="Errors", format_day=day_text))
    assert bars(tree)[0].find(f"{NS}title").text == "1.03: 7"


def test_the_description_is_read_to_those_who_cannot_see():
    tree = parse(charts.chart(points(1), label="Errors", format_day=day_text, description="One error."))
    assert tree.find(f"{NS}desc").text == "One error."


def test_words_cannot_put_code_into_the_page():
    evil = '"><script>alert(1)</script>&'
    svg = str(charts.chart(points(1), label=evil, description=evil, format_day=lambda day: evil,
                           marks=(Label(FIRST, evil, MarkKind.CARD),)))
    assert "<script" not in svg
    tree = parse(svg)
    assert tree.get("aria-label") == evil and tree.find(f"{NS}desc").text == evil
    assert "<script" not in str(charts.sparkline(points(1), label=evil))


def test_the_picture_is_marked_as_safe_for_the_template():
    from markupsafe import Markup

    assert isinstance(charts.sparkline(points(1), label="x"), Markup)


def test_the_summary_gives_what_a_description_needs():
    found = charts.summary(points(3, None, 9, 0))
    assert (found.total, found.peak, found.peak_day, found.missing) == (12, 9, FIRST + timedelta(days=2), 1)
    empty = charts.summary(points(None))
    assert (empty.total, empty.peak, empty.peak_day, empty.missing) == (0, None, None, 1)


def test_words_of_marks_never_print_on_each_other():
    labels = tuple(Label(FIRST + timedelta(days=1), f"Card number {n}", MarkKind.CARD) for n in range(5))
    tree = parse(charts.chart(points(1, 2, 3), label="Errors", format_day=day_text, marks=labels))
    words = [e for e in tree.iter(f"{NS}text") if e.get("class") == "marker-label"]
    assert len({e.get("y") for e in words}) == len(words) == 3
    lines = [e for e in tree.iter(f"{NS}line") if "marker" in e.get("class", "").split()]
    assert len(lines) == 5
    # A mark without room for its words still says them on hover.
    assert [line.find(f"{NS}title").text for line in lines[3:]] == ["Card number 3", "Card number 4"]


def test_marks_far_apart_share_a_row():
    labels = (Label(FIRST, "A", MarkKind.CARD), Label(FIRST + timedelta(days=29), "B", MarkKind.CARD))
    tree = parse(charts.chart(points(*range(30)), label="Errors", format_day=day_text, marks=labels))
    assert len({e.get("y") for e in tree.iter(f"{NS}text") if e.get("class") == "marker-label"}) == 1
