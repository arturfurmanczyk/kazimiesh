"""What happened in all applications, in one line through time."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import FastAPI, Request

from kazimiesh.web import story
from kazimiesh.web.panel import Panel
from kazimiesh.web.security import Refused


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/history")
    async def history_page(request: Request):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        if panel.projects is None:
            return panel.page(request, "history.html", area="history", notice=panel.take_notice(request),
                              days=[], filters=[], chosen=None, older=None, newest=None)
        known = panel.app_ids(list(panel.cards.list()))
        chosen = request.query_params.get("app") or None
        if chosen is not None and chosen not in known:
            raise Refused(404, "error.no_project")
        before = request.query_params.get("before") or None
        try:
            page = panel.projects.history(panel.zone, app_id=chosen, before=before)
        except ValueError:
            # A cut or changed address: the newest page is always a good answer.
            return panel.redirect(_address(chosen))
        return panel.page(
            request, "history.html", area="history", notice=panel.take_notice(request),
            filters=[(app_id, panel.app_name(app_id), _address(app_id)) for app_id in known],
            days=story.days(panel, panel.language_of(request), page.events, app_names=chosen is None),
            chosen=chosen,
            older=page.older and _address(chosen, page.older),
            newest=_address(chosen) if before else None,
        )


def _address(app_id: str | None, before: str | None = None) -> str:
    asked = {name: value for name, value in (("app", app_id), ("before", before)) if value}
    return "/history" + ("?" + urlencode(asked) if asked else "")
