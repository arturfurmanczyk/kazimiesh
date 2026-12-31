"""What happened in all applications, in one line through time."""

from __future__ import annotations

from fastapi import FastAPI, Request

from kazimiesh.web.panel import Panel


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/history")
    async def history_page(request: Request):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        return panel.page(request, "history.html", area="history", notice=panel.take_notice(request))
