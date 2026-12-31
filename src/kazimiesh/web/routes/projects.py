"""The page of one application, and the switches the owner has for it."""

from __future__ import annotations

import re
from collections.abc import Callable

from fastapi import FastAPI, Request

from kazimiesh.changes.desk import reason_text
from kazimiesh.core.db import read_utc
from kazimiesh.core.own import LIMIT_USD
from kazimiesh.core.words import day as written_day
from kazimiesh.web.panel import KNOWN_STOPS, Panel
from kazimiesh.web.security import Refused, local_path
from kazimiesh.web.texts import text

_APP_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/projects/{app_id}")
    async def project_page(request: Request, app_id: str):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        every = list(panel.cards.list())
        own = [card for card in every if card.app_id == app_id]
        if not _APP_ID.fullmatch(app_id) or (panel.projects.app(app_id) is None and not own):
            raise Refused(404, "error.no_project")
        language, now = panel.language_of(request), panel.clock()
        day = lambda value: written_day(language, value)  # noqa: E731
        waiting = [
            {"name": panel.name_of(language, item.problem), "why": item.why,
             "day": item.day and day(item.day)}
            for item in panel.projects.queue(app_id, now)
        ]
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
        months = [
            {"month": item.month, "diagnosis": panel.money(language, item.diagnosis_usd),
             "workshop": panel.money(language, item.workshop_usd), "total": panel.money(language, item.total_usd)}
            for item in panel.projects.months(app_id)
        ]
        week = panel.next_run("week")
        return panel.page(
            request, "project.html", area="project", app_id=app_id, project=panel.project_of(language, app_id, every, now),
            groups=panel.grouped(language, own), waiting=waiting, downloads=downloads, diagnoses=diagnoses,
            repairs=repairs, runs=runs, weeks=weeks, months=months, common=panel.projects.settings,
            limit=panel.money(language, panel.projects.settings.monthly_limit_usd),
            own_limit=panel.money(language, LIMIT_USD), automation=panel.projects.automation(app_id),
            zone=panel.zone.key, night=panel.hour_of(panel.next_run("night")), diagnosis_at=panel.hour_of(week),
            diagnosis_day=week.astimezone(panel.zone).weekday(), notice=panel.take_notice(request),
        )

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
        return panel.redirect(f"/projects/{app_id}")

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
