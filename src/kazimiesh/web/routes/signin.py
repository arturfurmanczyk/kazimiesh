"""Signing in and out, and the language of the panel."""

from __future__ import annotations

import logging
import threading
from ipaddress import ip_address, ip_network

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse

from kazimiesh.web.panel import LANGUAGE_COOKIE, Panel
from kazimiesh.web.security import Attempts, is_cookie_value, local_path, new_cookie_value
from kazimiesh.web.texts import LANGUAGES, text

log = logging.getLogger(__name__)

_MAX_PASSWORD = 1024
# Each check takes much memory, so only this many run at once.
_CHECKS_AT_ONCE = 2


def add(app: FastAPI, panel: Panel) -> None:
    attempts = Attempts()
    hasher = PasswordHasher()
    checking = threading.Semaphore(_CHECKS_AT_ONCE)
    proxy = None
    if panel.config.trusted_proxy is not None:
        proxy = ip_network(panel.config.trusted_proxy, strict=False)

    def address_of(request: Request) -> str:
        """Who is asking, for the limit on wrong passwords."""
        peer = request.client.host if request.client else ""
        if proxy is None:
            return peer
        try:
            if ip_address(peer) in proxy:
                # The proxy adds the address it saw at the end; the rest is the visitor's word.
                sent = ",".join(request.headers.getlist("x-forwarded-for"))
                return str(ip_address(sent.rsplit(",", 1)[-1].strip()))
        except ValueError:
            pass
        return peer

    def check_password(password: str) -> None:
        with checking:
            hasher.verify(panel.config.password_hash, password)

    def login_page(request: Request, target: str, status: int = 200,
                   error: str | None = None) -> HTMLResponse:
        value = request.cookies.get(panel.signin_cookie)
        if not is_cookie_value(value):
            value = new_cookie_value()
        response = panel.page(request, "login.html", status, target=target, here=target, error=error,
                              csrf=panel.sessions.anonymous_csrf(value), signed_in=False)
        panel.set_cookie(response, panel.signin_cookie, value)
        return response

    @app.get("/login")
    async def login_form(request: Request):
        if panel.session_of(request) is not None:
            return panel.redirect("/")
        error = None
        if request.query_params.get("lost"):
            error = text(panel.language_of(request), "signin.lost")
        return login_page(request, local_path(request.query_params.get("next")), error=error)

    @app.post("/login")
    async def login(request: Request):
        form = await panel.public_form(request)
        target = local_path(form.get("next"))
        language = panel.language_of(request)
        now = panel.clock()
        address = address_of(request)
        minutes = attempts.reserve(now, address)
        if minutes:
            return login_page(request, target, 429,
                              text(language, "signin.paused", minutes=minutes))
        password = form.get("password", "")
        try:
            if len(password) > _MAX_PASSWORD:
                raise VerificationError
            await run_in_threadpool(check_password, password)
        except VerificationError:
            log.warning("web_sign_in_failed")
            return login_page(request, target, 401, text(language, "signin.wrong"))
        attempts.forgive(now, address)
        panel.sessions.end(request.cookies.get(panel.cookie_name))
        response = panel.redirect(target)
        panel.set_cookie(response, panel.cookie_name, panel.sessions.start(now))
        response.delete_cookie(panel.signin_cookie, **panel.cookie_options)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        if await panel.change(request) is None:
            return panel.redirect("/login")
        panel.sessions.end(request.cookies.get(panel.cookie_name))
        response = panel.redirect("/login")
        response.delete_cookie(panel.cookie_name, **panel.cookie_options)
        return response

    @app.post("/language")
    async def set_language(request: Request):
        form = await panel.public_form(request)
        response = panel.redirect(local_path(form.get("next")))
        if form.get("lang") in LANGUAGES:
            response.set_cookie(LANGUAGE_COOKIE, form["lang"], max_age=365 * 24 * 3600,
                                **panel.cookie_options)
        return response
