"""The web panel. Pages are made on the server and work without JavaScript.

Every route is `async`, so the card store is only ever called from the thread of the
event loop: an SQLite connection refuses to be used from another one.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import PasswordHasher, extract_parameters
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import FastAPI, Request
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.exceptions import HTTPException
from starlette.concurrency import run_in_threadpool
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from kazimiesh.analytics.report import ENOUGH, PERIODS, Filters
from kazimiesh.changes.desk import ChangeDesk, reason_text
from kazimiesh.changes.store import ChangeView
from kazimiesh.core.contracts import CardStore
from kazimiesh.core.types import (
    REMIND_DAYS,
    Card,
    CardStatus,
    CauseRating,
    Decision,
    NOTE_LIMIT,
    NotAllowed,
    Problem,
    ProblemKind,
    RejectReason,
    owner_note,
)
from kazimiesh.core.db import read_utc
from kazimiesh.core.own import LIMIT_USD
from kazimiesh.core.words import day as written_day
from kazimiesh.web.diff import parse, visible_text
from kazimiesh.web.projects import Projects
from kazimiesh.web.security import (
    SESSION_LIFE,
    Attempts,
    Refused,
    Session,
    Sessions,
    checked_form,
    is_cookie_value,
    local_path,
    new_cookie_value,
)
from kazimiesh.web.texts import LANGUAGES, choose_language, keys, number, text

log = logging.getLogger(__name__)

_HERE = Path(__file__).parent
_LANGUAGE_COOKIE = "kazimiesh_lang"
_MAX_PASSWORD = 1024
# Each check takes much memory, so only this many run at once.
_CHECKS_AT_ONCE = 2
_DEMO_MARK = "DEMO: invented data / zmyślone dane"
_MAX_VERSION = 100
# An older release day is taken for a slip of the hand, such as a wrong year.
_OLDEST_RELEASE = timedelta(days=92)
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_APP_ID = re.compile(r"[a-z][a-z0-9-]{0,39}")
# Codes of a failed download with words of their own; every code is shown as well.
_FETCH_ERRORS = ("timeout", "too_large", "not_started", "not_utf8", "wrong_application", "future_period",
                 "too_many_signals", "all_rows_rejected")
_HAS_WORK_ORDER = (CardStatus.IN_REPAIR, CardStatus.MEASURING, CardStatus.CLOSED)
# Reasons of a diagnosis without a card that have their own words; the rest are shown with their code.
KNOWN_STOPS = ("no_data", "too_small", "refusal", "model_context_window_exceeded", "budget_reached", "own_budget_reached",
               "cost_not_written", "wrong_application", "failed", "unknown")
_LIST_ORDER = (
    CardStatus.OPEN,
    CardStatus.IN_REPAIR,
    CardStatus.MEASURING,
    CardStatus.LATER,
    CardStatus.REJECTED,
    CardStatus.CLOSED,
)
_HEADERS = {
    # No scripts at all: default-src 'none' refuses them, also ones slipped into a text.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}


@dataclass(frozen=True)
class WebConfig:
    password_hash: str = field(repr=False)  # Argon2, of the owner's password
    public_url: str                         # the address the owner opens
    secure_cookies: bool = True             # False only for http://localhost
    demo: bool = False                      # every page says that the data are invented
    trusted_proxy: str | None = None        # address or network whose X-Forwarded-For is believed

    def __post_init__(self) -> None:
        try:
            extract_parameters(self.password_hash)
        except InvalidHashError:
            raise ValueError("password_hash: expected an Argon2 hash") from None
        address = urlsplit(self.public_url)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ValueError("public_url: expected an http or https address")
        if not self.secure_cookies and address.hostname != "localhost":
            raise ValueError("secure_cookies can be switched off only for localhost")
        if self.trusted_proxy is not None:
            try:
                ip_network(self.trusted_proxy, strict=False)
            except ValueError:
                raise ValueError("trusted_proxy: expected an address or a network") from None


def _too_long(note: str | None) -> bool:
    try:
        owner_note(note)
    except ValueError:
        return True
    return False


def create_app(
    cards: CardStore,
    config: WebConfig,
    clock: Callable[[], datetime],
    *,
    problem_of: Callable[[int], Problem | None] | None = None,
    desk: ChangeDesk | None = None,
    analytics: Callable[[Filters], dict] | None = None,
    projects: Projects | None = None,
) -> FastAPI:
    """Build the panel. `desk` gives the changes of the workshop; without it there are none.

    `problem_of` gives the problem of a card by its id. With it a card is named after
    the operation and error, and its promise is written in the right unit. With `projects`
    the home page lists the applications and each has a page; without it, it lists the cards.
    """
    # A slash redirect would take its address from the Host header, which anybody can set.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)
    sessions = Sessions()
    attempts = Attempts()
    hasher = PasswordHasher()
    checking = threading.Semaphore(_CHECKS_AT_ONCE)
    proxy = None
    if config.trusted_proxy is not None:
        proxy = ip_network(config.trusted_proxy, strict=False)
    templates = Environment(
        loader=FileSystemLoader(_HERE / "templates"), autoescape=True, undefined=StrictUndefined
    )
    stylesheet = (_HERE / "static" / "style.css").read_text(encoding="utf-8")
    # __Host- makes the browser refuse a cookie set by a neighbouring subdomain.
    cookie_name = "__Host-kazimiesh" if config.secure_cookies else "kazimiesh"
    # Separate, so that showing the sign-in form never replaces a session.
    signin_cookie = f"{cookie_name}-signin"
    cookie_options = {"httponly": True, "secure": config.secure_cookies, "samesite": "strict"}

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
            hasher.verify(config.password_hash, password)

    def session_of(request: Request) -> Session | None:
        return sessions.get(request.cookies.get(cookie_name), clock())

    def signin_csrf(request: Request) -> str | None:
        value = request.cookies.get(signin_cookie)
        return sessions.anonymous_csrf(value) if is_cookie_value(value) else None

    def csrf_of(request: Request) -> str | None:
        session = session_of(request)
        return session.csrf if session is not None else signin_csrf(request)

    async def public_form(request: Request) -> dict[str, str]:
        """The form of a change anybody may make: signing in and picking a language."""
        session = session_of(request)
        return await checked_form(request, session and session.csrf, signin_csrf(request))

    def language_of(request: Request) -> str:
        return choose_language(
            request.cookies.get(_LANGUAGE_COOKIE), request.headers.get("accept-language", "")
        )

    def page(request: Request, template: str, status: int = 200, **values: object) -> HTMLResponse:
        language = language_of(request)
        values.setdefault("csrf", csrf_of(request))
        values.setdefault("signed_in", session_of(request) is not None)
        values.setdefault("notice", None)
        values["demo"] = config.demo
        values["has_analytics"] = analytics is not None
        values["home_text"] = "back.projects" if projects else "back"
        html = templates.get_template(template).render(
            t=lambda key, **kwargs: text(language, key, **kwargs),
            language=language,
            other_language=next(other for other in LANGUAGES if other != language),
            here=local_path(request.url.path),
            **values,
        )
        return HTMLResponse(html, status)

    def redirect(path: str) -> RedirectResponse:
        return RedirectResponse(path, status_code=303)

    def set_cookie(response: Response, name: str, value: str) -> None:
        response.set_cookie(
            name, value, max_age=int(SESSION_LIFE.total_seconds()), **cookie_options
        )

    def take_notice(request: Request) -> str | None:
        session = session_of(request)
        if session is None or session.notice is None:
            return None
        key, values = session.notice
        session.notice = None
        return text(language_of(request), key, **values)

    async def change(request: Request) -> tuple[Session, dict[str, str]] | None:
        """The session and form of a change, or None when the visitor must sign in."""
        session = session_of(request)
        if session is None:
            return None
        form = await checked_form(request, session.csrf)
        # The body may arrive slowly: the session must still be there when it is all in.
        if session_of(request) is not session:
            return None
        return session, form

    def lost(card_id: str) -> RedirectResponse:
        """Ask to sign in again, say that nothing was saved, then return to the card."""
        return redirect(f"/login?next={local_path(f'/cards/{card_id}')}&lost=1")

    def find_change(card_id: str, commit: str) -> tuple[Card, ChangeView]:
        """Give a change only at the address of its own card and its exact commit."""
        card = find_card(card_id)
        view = desk.change(card, commit) if desk and re.fullmatch(r"[0-9a-f]{40}", commit) else None
        if view is None:
            raise Refused(404, "error.no_change")
        return card, view

    def moment_of(language: str, moment: datetime) -> str:
        utc = moment.astimezone(UTC)
        return f"{written_day(language, utc.date())}, {utc:%H:%M} UTC"

    def find_card(card_id: str) -> Card:
        # At most 18 digits, so that the number fits in the database.
        card = None
        if re.fullmatch(r"[0-9]{1,18}", card_id):
            card = cards.get(int(card_id))
        if card is None:
            raise Refused(404, "error.no_card")
        return card

    def title_of(language: str, card: Card, problem: Problem | None) -> str:
        if problem is None:
            return f"{text(language, 'card.number', id=card.id)} · {card.app_id}"
        return f"{text(language, 'card.number', id=card.id)} · {card.app_id} · {name_of(language, problem)}"

    def name_of(language: str, problem: Problem | None) -> str:
        if problem is None:
            return ""
        key = problem.key
        parts = [key.operation, key.error_type, key.module, key.code_location, key.level]
        if key.kind == ProblemKind.REPEATED_WORK:
            parts.append(text(language, "kind.repeated_work"))
        return " · ".join(part for part in parts if part)

    def promise_of(language: str, card: Card, problem: Problem | None) -> list[str]:
        promise = card.draft.promise
        if promise is None:
            return []
        kind = "unknown" if problem is None else problem.key.kind
        value = promise.target * 100 if kind == ProblemKind.ERROR_RATE else promise.target
        return [
            text(language, f"promise.{kind}", value=number(language, value)),
            text(language, "promise.when", days=promise.days),
        ]

    def amount(language: str, value: float | None, problem: Problem | None) -> str:
        if value is None:
            return text(language, "result.no_value")
        if problem is not None and problem.key.kind == ProblemKind.ERROR_RATE:
            return number(language, value * 100) + "%"
        return number(language, value)

    def view(language: str, card: Card) -> dict[str, object]:
        problem = problem_of(card.draft.problem_id) if problem_of else None
        record = cards.record(card.id)
        waited = None
        # The workshop releases its own changes: it does not wait for a version from the owner.
        by_hand = desk is None or not (desk.workshop_takes(card) or desk.has_changes(card))
        if by_hand and card.status == CardStatus.IN_REPAIR and record.approved_on is not None:
            days = (clock().date() - record.approved_on).days
            waited = days if days >= REMIND_DAYS else None
        result = record.result
        dates = {
            "hidden_until": card.hidden_until,
            "release_day": card.release_day,
            "first_day": None if result is None else result.first_day,
            "last_day": None if result is None else result.last_day,
        }
        return {
            "dates": {k: v and written_day(language, v) for k, v in dates.items()},
            "card": card,
            "record": record,
            "waited": waited,
            "finished": desk.waiting(card) if desk else None,  # the change that waits for a yes or no
            # Without a release there is nothing to measure yet: the owner is asked for it.
            "reminder": "reminder.released" if card.release_version or card.release_day else "reminder.text",
            "before": None if result is None else amount(language, result.before_value, problem),
            "after": None if result is None else amount(language, result.after_value, problem),
            "unit": "unknown" if problem is None else problem.key.kind,
            "draft": card.draft,
            "title": title_of(language, card, problem),
            "promise": promise_of(language, card, problem),
        }

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Without Secure, the cookie may only ever travel to this computer.
        local_only = not config.secure_cookies and request.url.path != "/health"
        mark = f"{_DEMO_MARK}\n" if config.demo else ""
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
        if config.secure_cookies:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(Refused)
    async def refused(request: Request, error: Refused):
        return page(request, "message.html", error.status,
                    message=text(language_of(request), error.key), csrf=None)

    @app.exception_handler(HTTPException)
    async def wrong_request(request: Request, error: HTTPException):
        """An unknown address or method, decided before any card is looked up."""
        key = {404: "error.no_page", 405: "error.method"}.get(error.status_code, "error.bad_form")
        response = page(request, "message.html", error.status_code,
                        message=text(language_of(request), key), csrf=None)
        response.headers.update(error.headers or {})
        return response

    @app.get("/health")
    async def health():
        return JSONResponse({"status": "ok"})

    @app.get("/static/style.css")
    async def style():
        return Response(stylesheet, media_type="text/css",
                        headers={"Cache-Control": "max-age=300"})

    def login_page(request: Request, target: str, status: int = 200,
                   error: str | None = None) -> HTMLResponse:
        value = request.cookies.get(signin_cookie)
        if not is_cookie_value(value):
            value = new_cookie_value()
        response = page(request, "login.html", status, target=target, error=error,
                        csrf=sessions.anonymous_csrf(value), signed_in=False)
        set_cookie(response, signin_cookie, value)
        return response

    @app.get("/login")
    async def login_form(request: Request):
        if session_of(request) is not None:
            return redirect("/")
        error = None
        if request.query_params.get("lost"):
            error = text(language_of(request), "signin.lost")
        return login_page(request, local_path(request.query_params.get("next")), error=error)

    @app.post("/login")
    async def login(request: Request):
        form = await public_form(request)
        target = local_path(form.get("next"))
        language = language_of(request)
        now = clock()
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
        sessions.end(request.cookies.get(cookie_name))
        response = redirect(target)
        set_cookie(response, cookie_name, sessions.start(now))
        response.delete_cookie(signin_cookie, **cookie_options)
        return response

    @app.post("/logout")
    async def logout(request: Request):
        if await change(request) is None:
            return redirect("/login")
        sessions.end(request.cookies.get(cookie_name))
        response = redirect("/login")
        response.delete_cookie(cookie_name, **cookie_options)
        return response

    @app.post("/language")
    async def set_language(request: Request):
        form = await public_form(request)
        response = redirect(local_path(form.get("next")))
        if form.get("lang") in LANGUAGES:
            response.set_cookie(_LANGUAGE_COOKIE, form["lang"], max_age=365 * 24 * 3600,
                                **cookie_options)
        return response

    def grouped(language: str, of_cards: list[Card]) -> list[tuple[str, list[dict]]]:
        """Cards by what they wait for: finished changes first, then by status."""
        every = sorted(of_cards, key=lambda card: (card.created_at, card.id))
        shown = [view(language, card) for card in every]
        groups = [("change", finished)] if (finished := [item for item in shown if item["finished"]]) else []
        for status in _LIST_ORDER:
            group = [item for item in shown if item["card"].status == status and not item["finished"]]
            # Waiting cards: the oldest first. The rest: the newest first.
            if status != CardStatus.OPEN:
                group.reverse()
            if group:
                groups.append((status, group))
        return groups

    @app.get("/")
    async def home(request: Request):
        if session_of(request) is None:
            return redirect("/login")
        if projects is not None:
            return projects_page(request)
        groups = grouped(language_of(request), cards.list())
        return page(request, "list.html", groups=groups, notice=take_notice(request),
                    nothing_waits=not any(status in ("change", CardStatus.OPEN) for status, _ in groups))

    def money(language: str, value: float | Decimal) -> str:
        value = Decimal(str(value))
        if 0 < value < Decimal("0.005"):
            written = "<0.01"
        else:
            written = format(value.quantize(Decimal("0.01")).normalize(), "f")
        return written.replace(".", ",") if language == "pl" else written

    def fetch_reason(language: str, code: str) -> str:
        name = "exit" if code.startswith("exit_") else code if code in _FETCH_ERRORS else "other"
        return f"{text(language, f'fetch.{name}')} ({code})"

    def project_of(language: str, app_id: str, every: list[Card], now: datetime) -> dict[str, object]:
        """What the home page and the head of the project page say about one application."""
        settings = projects.app(app_id)
        own = [card for card in every if card.app_id == app_id]
        finished = {card.id for card in own if desk and desk.waiting(card)}
        data, pause = projects.data(app_id), projects.pause(app_id)
        return {
            "id": app_id,
            "name": settings.name if settings else app_id,
            "settings": settings,
            "good": data.good,
            "good_at": data.good and moment_of(language, data.good.at),
            "failed_at": data.failed and moment_of(language, data.failed.at),
            "failed_reason": data.failed and fetch_reason(language, data.failed.error),
            "paused_at": pause and moment_of(language, pause.changed_at),
            "night": f"{projects.settings.night_at:%H:%M}",
            "waiting": sum(card.status == CardStatus.OPEN or card.id in finished for card in own),
            "repairing": sum(card.status == CardStatus.IN_REPAIR and card.id not in finished for card in own),
            "cost": money(language, projects.spent_usd(now, app_id)),
            "own_limit": money(language, LIMIT_USD) if settings and settings.own else None,
        }

    def projects_page(request: Request) -> HTMLResponse:
        language, now = language_of(request), clock()
        every = list(cards.list())
        configured = [app.id for app in projects.settings.apps]
        # Cards of an application that left the settings must stay reachable.
        ids = configured + sorted({card.app_id for card in every} - set(configured))
        shown = [project_of(language, app_id, every, now) for app_id in ids]
        return page(request, "projects.html", projects=shown, notice=take_notice(request),
                    nothing_waits=not any(item["waiting"] for item in shown),
                    spent=money(language, projects.spent_usd(now)),
                    limit=money(language, projects.settings.monthly_limit_usd))

    def add_project_pages() -> None:
        @app.get("/projects/{app_id}")
        async def project_page(request: Request, app_id: str):
            if session_of(request) is None:
                wanted = local_path(request.url.path)
                return redirect("/login" if wanted == "/" else f"/login?next={wanted}")
            every = list(cards.list())
            own = [card for card in every if card.app_id == app_id]
            if not _APP_ID.fullmatch(app_id) or (projects.app(app_id) is None and not own):
                raise Refused(404, "error.no_project")
            language, now = language_of(request), clock()
            day = lambda value: written_day(language, value)  # noqa: E731
            waiting = [
                {"name": name_of(language, item.problem), "why": item.why,
                 "day": item.day and day(item.day)}
                for item in projects.queue(app_id, now)
            ]
            downloads = [
                {"at": moment_of(language, item.at), "item": item,
                 "first": item.first_day and day(item.first_day), "last": item.last_day and day(item.last_day),
                 "reason": item.error and fetch_reason(language, item.error)}
                for item in projects.downloads(app_id)
            ]
            diagnoses = [
                {"at": moment_of(language, read_utc(row["started_at"])), "name": name_of(language, problem),
                 "outcome": outcome_of(language, row["reason"]), "card_id": row["card_id"]}
                for row, problem in projects.diagnoses(app_id)
            ]
            repairs = [
                {"at": moment_of(language, read_utc(row["started_at"])), "card_id": row["card_id"],
                 "attempts": row["attempts"], "outcome": repair_outcome(language, row["reason"])}
                for row in projects.repairs(app_id)
            ]
            runs = [
                {"job": row["job"], "at": moment_of(language, read_utc(row["started_at"])),
                 "ended": row["finished_at"] is not None, "failure": row["failure"]}
                for row in projects.scheduled_runs()
            ]
            weeks = [
                {"at": moment_of(language, read_utc(row["slot"])), "failure": row["failure"]}
                for row in projects.weeks(app_id)
            ]
            months = [
                {"month": item.month, "diagnosis": money(language, item.diagnosis_usd),
                 "workshop": money(language, item.workshop_usd), "total": money(language, item.total_usd)}
                for item in projects.months(app_id)
            ]
            return page(
                request, "project.html", project=project_of(language, app_id, every, now),
                groups=grouped(language, own), waiting=waiting, downloads=downloads, diagnoses=diagnoses,
                repairs=repairs, runs=runs, weeks=weeks, months=months, common=projects.settings,
                limit=money(language, projects.settings.monthly_limit_usd),
                own_limit=money(language, LIMIT_USD), automation=projects.automation(app_id), notice=take_notice(request),
            )

        async def switch(request: Request, app_id: str, name: str, save: Callable[[bool, dict[str, str]], str]):
            """Save one yes or no about an application of the settings; `save` gives the notice."""
            changed = await change(request)
            if changed is None:
                return redirect(f"/login?next={local_path(request.url.path.rsplit('/', 1)[0])}&lost=1")
            session, form = changed
            if projects.app(app_id) is None:
                raise Refused(404, "error.no_project")
            value = {"yes": True, "no": False}.get(form.get(name, ""))
            session.notice = ("notice.bad_input" if value is None else save(value, form), {})
            return redirect(f"/projects/{app_id}")

        @app.post("/projects/{app_id}/pause")
        async def pause_project(request: Request, app_id: str):
            def save(paused: bool, form: dict[str, str]) -> str:
                projects.set_pause(app_id, paused, clock())
                return "notice.paused" if paused else "notice.goes_on"

            return await switch(request, app_id, "paused", save)

        @app.post("/projects/{app_id}/automation")
        async def switch_automation(request: Request, app_id: str):
            def save(on: bool, form: dict[str, str]) -> str:
                return projects.switch_automation(app_id, on, form.get("seen", ""), clock())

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

    if projects is not None:
        add_project_pages()

    def add_analytics() -> None:
        def filtered(request: Request) -> tuple[Filters, dict]:
            """The numbers as asked for. What is not one of the offered choices is left out."""
            asked = request.query_params
            everything = analytics(Filters())
            versions = [item["version"] for item in everything["versions"]]
            days = next((days for days in PERIODS if asked.get("days") == str(days)), None)
            app_id = asked.get("app") if asked.get("app") in everything["apps"] else None
            version = asked.get("version") if asked.get("version") in versions else None
            return Filters(days, app_id, version), everything

        @app.get("/analytics")
        async def analytics_page(request: Request):
            if session_of(request) is None:
                return redirect("/login?next=/analytics")
            language = language_of(request)
            chosen, everything = filtered(request)
            found = analytics(chosen) if chosen != Filters() else everything
            versions = [item["version"] for item in everything["versions"]]
            pair = [request.query_params.get(name) for name in ("a", "b")]
            compared = None
            if all(version in versions for version in pair):
                compared = [(version, analytics(Filters(chosen.days, chosen.app, version))) for version in pair]
            return page(
                request, "analytics.html", report=found, chosen=chosen, periods=PERIODS, pair=pair, compared=compared,
                query=request.url.query, enough=ENOUGH, known=KNOWN_STOPS, repair_reasons=repair_reasons(language),
                count=lambda value: missing(language, value),
                score=lambda value: score_of(language, value),
                usd=lambda value: missing(language, value, " USD"),
                days=lambda value: missing(language, value),
                since=lambda day: written_day(language, date.fromisoformat(day)),
            )

        def repair_reasons(language: str) -> set[str]:
            return {key.removeprefix("repair.") for key in keys(language) if key.startswith("repair.")}

        def missing(language: str, value: float | None, unit: str = "") -> str:
            """No data is written as words, so that it never looks like a zero."""
            if value is None:
                return text(language, "stats.no_data")
            return number(language, value) + unit

        def score_of(language: str, score: dict | None) -> str:
            if score is None or not score["rated"]:
                return text(language, "stats.no_data")
            written = text(language, "stats.of", part=score["right"], whole=score["rated"])
            return written if score["share"] is None else f"{written} ({score['share']}%)"

        @app.get("/analytics/export.json")
        async def analytics_export(request: Request):
            if session_of(request) is None:
                return redirect("/login?next=/analytics")
            chosen, everything = filtered(request)
            found = analytics(chosen) if chosen != Filters() else everything
            if config.demo:
                found = {"demo": _DEMO_MARK, **found}
            name = f"kazimiesh-numbers-{clock().astimezone(UTC):%Y-%m-%d}.json"
            return Response(
                json.dumps(found, ensure_ascii=False, indent=2), media_type="application/json",
                headers={"Content-Disposition": f'attachment; filename="{name}"'},
            )

    if analytics is not None:  # without the numbers there is no such page
        add_analytics()

    @app.get("/cards/{card_id}")
    async def card_page(request: Request, card_id: str):
        if session_of(request) is None:
            wanted = local_path(request.url.path)
            return redirect("/login" if wanted == "/" else f"/login?next={wanted}")
        card = find_card(card_id)
        return page(
            request,
            "card.html",
            notice=take_notice(request),
            history=list(reversed(cards.history(card.draft.problem_id, before_card=card.id))),
            back_to=f"/projects/{card.app_id}" if projects else "/",
            back_text="back.project" if projects else "back",
            has_work_order=card.status in _HAS_WORK_ORDER,
            today=clock().date().isoformat(),
            reasons=list(RejectReason),
            ratings=list(CauseRating),
            note_limit=NOTE_LIMIT,
            work=desk.work(card) if desk else None,
            takes=bool(desk and desk.workshop_takes(card)),
            paused=bool(desk and desk.paused(card.app_id)),
            by_rules=(passed := desk and desk.passed_by_rules(card)) and moment_of(language_of(request), passed),
            **view(language_of(request), card),
        )

    @app.get("/cards/{card_id}/work-order")
    async def work_order(request: Request, card_id: str):
        if session_of(request) is None:
            return redirect("/login")
        card = find_card(card_id)
        if card.status not in _HAS_WORK_ORDER:
            raise Refused(404, "error.no_work_order")
        order = cards.work_order(card.id)
        if config.demo:
            order = f"> {_DEMO_MARK}\n\n{order}"
        return Response(
            order,
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="work-order-{card.id}.md"'},
        )

    def answer(session: Session, card: Card, key: str, **values: str) -> RedirectResponse:
        # Redirecting after a change means that reloading the page does not repeat it.
        session.notice = (key, values)
        return redirect(f"/cards/{card.id}")

    @app.post("/cards/{card_id}/decision")
    async def decide(request: Request, card_id: str):
        changed = await change(request)
        if changed is None:
            return lost(card_id)
        session, form = changed
        card = find_card(card_id)
        if card.status != CardStatus.OPEN:
            return answer(session, card, "notice.already_decided")
        try:
            decision = Decision(form.get("decision", ""))
        except ValueError:
            return answer(session, card, "notice.bad_input")
        reason = None
        if decision == Decision.NO:
            try:
                reason = RejectReason(form.get("reason", ""))
            except ValueError:
                return answer(session, card, "notice.need_reason")
        note = form.get("note") if decision == Decision.NO else None
        if _too_long(note):
            return answer(session, card, "notice.note_too_long")
        try:
            decided = cards.decide(card.id, decision, clock(), reason, note)
        except NotAllowed:
            return answer(session, card, "notice.already_decided")
        except ValueError:
            return answer(session, card, "notice.not_saved")
        if decision == Decision.LATER and decided.hidden_until:
            day = written_day(language_of(request), decided.hidden_until)
            return answer(session, card, "notice.later", day=day)
        if decision == Decision.YES and desk and desk.workshop_takes(decided):
            return answer(session, card, "notice.yes_workshop")
        return answer(session, card, f"notice.{decision}")

    @app.get("/cards/{card_id}/changes/{commit}")
    async def change_page(request: Request, card_id: str, commit: str):
        if session_of(request) is None:
            wanted = local_path(request.url.path)
            return redirect("/login" if wanted == "/" else f"/login?next={wanted}")
        card, shown = find_change(card_id, commit)
        language = language_of(request)
        return page(
            request, "change.html", notice=take_notice(request), change=shown, files=parse(shown.material.diff),
            review=visible_text(shown.material.review),
            sensitive=desk.sensitive_files(shown), releases_on=desk.releases_on(card.app_id),
            can_take_back=shown.can_roll_back and desk.can_take_back(card.app_id),
            can_decide=desk.can_decide(card, shown), saved=moment_of(language, shown.saved_at),
            steps=[(step, moment_of(language, moment)) for step, moment in shown.progress], **view(language, card),
        )

    @app.get("/cards/{card_id}/changes/{commit}/patch")
    async def patch(request: Request, card_id: str, commit: str):
        if session_of(request) is None:
            return redirect("/login")
        card, shown = find_change(card_id, commit)
        return Response(
            shown.material.diff, media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="card-{card.id}-{commit[:12]}.patch"'})

    @app.post("/cards/{card_id}/changes/{commit}/decision")
    async def decide_change(request: Request, card_id: str, commit: str):
        """The commit stands in the address of the form, so a yes can only mean the diff that was shown."""
        changed = await change(request)
        if changed is None:
            return lost(card_id)
        session, form = changed
        card, shown = find_change(card_id, commit)
        acts = {"approve": desk.approve, "reject": desk.reject, "roll_back": desk.roll_back}
        decision = form.get("decision", "")
        if decision not in acts:
            session.notice = ("notice.bad_input", {})
        else:
            try:
                acts[decision](card, shown, clock())
                session.notice = (f"notice.change_{decision}", {})
            except NotAllowed:
                session.notice = ("notice.change_moved_on", {})
        return redirect(f"/cards/{card.id}/changes/{commit}")

    @app.post("/cards/{card_id}/again")
    async def write_again(request: Request, card_id: str):
        changed = await change(request)
        if changed is None:
            return lost(card_id)
        session, _ = changed
        card = find_card(card_id)
        try:
            if desk is None:
                raise NotAllowed
            desk.again(card, clock())
        except NotAllowed:
            return answer(session, card, "notice.not_again")
        return answer(session, card, "notice.again")

    @app.post("/cards/{card_id}/cause")
    async def rate_cause(request: Request, card_id: str):
        changed = await change(request)
        if changed is None:
            return lost(card_id)
        session, form = changed
        card = find_card(card_id)
        try:
            rating = CauseRating(form.get("rating", ""))
        except ValueError:
            return answer(session, card, "notice.bad_input")
        if card.draft.cause is None:
            return answer(session, card, "notice.bad_input")
        if _too_long(form.get("note")):
            return answer(session, card, "notice.note_too_long")
        try:
            cards.rate_cause(card.id, rating, clock(), form.get("note"))
        except ValueError:
            return answer(session, card, "notice.not_saved")
        return answer(session, card, "notice.cause_saved")

    @app.post("/cards/{card_id}/release")
    async def set_release(request: Request, card_id: str):
        changed = await change(request)
        if changed is None:
            return lost(card_id)
        session, form = changed
        card = find_card(card_id)
        if card.status != CardStatus.IN_REPAIR:
            return answer(session, card, "notice.not_in_repair")
        version = form.get("version", "").strip()
        written = form.get("day", "").strip()
        if bool(version) == bool(written):
            return answer(session, card, "notice.version_or_day")
        if len(version) > _MAX_VERSION:
            return answer(session, card, "notice.version_too_long")
        day = None
        if written:
            try:
                if not _ISO_DAY.fullmatch(written):
                    raise ValueError
                day = date.fromisoformat(written)
            except ValueError:
                return answer(session, card, "notice.not_a_date")
            today = clock().date()
            if day > today:
                return answer(session, card, "notice.future_day")
            if today - day > _OLDEST_RELEASE:
                return answer(session, card, "notice.day_too_old")
        try:
            cards.set_release(card.id, version=version or None, day=day)
        except ValueError:
            return answer(session, card, "notice.not_saved")
        return answer(session, card, "notice.release_saved")

    return app
