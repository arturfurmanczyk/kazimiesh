"""The home page: what waits for the owner, what is under way, the applications and the last days."""

from __future__ import annotations

from datetime import UTC, timedelta

from fastapi import FastAPI, Request
from starlette.responses import HTMLResponse

from kazimiesh.core.types import Card, CardStatus
from kazimiesh.core.words import day as written_day
from kazimiesh.growth.types import Idea, IdeaStatus
from kazimiesh.web import story
from kazimiesh.web.panel import Panel
from kazimiesh.web.place import place_of
from kazimiesh.web.routes.ideas import idea_title
from kazimiesh.web.texts import text
from kazimiesh.web.timeline import by_day
from kazimiesh.web.titles import Title, title

_DAYS = 3  # of the history
_EVENTS = 300  # more than three days ever hold
_UNDER_WAY = (CardStatus.IN_REPAIR, CardStatus.MEASURING)
# A closed card has nothing left to press here, so its failed release is recalled only for some time.
_RECALLED = timedelta(days=14)


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/")
    async def home(request: Request):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        language, every = panel.language_of(request), list(panel.cards.list())
        waiting = [_shown(panel, language, card) for card in _by_age(every) if panel.waits(card)]
        # A finished change is one answer away from the application, so it goes first.
        waiting.sort(key=lambda item: item["finished"] is None)
        running = [card for card in every if card.status in _UNDER_WAY and not panel.waits(card) or _left_broken(panel, card)]
        placed = [_shown(panel, language, card) | place_of(panel, card)._asdict() for card in reversed(_by_age(running))]
        placed.sort(key=lambda item: item["why"] is None)  # what needs help first
        shared = {
            "area": "today",
            "notice": panel.take_notice(request),
            "headline": _headline(language, len(waiting)),
            "waiting": waiting,
            "running": placed,
            "stopped": any(item["why"] for item in placed),
        }
        ideas = [_idea(panel, language, idea) for idea in panel.ideas_waiting()]
        shared["ideas"] = ideas
        if ideas:
            # Cards have a sentence of their own; together with ideas only the number is said.
            shared["headline"] = text(language, "idea.waiting_all", count=len(waiting) + len(ideas))
        shared["ideas_running"] = _ideas_running(panel, language)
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
            projects=[_project(panel, language, app_id, every) | marks
                      for app_id, marks in panel.groups_of(panel.app_ids(every)).items()],
            next_diagnosis=panel.moment_of(language, panel.next_run("week")) if projects.settings.apps else None,
            days=story.days(panel, language, [event for _, events in days for event in events]),
            spent=panel.money(language, projects.spent_usd(now)),
            limit=panel.money(language, projects.settings.monthly_limit_usd),
        )


def _left_broken(panel: Panel, card: Card) -> bool:
    """Whether the card closed, as when a fix made things worse, but taking the fix back has just failed."""
    if card.status != CardStatus.CLOSED or place_of(panel, card).why is None:
        return False
    _, failed_at = panel.desk.work(card).changes[0].steps[-1]
    return panel.clock() - failed_at < _RECALLED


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


def _idea(panel: Panel, language: str, idea: Idea) -> dict[str, object]:
    return {
        "id": idea.id,
        "title": idea_title(idea),
        "app": panel.app_name(idea.app_id),
        "since": written_day(language, idea.created_at.astimezone(panel.zone).date()),
        "state": panel.idea_state(idea),
        "gist": idea.draft.proposal if idea.draft else None,
    }


def _ideas_running(panel: Panel, language: str) -> list[dict[str, object]]:
    """The ideas that are on their way, and stopped ones that ask nothing; those that ask stand above."""
    if panel.ideas is None:
        return []
    found = []
    for idea in reversed(panel.ideas.list()):
        if panel.idea_waits(idea):
            continue
        if idea.status in (IdeaStatus.BUILDING, IdeaStatus.MEASURING):
            found.append(_idea(panel, language, idea))
        elif _left_half_way(panel, idea):
            # Its own state says "finished", which would hide that help is needed.
            found.append(_idea(panel, language, idea) | {"state": "idea.build.state.failed"})
    return found


def _left_half_way(panel: Panel, idea: Idea) -> bool:
    """As `_left_broken`: the idea is over, but taking its change back has just failed."""
    build = panel.desk.build(idea) if panel.desk and idea.status == IdeaStatus.CLOSED else None
    if build is None or build.state != "failed" or build.change is None:
        return False
    return panel.clock() - build.change.steps[-1][1] < _RECALLED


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
