"""The history and the charts in the words of the reader, the same on every screen.

`timeline` and `series` give facts and `charts` draws; here they get names, dates and sentences.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, date, timedelta

from markupsafe import Markup

from kazimiesh.core.types import ProblemKind
from kazimiesh.core.words import day as written_day
from kazimiesh.web import charts
from kazimiesh.web.panel import Panel
from kazimiesh.web.routes.ideas import idea_title
from kazimiesh.web.series import MarkKind, Series
from kazimiesh.web.texts import text
from kazimiesh.web.timeline import Event, Kind, by_day


def days(panel: Panel, language: str, events: Iterable[Event], *, app_names: bool = True,
         card_names: bool = True) -> list[dict[str, object]]:
    """The events as `ui.timeline` of parts.html takes them.

    A page about one application or one card switches off the names it already has at its top.
    """
    events = list(events)
    titles = panel.projects.titles({event.card_id for event in events if event.card_id}, language) if card_names else {}
    ideas = {}
    if panel.ideas and any(event.idea_id for event in events):
        # Only those that can be read: a link to another would end on a page of an error.
        ideas = {idea.id: idea_title(idea) for idea in panel.ideas.list()}
    today = panel.clock().astimezone(panel.zone).date()
    return [{"label": day_name(language, day, today),
             "entries": [_entry(panel, language, event, titles, ideas, app_names, card_names) for event in found]}
            for day, found in by_day(events)]


def day_name(language: str, day: date, today: date) -> str:
    if day == today:
        return text(language, "day.today")
    if day == today - timedelta(days=1):
        return text(language, "day.yesterday")
    return written_day(language, day)


def _entry(panel: Panel, language: str, event: Event, titles: dict, ideas: dict[int, str], app_names: bool,
           card_names: bool) -> dict[str, object]:
    about = []
    if app_names:
        ids = event.data["apps"] if event.kind == Kind.DATA else (event.app_id,) if event.app_id else ()
        about.append(", ".join(panel.app_name(app_id) for app_id in ids))
    if event.card_id in titles:
        about.append(titles[event.card_id].text)
    if card_names and event.idea_id in ideas:
        about.append(ideas[event.idea_id])
    timeless = event.kind == Kind.QUIET or event.data.get("date_only")
    return {
        "text": sentence(panel, language, event),
        "detail": ": ".join(part for part in about if part),
        "time": "" if timeless else panel.hour_of(event.at),
        "tone": "quiet" if event.kind == Kind.QUIET else "" if event.tone == "plain" else event.tone.value,
        "href": f"/cards/{event.card_id}" if event.card_id
        else f"/ideas/{event.idea_id}" if event.idea_id in ideas else "",
    }


def sentence(panel: Panel, language: str, event: Event) -> str:
    """What happened, without the name of the application or the title of the card."""
    data = event.data

    idea_id = getattr(event, "idea_id", None)

    def say(key: str, **values: object) -> str:
        if idea_id:
            key, values = f"idea_{key}", values | {"idea": idea_id}
        return text(language, f"event.{key}", **values)

    match event.kind:
        case Kind.DATA:
            return say("data_rejected", rejected=data["rejected"]) if data["rejected"] else say("data")
        case Kind.DATA_FAILED:
            return say("data_failed", reason=panel.fetch_reason(language, data["code"]))
        case Kind.QUIET:
            return say("quiet", nights=data["nights"], first=written_day(language, data["first"]),
                       last=written_day(language, data["last"]))
        case Kind.DIAGNOSIS:
            if data["failure"] == "no_data":
                return say("diagnosis_no_data")
            if data["failure"]:
                return say("diagnosis_failed")
            return say("diagnosis", problems=data["problems"], cards=data["cards"],
                       cost=panel.money(language, data["cost_usd"]))
        case Kind.DECISION:
            kind = "auto" if data["automatic"] else data["decision"]
            return say(f"decision_{kind}", card=event.card_id)
        case Kind.CHANGE:
            passed = data["tests_passed"] and data["review_passed"]
            return say("change" if passed else "change_failed", card=event.card_id)
        case Kind.ORDER:
            return say(f"order_{data['order']}", card=event.card_id)
        case Kind.RELEASE_STEP:
            return say("step", card=event.card_id, step=text(language, f"step.{data['step']}"))
        case Kind.RELEASE:
            if data["version"]:
                return say("release_version", card=event.card_id, version=data["version"])
            return say("release", card=event.card_id)
        case Kind.VERDICT:
            return say("verdict", card=event.card_id, verdict=text(language, f"verdict.{data['verdict']}"))
        case Kind.PAUSE:
            return say("paused" if data["paused"] else "resumed")
        case Kind.AUTOMATION:
            if data["by"] == "failure":
                return say("automation_failed")
            return say("automation_on" if data["on"] else "automation_off")
        case Kind.CARD:
            return say("card", card=event.card_id)


def small_chart(panel: Panel, language: str, app_id: str) -> Markup:
    """The errors of an application in the last 30 days, for a list."""
    found = panel.projects.app_errors(app_id, _yesterday(panel))
    label = text(language, "chart.errors_of", app=panel.app_name(app_id))
    return charts.sparkline(found.points, label=f"{label}. {_description(language, found)}")


def app_chart(panel: Panel, language: str, app_id: str, days: int = 30) -> Markup:
    found = panel.projects.app_errors(app_id, _yesterday(panel), days)
    return _large(language, found, text(language, "chart.errors_of", app=panel.app_name(app_id)))


def card_chart(panel: Panel, language: str, card_id: int, days: int = 30) -> Markup:
    """The problem of a card, day by day; LookupError when there is no such card."""
    found = panel.projects.card_errors(card_id, _yesterday(panel), days)
    return _large(language, found, text(
        language, "chart.repeated" if found.kind == ProblemKind.REPEATED_WORK else "chart.errors"))


def _yesterday(panel: Panel) -> date:
    # The downloads cut days in UTC, whatever zone the reader has. Today is never complete.
    return panel.clock().astimezone(UTC).date() - timedelta(days=1)


def _large(language: str, found: Series, label: str) -> Markup:
    marks = [charts.Label(mark.day, _mark_name(language, mark), mark.kind) for mark in found.marks]
    return charts.chart(found.points, label=label, description=_description(language, found), marks=marks,
                        format_day=lambda day: written_day(language, day))


def _mark_name(language: str, mark) -> str:
    name = f"mark.{mark.kind}" + (f"_{mark.decision}" if mark.kind == MarkKind.DECISION else "")
    return text(language, name, card=mark.card_id)


def _description(language: str, found: Series) -> str:
    counted = charts.summary(found.points)
    if counted.peak is None:
        return text(language, "chart.no_data")
    return text(language, "chart.description", total=counted.total, peak=counted.peak,
                day=written_day(language, counted.peak_day), missing=counted.missing)
