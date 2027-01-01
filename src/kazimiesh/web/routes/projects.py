"""The page of one application in tabs, and the switches the owner has for it."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC
from urllib.parse import quote

from fastapi import FastAPI, Request

from kazimiesh.changes.desk import reason_text
from kazimiesh.core.db import read_utc
from kazimiesh.core.own import LIMIT_USD
from kazimiesh.core.types import Card, CardStatus, Verdict
from kazimiesh.core.words import day as written_day
from kazimiesh.web import story
from kazimiesh.web.panel import KNOWN_STOPS, Panel
from kazimiesh.web.place import place_of, state_of
from kazimiesh.web.routes.ideas import expectation
from kazimiesh.web.security import Refused, local_path
from kazimiesh.web.texts import text
from kazimiesh.web.titles import Title, title

_APP_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
# The loud colour only where the owner is asked.
_TONES = {"change": "turn", CardStatus.OPEN: "turn", CardStatus.IN_REPAIR: "run", CardStatus.MEASURING: "run"}
# The shared words of these states are those of a heading, about many cards.
_ONE_CARD = {"change": "project.change_waits", CardStatus.LATER: "past.later", CardStatus.REJECTED: "past.no",
             CardStatus.CLOSED: "project.card_closed"}
_VERDICT_TONES = {Verdict.HELPED: "good", Verdict.WORSE: "bad"}


# The tabs in their order. The first one has the address of the project itself.
CARDS, PROBLEMS, HISTORY, COSTS, SETTINGS = _TABS = ("cards", "problems", "history", "costs", "settings")
IDEAS = "ideas"  # shown only when the panel has ideas


def _address(app_id: str, tab: str) -> str:
    return f"/projects/{app_id}" + ("" if tab == CARDS else f"/{tab}")


def add(app: FastAPI, panel: Panel) -> Callable:
    """Add the tabs of a project, and give back `show`, which draws one under the shared head."""
    shown_tabs = (CARDS, IDEAS, *_TABS[1:]) if panel.ideas else _TABS

    def show(request: Request, app_id: str, tab: str, values_of: Callable[[str, list[Card]], dict[str, object]],
             status: int = 200):
        """One tab under the head that all of them share. `values_of` is asked only about a known application."""
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        every = list(panel.cards.list())
        own = [card for card in every if card.app_id == app_id]
        known = own or (panel.ideas and any(idea.app_id == app_id for idea in panel.ideas.list()))
        if not _APP_ID.fullmatch(app_id) or (panel.projects.app(app_id) is None and not known):
            raise Refused(404, "error.no_project")
        language, now = panel.language_of(request), panel.clock()
        project = panel.project_of(language, app_id, every, now)
        return panel.page(
            request, f"project_{tab}.html", status, area="project", app_id=app_id, project=project, tab=tab,
            tabs=[(text(language, f"project.tab_{name}"), _address(app_id, name), name == tab) for name in shown_tabs],
            chart=story.app_chart(panel, language, app_id) if project["good"] else None,
            chart_label=text(language, "chart.errors_of", app=project["name"]),
            notice=panel.take_notice(request), **values_of(language, own),
        )

    @app.get("/projects/{app_id}")
    async def project_cards(request: Request, app_id: str):
        def values(language: str, own: list[Card]) -> dict[str, object]:
            titles = panel.projects.titles([card.id for card in own], language)
            rows = [card_row(language, group, item, titles.get(item["card"].id))
                    for group, items in panel.grouped(language, own) for item in items]
            return {"cards": rows, "counts": Counter(row["state"] for row in rows)}

        return show(request, app_id, CARDS, values)

    @app.get("/projects/{app_id}/problems")
    async def project_problems(request: Request, app_id: str):
        def values(language: str, own: list[Card]) -> dict[str, object]:
            return {"waiting": [
                {"title": title(None, item.problem.key, language).text, "name": panel.name_of(language, item.problem),
                 "why": item.why, "day": item.day and written_day(language, item.day)}
                for item in panel.projects.queue(app_id, panel.clock())
            ]}

        return show(request, app_id, PROBLEMS, values)

    @app.get("/projects/{app_id}/history")
    async def project_history(request: Request, app_id: str):
        def values(language: str, own: list[Card]) -> dict[str, object]:
            before = request.query_params.get("before")
            try:
                page = panel.projects.history(panel.zone, app_id=app_id, before=before)
            except ValueError:
                page = None
            if page is None or (before and not page.events):
                # An address somebody changed or cut: the newest page is a fair answer.
                before = None
                page = panel.projects.history(panel.zone, app_id=app_id)
            here = _address(app_id, HISTORY)
            return {
                "days": story.days(panel, language, page.events, app_names=False),
                "older": page.older and f"{here}?before={quote(page.older)}",
                "newest": here if before is not None else None,
                **work_of(language, app_id),
            }

        return show(request, app_id, HISTORY, values)

    @app.get("/projects/{app_id}/costs")
    async def project_costs(request: Request, app_id: str):
        def values(language: str, own: list[Card]) -> dict[str, object]:
            months = panel.projects.months(app_id)
            return {"has_ideas": any(item.ideas_usd for item in months), "months": [
                {"month": item.month, "diagnosis": panel.money(language, item.diagnosis_usd),
                 "workshop": panel.money(language, item.workshop_usd), "total": panel.money(language, item.total_usd),
                 "ideas": panel.money(language, item.ideas_usd)}
                for item in months
            ]}

        return show(request, app_id, COSTS, values)

    @app.get("/projects/{app_id}/settings")
    async def project_settings(request: Request, app_id: str):
        def values(language: str, own: list[Card]) -> dict[str, object]:
            week = panel.next_run("week")
            return {
                **profile_of(language, app_id),
                "common": panel.projects.settings, "automation": panel.projects.automation(app_id),
                "limit": panel.money(language, panel.projects.settings.monthly_limit_usd),
                "own_limit": panel.money(language, LIMIT_USD), "zone": panel.zone.key,
                "night": panel.hour_of(panel.next_run("night")), "diagnosis_at": panel.hour_of(week),
                "diagnosis_day": week.astimezone(panel.zone).weekday(),
            }

        return show(request, app_id, SETTINGS, values)

    def profile_of(language: str, app_id: str) -> dict[str, object]:
        """The goal, the paths and the level of one part, and what is not seen of it."""
        app_settings = panel.projects.app(app_id)
        if app_settings is None:
            return {"profile": None, "unseen": []}
        profile = panel.projects.settings.profile_of(app_id)
        seen = {"errors": app_settings.watched, "code": app_settings.has_code,
                "paths": panel.projects.sees_paths(app_id, panel.clock().astimezone(UTC).date())}
        shown = None
        if profile is not None:
            shown = {
                "name": profile.name, "goal": profile.goal,
                "limit": panel.money(language, profile.monthly_limit_usd),
                "target": profile.target and f"{panel.app_name(profile.target_app)}: "
                + expectation(language, profile.target, profile.target_app, profile),
                "paths": [(path.id, " → ".join(path.steps)) for path in profile.paths if path.app_id == app_id],
                "actions": [action for part, action in profile.actions if part == app_id],
                "metrics": [metric.id for metric in profile.metrics if metric.app_id == app_id],
            }
        return {"profile": shown, "unseen": [name for name, found in seen.items() if not found]}

    def card_row(language: str, group: str, item: dict, named: Title | None) -> dict[str, object]:
        """A card as a row of the list. `group` is its state, or "change" when a finished change waits."""
        card, result = item["card"], item["record"].result
        state, tone = _ONE_CARD.get(group, f"status.{group}"), _TONES.get(group, "")
        if group == CardStatus.CLOSED and result:
            state, tone = f"verdict.{result.verdict}", _VERDICT_TONES.get(result.verdict, "")
        stopped = place_of(panel, card).why is not None
        if stopped or card.status in (CardStatus.IN_REPAIR, CardStatus.MEASURING):
            state, tone = state_of(panel, card)
        release = None
        moves_on = group == CardStatus.IN_REPAIR and not stopped
        if moves_on and card.release_version:
            release = text(language, "release.waits_version", version=card.release_version)
        elif moves_on and card.release_day:
            release = text(language, "release.waits_day", day=item["dates"]["release_day"])
        change = f"/changes/{item['finished'].change.commit}" if item["finished"] else ""
        return {
            "href": f"/cards/{card.id}{change}", "title": named.text if named else item["title"],
            "technical": panel.name_of(language, panel.problem_of(item["draft"].problem_id)), "id": card.id, "draft": item["draft"],
            "day": written_day(language, card.created_at.astimezone(panel.zone).date()),
            "state": text(language, state), "tone": tone, "release": release,
            "reminder": item["waited"] and text(language, item["reminder"], days=item["waited"]),
            "verdict": result and (stopped or group != CardStatus.CLOSED) and text(language, f"verdict.{result.verdict}"),
        }

    def work_of(language: str, app_id: str) -> dict[str, object]:
        """The downloads and runs with their numbers and codes, which the sentences of the history leave out."""
        day = lambda value: written_day(language, value)  # noqa: E731
        downloads = [
            {"at": panel.moment_of(language, item.at), "item": item,
             "first": item.first_day and day(item.first_day), "last": item.last_day and day(item.last_day),
             "reason": item.error and panel.fetch_reason(language, item.error)}
            for item in panel.projects.downloads(app_id)
        ]
        diagnoses = [
            {"at": panel.moment_of(language, read_utc(row["started_at"])), "name": panel.name_of(language, problem),
             "outcome": outcome_of(language, row["reason"]), "card_id": row["card_id"]}
            for row, problem in panel.projects.diagnoses(app_id)
        ]
        repairs = [
            {"at": panel.moment_of(language, read_utc(row["started_at"])), "card_id": row["card_id"],
             "attempts": row["attempts"], "outcome": repair_outcome(language, row["reason"])}
            for row in panel.projects.repairs(app_id)
        ]
        runs = [
            {"job": row["job"], "at": panel.moment_of(language, read_utc(row["started_at"])),
             "ended": row["finished_at"] is not None, "failure": row["failure"]}
            for row in panel.projects.scheduled_runs()
        ]
        weeks = [
            {"at": panel.moment_of(language, read_utc(row["slot"])), "failure": row["failure"]}
            for row in panel.projects.weeks(app_id)
        ]
        return {"downloads": downloads, "diagnoses": diagnoses, "repairs": repairs, "runs": runs, "weeks": weeks}

    async def switch(request: Request, app_id: str, name: str, save: Callable[[bool, dict[str, str]], str]):
        """Save one yes or no about an application of the settings; `save` gives the notice."""
        changed = await panel.change(request)
        if changed is None:
            return panel.redirect(f"/login?next={local_path(request.url.path.rsplit('/', 1)[0])}&lost=1")
        session, form = changed
        if panel.projects.app(app_id) is None:
            raise Refused(404, "error.no_project")
        value = {"yes": True, "no": False}.get(form.get(name, ""))
        session.notice = ("notice.bad_input" if value is None else save(value, form), {})
        tab = form.get("tab")
        return panel.redirect(_address(app_id, tab if tab in shown_tabs else CARDS))

    @app.post("/projects/{app_id}/pause")
    async def pause_project(request: Request, app_id: str):
        def save(paused: bool, form: dict[str, str]) -> str:
            panel.projects.set_pause(app_id, paused, panel.clock())
            return "notice.paused" if paused else "notice.goes_on"

        return await switch(request, app_id, "paused", save)

    @app.post("/projects/{app_id}/automation")
    async def switch_automation(request: Request, app_id: str):
        def save(on: bool, form: dict[str, str]) -> str:
            return panel.projects.switch_automation(app_id, on, form.get("seen", ""), panel.clock())

        return await switch(request, app_id, "on", save)

    def outcome_of(language: str, reason: str | None) -> str:
        if reason is None:
            return text(language, "runs.not_ended")
        if reason.startswith("card_"):
            return text(language, "runs.card")
        return text(language, f"stats.reason.{reason}") if reason in KNOWN_STOPS else reason

    def repair_outcome(language: str, reason: str | None) -> str:
        if reason is None:
            return text(language, "runs.not_ended")
        if reason == "ready":
            return text(language, "stats.ready")
        return f"{text(language, f'repair.{reason_text(reason)}')} ({reason})"

    return show
