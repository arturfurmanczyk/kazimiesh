"""The web panel. Pages are made on the server and work without JavaScript.

Every route is `async`, so the card store is only ever called from the thread of the
event loop: an SQLite connection refuses to be used from another one.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, PlainTextResponse, Response

from kazimiesh.analytics.report import Filters
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.core.contracts import CardStore
from kazimiesh.core.types import Problem
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.web.config import DEMO_MARK, WebConfig
from kazimiesh.web.panel import Panel
from kazimiesh.web.projects import Projects
from kazimiesh.web.routes import cards as card_routes
from kazimiesh.web.routes import changes, history, ideas as idea_routes, score, signin, today
from kazimiesh.web.routes import projects as project_routes
from kazimiesh.web.security import Refused
from kazimiesh.web.texts import FILES, text

__all__ = ["WebConfig", "create_app"]

log = logging.getLogger(__name__)

_STATIC = Path(__file__).parent / "static"
_HEADERS = {
    # No scripts at all: default-src 'none' refuses them, also ones slipped into a text.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; font-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def create_app(
    cards: CardStore,
    config: WebConfig,
    clock: Callable[[], datetime],
    *,
    problem_of: Callable[[int], Problem | None] | None = None,
    desk: ChangeDesk | None = None,
    analytics: Callable[[Filters], dict] | None = None,
    projects: Projects | None = None,
    ideas: SqliteIdeas | None = None,
) -> FastAPI:
    """Build the panel. `desk` gives the changes of the workshop; without it there are none.

    `problem_of` gives the problem of a card by its id. With it a card is named after
    the operation and error, and its promise is written in the right unit. With `projects`
    the home page lists the applications and each has a page; without it, it lists the cards.
    `ideas` adds the owner's ideas to those pages, so it works only together with `projects`.
    """
    # A slash redirect would take its address from the Host header, which anybody can set.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    panel = Panel(cards, config, clock, problem_of=problem_of, desk=desk, analytics=analytics, projects=projects,
                  ideas=ideas)
    # Sent as one file, though every area writes its own.
    stylesheet = "\n".join((_STATIC / f"{name}.css").read_text(encoding="utf-8") for name in FILES)
    fonts = {path.name: path.read_bytes() for path in (_STATIC / "fonts").glob("*.woff2")}

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Without Secure, the cookie may only ever travel to this computer.
        local_only = not panel.config.secure_cookies and request.url.path != "/health"
        mark = f"{DEMO_MARK}\n" if panel.config.demo else ""
        if local_only and request.url.hostname != "localhost":
            response: Response = PlainTextResponse(f"{mark}Open this panel as http://localhost", 403)
        else:
            try:
                response = await call_next(request)
            except Exception as error:
                # Only the class name: the message may quote a card.
                log.error("web_error code=%s", type(error).__name__)
                response = PlainTextResponse(f"{mark}Something went wrong. / Coś poszło nie tak.", 500)
        response.headers.update(_HEADERS)
        if panel.config.secure_cookies:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(Refused)
    async def refused(request: Request, error: Refused):
        return panel.page(request, "message.html", error.status,
                          message=text(panel.language_of(request), error.key), csrf=None)

    @app.exception_handler(HTTPException)
    async def wrong_request(request: Request, error: HTTPException):
        """An unknown address or method, decided before any card is looked up."""
        key = {404: "error.no_page", 405: "error.method"}.get(error.status_code, "error.bad_form")
        response = panel.page(request, "message.html", error.status_code,
                              message=text(panel.language_of(request), key), csrf=None)
        response.headers.update(error.headers or {})
        return response

    @app.get("/health")
    async def health():
        return JSONResponse({"status": "ok"})

    @app.get("/static/style.css")
    async def style():
        return Response(stylesheet, media_type="text/css",
                        headers={"Cache-Control": "max-age=300"})

    @app.get("/static/fonts/{name}")
    async def font(name: str):
        if name not in fonts:
            raise HTTPException(404)
        return Response(fonts[name], media_type="font/woff2", headers={"Cache-Control": "max-age=2592000"})

    signin.add(app, panel)
    today.add(app, panel)
    history.add(app, panel)
    if projects is not None:
        show = project_routes.add(app, panel)
        if ideas is not None:
            idea_routes.add(app, panel, show)
    if analytics is not None:  # without the numbers there is no such page
        score.add(app, panel)
    card_routes.add(app, panel)
    changes.add(app, panel)
    return app
