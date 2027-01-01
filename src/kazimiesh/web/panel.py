"""What the routes of the panel share: who is signed in, how a page is made, and how things are written.

An area of the panel that needs something of its own keeps it in its module of `web.routes`.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from kazimiesh.analytics.report import Filters
from kazimiesh.changes.desk import ChangeDesk
from kazimiesh.core.contracts import CardStore
from kazimiesh.core.own import LIMIT_USD
from kazimiesh.core.types import REMIND_DAYS, Card, CardStatus, Problem, ProblemKind, Verdict
from kazimiesh.core.words import day as written_day
from kazimiesh.growth.jobs import MOST_TRIES
from kazimiesh.growth.store import SqliteIdeas
from kazimiesh.growth.types import Idea, IdeaStatus
from kazimiesh.nightly import latest_slot
from kazimiesh.web.config import WebConfig
from kazimiesh.web.projects import Projects
from kazimiesh.web.security import MAX_FORM_BYTES, SESSION_LIFE, Refused, Session, Sessions, checked_form, is_cookie_value, local_path
from kazimiesh.web.texts import LANGUAGES, choose_language, number, text

LANGUAGE_COOKIE = "kazimiesh_lang"
_SKIPPED = ("duplicate", "outside_period")
# Codes of a failed download with words of their own; every code is shown as well.
_FETCH_ERRORS = ("timeout", "too_large", "not_started", "not_utf8", "wrong_application", "future_period",
                 "too_many_signals", "all_rows_rejected")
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


class Panel:
    def __init__(
        self,
        cards: CardStore,
        config: WebConfig,
        clock: Callable[[], datetime],
        *,
        problem_of: Callable[[int], Problem | None] | None = None,
        desk: ChangeDesk | None = None,
        analytics: Callable[[Filters], dict] | None = None,
        projects: Projects | None = None,
        ideas: SqliteIdeas | None = None,
    ) -> None:
        self.cards = cards
        self.config = config
        self.clock = clock
        self.problem_of = problem_of
        self.desk = desk
        self.analytics = analytics
        self.projects = projects
        # An idea belongs to an application, which only the settings of `projects` know.
        self.ideas = ideas if projects is not None else None
        self.zone = ZoneInfo(projects.settings.time_zone if projects else "UTC")
        self.sessions = Sessions()
        # __Host- makes the browser refuse a cookie set by a neighbouring subdomain.
        self.cookie_name = "__Host-kazimiesh" if config.secure_cookies else "kazimiesh"
        # Separate, so that showing the sign-in form never replaces a session.
        self.signin_cookie = f"{self.cookie_name}-signin"
        self.cookie_options = {"httponly": True, "secure": config.secure_cookies, "samesite": "strict"}
        self._templates = Environment(
            loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True, undefined=StrictUndefined
        )

    def session_of(self, request: Request) -> Session | None:
        return self.sessions.get(request.cookies.get(self.cookie_name), self.clock())

    def signin_csrf(self, request: Request) -> str | None:
        value = request.cookies.get(self.signin_cookie)
        return self.sessions.anonymous_csrf(value) if is_cookie_value(value) else None

    def csrf_of(self, request: Request) -> str | None:
        session = self.session_of(request)
        return session.csrf if session is not None else self.signin_csrf(request)

    async def public_form(self, request: Request) -> dict[str, str]:
        """The form of a change anybody may make: signing in and picking a language."""
        session = self.session_of(request)
        return await checked_form(request, session and session.csrf, self.signin_csrf(request))

    def language_of(self, request: Request) -> str:
        return choose_language(
            request.cookies.get(LANGUAGE_COOKIE), request.headers.get("accept-language", "")
        )

    def page(self, request: Request, template: str, status: int = 200, *, area: str = "common",
             app_id: str | None = None, **values: object) -> HTMLResponse:
        """Make a page. `area` chooses its styles and its place in the menu, `app_id` its application there."""
        language = self.language_of(request)
        values.setdefault("csrf", self.csrf_of(request))
        values.setdefault("signed_in", self.session_of(request) is not None)
        values.setdefault("notice", None)
        values["demo"] = self.config.demo
        values["area"] = area
        values["frame"] = self.frame(language, app_id) if values["signed_in"] else None
        values["home_text"] = "back.projects" if self.projects else "back"
        html = self._templates.get_template(template).render(
            t=lambda key, **kwargs: text(language, key, **kwargs),
            language=language,
            other_language=next(other for other in LANGUAGES if other != language),
            **{"here": self.here_of(request)} | values,
        )
        return HTMLResponse(html, status)

    def frame(self, language: str, app_id: str | None) -> dict[str, object]:
        """What stands around every page of the owner."""
        every = list(self.cards.list()) if self.cards else []
        waiting = [card.app_id for card in every if self.waits(card)]
        waiting += [idea.app_id for idea in self.ideas_waiting()]
        frame = {"waiting": len(waiting), "has_score": self.analytics is not None, "app_id": app_id,
                 "projects": None}
        if self.projects is not None:
            limit, spent = self.projects.settings.monthly_limit_usd, self.projects.spent_usd(self.clock())
            frame |= {
                "projects": [{"id": found, "name": self.app_name(found), "state": self.state_of(found),
                              "waiting": waiting.count(found)} for found in self.app_ids(every)],
                "spent": self.money(language, spent), "limit": self.money(language, limit),
                "spent_usd": spent, "limit_usd": limit,
            }
        return frame

    def waits(self, card: Card) -> bool:
        """Whether the owner has something to decide about the card."""
        return card.status == CardStatus.OPEN or bool(self.desk and self.desk.waiting(card))

    def idea_waits(self, idea: Idea) -> bool:
        """Whether the owner has something to do about the idea."""
        if idea.status == IdeaStatus.OPEN:
            return True
        if idea.status == IdeaStatus.BUILDING:
            build = self.desk.build(idea) if self.desk else None
            return build is not None and build.state in ("asks", "stopped", "failed")
        if idea.status == IdeaStatus.WAITING:
            return idea.tries >= MOST_TRIES
        return (idea.status == IdeaStatus.CLOSED
                and self.ideas.record(idea.id).verdict == Verdict.NOT_ENOUGH_DATA)

    def idea_state(self, idea: Idea) -> str:
        """The text key of the state, as short as a label."""
        if idea.status == IdeaStatus.CLOSED and self.idea_waits(idea):
            return "idea.status.judge"
        build = self.desk.build(idea) if self.desk and idea.status == IdeaStatus.BUILDING else None
        if build is not None and build.state not in ("by_hand", "waiting"):
            return f"idea.build.state.{build.state}"
        return f"idea.status.{idea.status}"

    def ideas_waiting(self) -> list[Idea]:
        return [] if self.ideas is None else [idea for idea in self.ideas.list() if self.idea_waits(idea)]

    def app_ids(self, every: list[Card]) -> list[str]:
        """The applications of the settings, then those that left them: their cards must stay reachable."""
        # The parts of one project stand together, where its first part is in the settings.
        parts: dict[str, list[str]] = {}
        for app in self.projects.settings.apps:
            parts.setdefault(app.project_id, []).append(app.id)
        configured = [app_id for found in parts.values() for app_id in found]
        used = {card.app_id for card in every}
        used |= {idea.app_id for idea in self.ideas.list()} if self.ideas else set()
        return configured + sorted(used - set(configured))

    def project_name(self, project_id: str) -> str:
        profile = self.projects.settings.profiles.get(project_id)
        return profile.name if profile else project_id

    def groups_of(self, app_ids: list[str]) -> dict[str, dict[str, object]]:
        """What the home page says before a part: the name of its project, only where there are several."""
        projects = [(found, app.project_id if (app := self.projects.app(found)) else found) for found in app_ids]
        parts = Counter(project for _, project in projects)
        marks, previous = {}, None
        for app_id, project in projects:
            several = parts[project] > 1
            marks[app_id] = {
                "heading": self.project_name(project) if several and project != previous else None,
                "part": several,
                # A part of its own right after a group would otherwise read as one more of it.
                "after_group": not several and previous is not None and parts[previous] > 1,
            }
            previous = project
        return marks

    def app_name(self, app_id: str) -> str:
        settings = self.projects.app(app_id)
        return settings.name if settings else app_id

    def state_of(self, app_id: str) -> str:
        if self.projects.app(app_id) is None:
            return "gone"
        if self.projects.pause(app_id):
            return "paused"
        if not self.projects.app(app_id).watched:
            return "unwatched"
        data = self.projects.data(app_id)
        return "failed" if data.failed else "good" if data.good else "empty"

    def redirect(self, path: str) -> RedirectResponse:
        return RedirectResponse(path, status_code=303)

    def sign_in_first(self, request: Request) -> RedirectResponse:
        """Ask to sign in, then return to the page that was asked for."""
        wanted = self.here_of(request)
        return self.redirect("/login" if wanted == "/" else f"/login?next={quote(wanted)}")

    def here_of(self, request: Request) -> str:
        """The address of this page to return to. A query that the panel did not write is left out."""
        path, query = request.url.path, request.url.query
        whole = f"{path}?{query}" if query else path
        return whole if local_path(whole) == whole else local_path(path)

    def set_cookie(self, response: Response, name: str, value: str) -> None:
        response.set_cookie(
            name, value, max_age=int(SESSION_LIFE.total_seconds()), **self.cookie_options
        )

    def take_notice(self, request: Request) -> str | None:
        session = self.session_of(request)
        if session is None or session.notice is None:
            return None
        key, values = session.notice
        session.notice = None
        return text(self.language_of(request), key, **values)

    async def change(self, request: Request, limit: int = MAX_FORM_BYTES) -> tuple[Session, dict[str, str]] | None:
        """The session and form of a change, or None when the visitor must sign in."""
        session = self.session_of(request)
        if session is None:
            return None
        form = await checked_form(request, session.csrf, limit=limit)
        # The body may arrive slowly: the session must still be there when it is all in.
        if self.session_of(request) is not session:
            return None
        return session, form

    def lost(self, card_id: str, kind: str = "cards") -> RedirectResponse:
        """Ask to sign in again, say that nothing was saved, then return to the card or idea."""
        return self.redirect(f"/login?next={local_path(f'/{kind}/{card_id}')}&lost=1")

    def moment_of(self, language: str, moment: datetime) -> str:
        """The day and hour of a moment in the zone of the settings."""
        return f"{written_day(language, moment.astimezone(self.zone).date())}, {self.hour_of(moment)}"

    def hour_of(self, moment: datetime) -> str:
        return f"{moment.astimezone(self.zone):%H:%M}" + (" UTC" if self.zone.key == "UTC" else "")

    def next_run(self, job: str) -> datetime:
        """When the job `night` or `week` starts next. Its hour in the zone depends on the season."""
        step = timedelta(days=7 if job == "week" else 1)
        return latest_slot(job, self.projects.settings, self.clock()) + step

    def find_card(self, card_id: str) -> Card:
        # At most 18 digits, so that the number fits in the database.
        card = None
        if re.fullmatch(r"[0-9]{1,18}", card_id):
            card = self.cards.get(int(card_id))
        if card is None:
            raise Refused(404, "error.no_card")
        return card

    def title_of(self, language: str, card: Card, problem: Problem | None) -> str:
        if problem is None:
            return f"{text(language, 'card.number', id=card.id)} · {card.app_id}"
        return f"{text(language, 'card.number', id=card.id)} · {card.app_id} · {self.name_of(language, problem)}"

    def name_of(self, language: str, problem: Problem | None) -> str:
        if problem is None:
            return ""
        key = problem.key
        parts = [key.operation, key.error_type, key.module, key.code_location, key.level]
        if key.kind == ProblemKind.REPEATED_WORK:
            parts.append(text(language, "kind.repeated_work"))
        return " · ".join(part for part in parts if part)

    def promise_of(self, language: str, card: Card, problem: Problem | None) -> list[str]:
        promise = card.draft.promise
        if promise is None:
            return []
        kind = "unknown" if problem is None else problem.key.kind
        value = promise.target * 100 if kind == ProblemKind.ERROR_RATE else promise.target
        return [
            text(language, f"promise.{kind}", value=number(language, value)),
            text(language, "promise.when", days=promise.days),
        ]

    def amount(self, language: str, value: float | None, problem: Problem | None) -> str:
        if value is None:
            return text(language, "result.no_value")
        if problem is not None and problem.key.kind == ProblemKind.ERROR_RATE:
            return number(language, value * 100) + "%"
        return number(language, value)

    def view(self, language: str, card: Card) -> dict[str, object]:
        problem = self.problem_of(card.draft.problem_id) if self.problem_of else None
        record = self.cards.record(card.id)
        waited = None
        # The workshop releases its own changes: it does not wait for a version from the owner.
        by_hand = self.desk is None or not (self.desk.workshop_takes(card) or self.desk.has_changes(card))
        if by_hand and card.status == CardStatus.IN_REPAIR and record.approved_on is not None:
            days = (self.clock().date() - record.approved_on).days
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
            "finished": self.desk.waiting(card) if self.desk else None,  # the change that waits for a yes or no
            # Without a release there is nothing to measure yet: the owner is asked for it.
            "reminder": "reminder.released" if card.release_version or card.release_day else "reminder.text",
            "before": None if result is None else self.amount(language, result.before_value, problem),
            "after": None if result is None else self.amount(language, result.after_value, problem),
            "unit": "unknown" if problem is None else problem.key.kind,
            "draft": card.draft,
            "title": self.title_of(language, card, problem),
            "promise": self.promise_of(language, card, problem),
        }

    def grouped(self, language: str, of_cards: list[Card]) -> list[tuple[str, list[dict]]]:
        """Cards by what they wait for: finished changes first, then by status."""
        every = sorted(of_cards, key=lambda card: (card.created_at, card.id))
        shown = [self.view(language, card) for card in every]
        groups = [("change", finished)] if (finished := [item for item in shown if item["finished"]]) else []
        for status in _LIST_ORDER:
            group = [item for item in shown if item["card"].status == status and not item["finished"]]
            # Waiting cards: the oldest first. The rest: the newest first.
            if status != CardStatus.OPEN:
                group.reverse()
            if group:
                groups.append((status, group))
        return groups

    def money(self, language: str, value: float | Decimal) -> str:
        value = Decimal(str(value))
        if 0 < value < Decimal("0.005"):
            written = "<0.01"
        else:
            written = format(value.quantize(Decimal("0.01")).normalize(), "f")
        return written.replace(".", ",") if language == "pl" else written

    def fetch_reason(self, language: str, code: str) -> str:
        name = "exit" if code.startswith("exit_") else code if code in _FETCH_ERRORS else "other"
        return f"{text(language, f'fetch.{name}')} ({code})"

    def refused_lines(self, language: str, refused: dict[str, int]) -> list[str]:
        """Why some counts of steps and buttons of a download were not kept."""
        known = ("unknown_name", "no_profile", "too_many_observations", "not_kept_yet")
        lines = [text(language, f"project.refused_{code}", count=refused[code]) for code in known if code in refused]
        # The same two as in signals/collect.py: they take nothing away from the days of the export.
        if skipped := sum(refused.get(code, 0) for code in _SKIPPED):
            lines.append(text(language, "project.refused_skipped", count=skipped))
        # Every other reason is a broken row, after which no counts of that download are kept.
        if broken := {code: count for code, count in refused.items() if code not in (*known, *_SKIPPED)}:
            lines.append(text(language, "project.refused_broken", count=sum(broken.values()),
                              codes=", ".join(sorted(broken))))
        return lines

    def project_of(self, language: str, app_id: str, every: list[Card], now: datetime) -> dict[str, object]:
        """What the home page and the head of the project page say about one application."""
        settings = self.projects.app(app_id)
        own = [card for card in every if card.app_id == app_id]
        finished = {card.id for card in own if self.desk and self.desk.waiting(card)}
        data, pause = self.projects.data(app_id), self.projects.pause(app_id)
        return {
            "id": app_id,
            "name": self.app_name(app_id),
            "settings": settings,
            # A part without an export is never downloaded, so it does not wait for data.
            "watched": settings is None or settings.watched,
            "refused": self.refused_lines(language, data.good.refused) if data.good else [],
            "good": data.good,
            "good_at": data.good and self.moment_of(language, data.good.at),
            "failed_at": data.failed and self.moment_of(language, data.failed.at),
            "failed_reason": data.failed and self.fetch_reason(language, data.failed.error),
            "paused_at": pause and self.moment_of(language, pause.changed_at),
            "night": self.hour_of(self.next_run("night")),
            "waiting": sum(card.status == CardStatus.OPEN or card.id in finished for card in own)
            + sum(idea.app_id == app_id for idea in self.ideas_waiting()),
            "repairing": sum(card.status == CardStatus.IN_REPAIR and card.id not in finished for card in own),
            "cost": self.money(language, self.projects.spent_usd(now, app_id)),
            "own_limit": self.money(language, LIMIT_USD) if settings and settings.own else None,
        }
