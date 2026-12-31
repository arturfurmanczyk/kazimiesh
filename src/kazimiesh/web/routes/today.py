"""The home page: what waits for the owner, what is under way, the applications and the last days."""

from __future__ import annotations

from datetime import UTC, timedelta

from fastapi import FastAPI, Request
from starlette.responses import HTMLResponse

from kazimiesh.core.changes import ReleaseStep
from kazimiesh.core.types import Card, CardStatus
from kazimiesh.core.words import day as written_day
from kazimiesh.web import story
from kazimiesh.web.panel import Panel
from kazimiesh.web.texts import text
from kazimiesh.web.timeline import by_day
from kazimiesh.web.titles import Title, title

_DAYS = 3  # of the history
_EVENTS = 300  # more than three days ever hold
_UNDER_WAY = (CardStatus.IN_REPAIR, CardStatus.MEASURING)


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/")
    async def home(request: Request):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        language, every = panel.language_of(request), list(panel.cards.list())
        waiting = [_shown(panel, language, card) for card in _by_age(every) if panel.waits(card)]
        # A finished change is one answer away from the application, so it goes first.
        waiting.sort(key=lambda item: item["finished"] is None)
        running = [card for card in every if card.status in _UNDER_WAY and not panel.waits(card)]
        placed = [_shown(panel, language, card) | place_of(panel, card) for card in reversed(_by_age(running))]
        placed.sort(key=lambda item: item["why"] is None)  # what needs help first
        shared = {
            "area": "today",
            "notice": panel.take_notice(request),
            "headline": _headline(language, len(waiting)),
            "waiting": waiting,
            "running": placed,
            "stopped": any(item["why"] for item in placed),
        }
        if panel.projects is not None:
            return projects_page(request, language, every, shared)
        seen = {item["card"].id for item in waiting} | {card.id for card in running}
        others = [_shown(panel, language, card) for card in reversed(_by_age(every)) if card.id not in seen]
        return panel.page(request, "list.html", others=others, **shared)

    def projects_page(request: Request, language: str, every: list[Card], shared: dict) -> HTMLResponse:
        now, projects = panel.clock(), panel.projects
        days = by_day(projects.history(panel.zone, limit=_EVENTS).events)[:_DAYS]
        return panel.page(
            request, "projects.html", **shared,
            projects=[_project(panel, language, app_id, every) for app_id in panel.app_ids(every)],
            next_diagnosis=panel.moment_of(language, panel.next_run("week")) if projects.settings.apps else None,
            days=story.days(panel, language, [event for _, events in days for event in events]),
            spent=panel.money(language, projects.spent_usd(now)),
            limit=panel.money(language, projects.settings.monthly_limit_usd),
        )


def _by_age(cards: list[Card]) -> list[Card]:
    return sorted(cards, key=lambda card: (card.created_at, card.id))


def _headline(language: str, count: int) -> str:
    if count == 0:
        return text(language, "list.nothing")
    # Polish has a form of its own for 2-4, 22-24 and so on, but not for 12-14.
    few = count % 10 in (2, 3, 4) and count % 100 not in (12, 13, 14)
    return text(language, f"today.waiting_{'one' if count == 1 else 'few' if few else 'many'}", count=count)


def _shown(panel: Panel, language: str, card: Card) -> dict[str, object]:
    """A card with its plain title, as both forms of the page show it."""
    problem = panel.problem_of(card.draft.problem_id) if panel.problem_of else None
    shown = panel.view(language, card)
    change = shown["finished"]
    return shown | {
        # Without its problem there is nothing to make a plain title of.
        "title": title(card.draft.cause, problem.key, language) if problem else Title(text(language, "card.number", id=card.id), ""),
        "app": panel.app_name(card.app_id) if panel.projects else card.app_id,
        "since": panel.moment_of(language, change.saved_at) if change
        else written_day(language, card.created_at.astimezone(panel.zone).date()),
    }


def place_of(panel: Panel, card: Card) -> dict[str, object]:
    """Where an approved card stands on its path. `why` names the text of what stopped it there."""

    def at(step: str, why: str | None = None) -> dict[str, object]:
        return {"step": step, "tone": "stopped" if why else "run", "why": why}

    work = panel.desk.work(card) if panel.desk else None
    newest = work.changes[0] if work and work.changes else None
    released = bool(card.release_version or card.release_day)
    if newest is not None and newest.last_step == ReleaseStep.FAILED:
        # Taking back can fail after the release was saved on the card. A release by hand that
        # followed a failed one leaves no healthy step, and then the card is right.
        if not released or any(step == ReleaseStep.HEALTHY for step, _ in newest.steps):
            return at("release", "today.release_stopped")
    if card.status == CardStatus.MEASURING:
        return at("measure")
    if released or (newest is not None and not newest.over):
        return at("release")
    if work is not None and work.state == "stopped":
        return at("fix", f"repair.{work.reason}")
    # The workshop writes again by itself only after a change that main has overtaken.
    if work is not None and work.state == "ready" and newest is not None and not newest.outdated:
        return at("fix", "today.change_over")
    return at("fix")


def _project(panel: Panel, language: str, app_id: str, every: list[Card]) -> dict[str, object]:
    shown = panel.project_of(language, app_id, every, panel.clock())
    state = panel.state_of(app_id)
    under_way = any(card.app_id == app_id and card.status in _UNDER_WAY and not panel.waits(card) for card in every)
    # The days of the downloads are cut in UTC, as in the chart.
    yesterday = panel.clock().astimezone(UTC).date() - timedelta(days=1)
    return shown | {
        # Good news only when there is nothing else to say.
        "state": "running" if state == "good" and under_way else None if state == "good" and shown["waiting"] else state,
        "chart": story.small_chart(panel, language, app_id),
        "yesterday": panel.projects.app_errors(app_id, yesterday, 1).points[-1].value,
    }
