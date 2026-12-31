"""The home page: the applications, or without them the cards."""

from __future__ import annotations

from fastapi import FastAPI, Request
from starlette.responses import HTMLResponse

from kazimiesh.core.types import CardStatus
from kazimiesh.web.panel import Panel


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/")
    async def home(request: Request):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        if panel.projects is not None:
            return projects_page(request)
        groups = panel.grouped(panel.language_of(request), panel.cards.list())
        return panel.page(request, "list.html", groups=groups, notice=panel.take_notice(request),
                          nothing_waits=not any(status in ("change", CardStatus.OPEN) for status, _ in groups))

    def projects_page(request: Request) -> HTMLResponse:
        language, now = panel.language_of(request), panel.clock()
        every = list(panel.cards.list())
        configured = [app.id for app in panel.projects.settings.apps]
        # Cards of an application that left the settings must stay reachable.
        ids = configured + sorted({card.app_id for card in every} - set(configured))
        shown = [panel.project_of(language, app_id, every, now) for app_id in ids]
        return panel.page(request, "projects.html", projects=shown, notice=panel.take_notice(request),
                          nothing_waits=not any(item["waiting"] for item in shown),
                          spent=panel.money(language, panel.projects.spent_usd(now)),
                          limit=panel.money(language, panel.projects.settings.monthly_limit_usd))
