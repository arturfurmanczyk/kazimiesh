"""Bar charts as SVG, drawn on the server.

No script and no style attribute: the policy of the page refuses both. Colours come from the classes,
so that light and dark mode are only a matter of the style sheet. All words come from the caller.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from math import ceil

from markupsafe import Markup

from kazimiesh.web.series import MarkKind, Point

# The smallest number at the top of the scale: below it a few errors would look like an alarm.
SPARK_FLOOR = 20
CHART_FLOOR = 10

_SPARK_WIDTH, _SPARK_HEIGHT = 300, 36
_WIDTH, _HEIGHT = 760, 240
_LEFT, _TOP, _BOTTOM = 44, 52, 28  # room for the numbers, the words of the marks, and the days
_LABEL_ROWS = (12, 26, 40)  # the words of marks that are close to each other go to different rows
_CHARACTER = 6.5  # about the width of one at the 12px of the style sheet
_STEPS = 4


@dataclass(frozen=True)
class Label:
    """A mark on the large chart, with the words the screen chose for it."""

    day: date
    text: str
    kind: MarkKind


@dataclass(frozen=True)
class Summary:
    """What a description of a chart needs."""

    total: int
    peak: int | None
    peak_day: date | None
    missing: int  # days without data


def summary(points: Sequence[Point]) -> Summary:
    known = [point for point in points if point.value is not None]
    peak = max(known, key=lambda point: point.value, default=None)
    return Summary(sum(point.value for point in known), None if peak is None else peak.value,
                   None if peak is None else peak.day, len(points) - len(known))


def sparkline(
    points: Sequence[Point], *, label: str, highlight: tuple[date, date] | None = None, floor: int = SPARK_FLOOR
) -> Markup:
    """The small chart of a list. It stretches to the width it is given."""
    top = max(_most(points), floor, 1)
    body = _bars(points, 0, _SPARK_WIDTH, _SPARK_HEIGHT, _SPARK_HEIGHT - 2, top, highlight, None)
    return Markup(
        '<svg class="chart chart-spark" viewBox="0 0 {} {}" preserveAspectRatio="none" role="img" aria-label="{}">'
    ).format(_SPARK_WIDTH, _SPARK_HEIGHT, label) + body + Markup("</svg>")


def chart(
    points: Sequence[Point],
    *,
    label: str,
    format_day: Callable[[date], str],
    description: str = "",
    marks: Sequence[Label] = (),
    highlight: tuple[date, date] | None = None,
    floor: int = CHART_FLOOR,
) -> Markup:
    """The large chart: a scale, the days, marks, and a highlighted period."""
    step = _round_step(max(_most(points), floor, 1) / _STEPS)
    top = ceil(max(_most(points), floor, 1) / step) * step
    baseline, height = _HEIGHT - _BOTTOM, _HEIGHT - _BOTTOM - _TOP
    width = _WIDTH - _LEFT
    parts = [Markup(
        '<svg class="chart chart-large" viewBox="0 0 {} {}" role="img" aria-label="{}">').format(_WIDTH, _HEIGHT, label)]
    if description:
        parts.append(Markup("<desc>{}</desc>").format(description))
    for tick in range(0, top + 1, step):
        y = _number(baseline - tick / top * height)
        parts.append(Markup(
            '<line class="gridline" x1="{}" x2="{}" y1="{}" y2="{}"/>'
            '<text class="axis-label" x="{}" y="{}" text-anchor="end">{}</text>'
        ).format(_LEFT, _WIDTH, y, y, _LEFT - 8, _number(float(y) + 4), tick))
    parts.append(_bars(points, _LEFT, width, baseline, height, top, highlight, format_day))
    parts.append(_marks(points, marks, width, baseline))
    if points:
        parts.append(_day_label(_LEFT, "start", format_day(points[0].day)))
        if len(points) > 1:
            parts.append(_day_label(_WIDTH, "end", format_day(points[-1].day)))
    parts.append(Markup("</svg>"))
    return Markup("").join(parts)


def _most(points: Sequence[Point]) -> int:
    return max((point.value for point in points if point.value is not None), default=0)


def _bars(
    points: Sequence[Point],
    left: float,
    width: float,
    baseline: float,
    height: float,
    top: int,
    highlight: tuple[date, date] | None,
    format_day: Callable[[date], str] | None,
) -> Markup:
    if not points:
        return Markup("")
    slot = width / len(points)
    # A gap between bars, unless they are too thin to spare it.
    bar = slot * 0.8 if slot >= 2 else slot
    marked = [highlight is not None and highlight[0] <= point.day <= highlight[1] for point in points]
    parts = []
    if any(marked):
        first = marked.index(True)
        parts.append(Markup('<rect class="highlight-band" x="{}" y="{}" width="{}" height="{}"/>').format(
            _number(left + first * slot), _number(baseline - height), _number(sum(marked) * slot), _number(height)))
    for index, (point, inside) in enumerate(zip(points, marked, strict=True)):
        x = _number(left + index * slot + (slot - bar) / 2)
        if point.value is None:
            parts.append(Markup('<rect class="no-data" x="{}" y="{}" width="{}" height="{}"/>').format(
                x, _number(baseline - height), _number(bar), _number(height)))
            continue
        # A day without errors stays visible as a thin line, so it is not taken for a day without data.
        size = max(point.value / top * height, 1)
        classes = "bar" + ("" if point.value else " bar-zero") + (" bar-highlight" if inside else "")
        title = Markup("")
        if format_day is not None:
            title = Markup("<title>{}: {}</title>").format(format_day(point.day), point.value)
        parts.append(Markup('<rect class="{}" x="{}" y="{}" width="{}" height="{}">{}</rect>').format(
            classes, x, _number(baseline - size), _number(bar), _number(size), title))
    return Markup("").join(parts)


def _marks(points: Sequence[Point], marks: Sequence[Label], width: float, baseline: float) -> Markup:
    if not points:
        return Markup("")
    index = {point.day: number for number, point in enumerate(points)}
    slot = width / len(points)
    parts = []
    taken: list[list[tuple[float, float]]] = [[] for _ in _LABEL_ROWS]
    for mark in sorted((mark for mark in marks if mark.day in index), key=lambda mark: mark.day):
        x = _LEFT + (index[mark.day] + 0.5) * slot
        # Words on the right half end at their line, or they would leave the picture.
        end = x > _LEFT + width / 2
        length = len(mark.text) * _CHARACTER
        span = (x - 4 - length, x - 4) if end else (x + 4, x + 4 + length)
        number = next((n for n, used in enumerate(taken)
                       if all(span[1] <= low or span[0] >= high for low, high in used)), None)
        top, words = _TOP, Markup("")
        if number is not None:
            taken[number].append(span)
            row = _LABEL_ROWS[number]
            top = row + 4
            words = Markup('<text class="marker-label" x="{}" y="{}" text-anchor="{}">{}</text>').format(
                _number(x - 4 if end else x + 4), row, "end" if end else "start", mark.text)
        parts.append(Markup(
            '<line class="marker marker-{}" x1="{}" x2="{}" y1="{}" y2="{}"><title>{}</title></line>'
        ).format(mark.kind.value, _number(x), _number(x), top, baseline, mark.text) + words)
    return Markup("").join(parts)


def _day_label(x: int, anchor: str, text: str) -> Markup:
    return Markup('<text class="axis-label" x="{}" y="{}" text-anchor="{}">{}</text>').format(
        x, _HEIGHT - 8, anchor, text)


def _round_step(least: float) -> int:
    """The first of 1, 2, 5, 10, 20, 50... that is at least `least`."""
    scale = 1
    while True:
        for factor in (1, 2, 5):
            if factor * scale >= least:
                return factor * scale
        scale *= 10


def _number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")
