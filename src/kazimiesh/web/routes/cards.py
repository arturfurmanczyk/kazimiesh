"""A card and what the owner answers to it."""

from __future__ import annotations

import re
from datetime import UTC, date, timedelta

from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse, Response

from kazimiesh.core.changes import ReleaseStep
from kazimiesh.core.types import (
    NOTE_LIMIT,
    Card,
    CardStatus,
    CauseRating,
    Decision,
    NotAllowed,
    ProblemKind,
    RejectReason,
    owner_note,
)
from kazimiesh.core.words import day as written_day
from kazimiesh.web import story, titles
from kazimiesh.web.config import DEMO_MARK
from kazimiesh.web.panel import Panel
from kazimiesh.web.security import Refused, Session

_MAX_VERSION = 100
# An older release day is taken for a slip of the hand, such as a wrong year.
_OLDEST_RELEASE = timedelta(days=92)
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_HAS_WORK_ORDER = (CardStatus.IN_REPAIR, CardStatus.MEASURING, CardStatus.CLOSED)
# The chart begins some days before the card, so that the jump is seen, and ends with a year.
_DAYS_BEFORE, _LEAST_DAYS, _MOST_DAYS = 14, 30, 365
# The forms that give back what was written when they are refused. Their names are places on the page too.
_FIELDS = {"decision": ("reason", "note"), "cause": ("note",), "release": ("by", "version", "day")}
_HISTORY = 200  # more than one card ever has


def heading_of(panel: Panel, language: str, card: Card) -> str:
    """What the card is about, in a plain sentence."""
    if panel.projects and (found := panel.projects.titles([card.id], language).get(card.id)):
        return found.text
    problem = panel.problem_of(card.draft.problem_id) if panel.problem_of else None
    if problem is None:
        return panel.title_of(language, card, None)
    return titles.title(card.draft.cause, problem.key, language).text


def place_of(panel: Panel, card: Card) -> tuple[str, str]:
    """The step of `ui.path` where the card stands, and its tone. Only what waits for the owner is a "turn"."""
    if card.status == CardStatus.OPEN:
        return "decision", "turn"
    if card.status in (CardStatus.LATER, CardStatus.REJECTED):
        return "decision", "stopped"
    if card.status == CardStatus.CLOSED:
        return "done", "run"
    if panel.waits(card):
        return "release", "turn"
    work = panel.desk.work(card) if panel.desk else None
    newest = work.changes[0] if work and work.changes else None
    released = bool(card.release_version or card.release_day)
    # A rollback that failed leaves the day of the release on the card, also while it is measured. A release
    # by hand after one that failed leaves no healthy step, and then what the card says is right.
    if (newest is not None and newest.last_step == ReleaseStep.FAILED
            and (not released or any(step == ReleaseStep.HEALTHY for step, _ in newest.steps))):
        return "release", "stopped"
    if card.status == CardStatus.MEASURING:
        return "measure", "run"
    if released:
        return "release", "run"
    if work is None or work.state in ("waiting", "working", "later"):
        return "fix", "run"
    if newest is not None and newest.steps:
        return "release", "stopped" if newest.last_step == ReleaseStep.ROLLED_BACK else "run"
    if newest is not None and newest.outdated and work.state == "ready":
        return "fix", "run"  # main has overtaken the change, and the workshop writes it again by itself
    if newest is None or newest.over:
        return "fix", "stopped" if work.state != "off" or newest is not None else "run"
    return "release", "run"


def state_of(panel: Panel, card: Card) -> tuple[str, str]:
    """The key of the words for the state of one card, and their tone. They agree with the path of the card."""
    if card.status not in (CardStatus.IN_REPAIR, CardStatus.MEASURING):
        return f"status.{card.status}", "turn" if card.status == CardStatus.OPEN else ""
    step, tone = place_of(panel, card)
    if tone == "turn":
        return "project.change_waits", "turn"
    if tone == "stopped":
        return "state.stopped", "bad"
    return "state.release" if step == "release" else f"status.{card.status}", "run"


def what_stopped(panel: Panel, card: Card) -> str | None:
    """What holds up a card that somebody works on: the "release", the "workshop", the last "change"
    or a finished change that is "outdated" while nobody writes it again."""
    step, tone = place_of(panel, card)
    if tone != "stopped" or card.status not in (CardStatus.IN_REPAIR, CardStatus.MEASURING):
        return None
    work = panel.desk.work(card)  # without the workshop nothing stops
    if step == "release" and work.changes[0].last_step == ReleaseStep.FAILED:
        return "release"
    if step == "fix" and work.reason:
        return "workshop"
    return "outdated" if step == "fix" and work.changes[0].outdated else "change"


def _too_long(note: str | None) -> bool:
    try:
        owner_note(note)
    except ValueError:
        return True
    return False


def add(app: FastAPI, panel: Panel) -> None:
    def chart_of(language: str, card: Card):
        if panel.projects is None:
            return None
        age = (panel.clock().astimezone(UTC).date() - card.created_at.astimezone(UTC).date()).days
        days = min(max(age + _DAYS_BEFORE, _LEAST_DAYS), _MOST_DAYS)
        return story.card_chart(panel, language, card.id, days)

    def chart_label(card: Card) -> str:
        problem = panel.problem_of(card.draft.problem_id) if panel.problem_of else None
        repeated = problem is not None and problem.key.kind == ProblemKind.REPEATED_WORK
        return "chart.repeated" if repeated else "chart.errors"

    def events_of(language: str, card: Card) -> list[dict]:
        if panel.projects is None:
            return []
        found = panel.projects.history(panel.zone, card_id=card.id, limit=_HISTORY).events
        days = story.days(panel, language, found, app_names=False, card_names=False)
        for day in days:
            for entry in day["entries"]:
                entry["href"] = ""  # it would lead to this very page
        return days

    @app.get("/cards/{card_id}")
    async def card_page(request: Request, card_id: str):
        session = panel.session_of(request)
        if session is None:
            return panel.sign_in_first(request)
        card = panel.find_card(card_id)
        language = panel.language_of(request)
        written = written_in(session, card)
        notice = panel.take_notice(request)
        step, tone = place_of(panel, card)
        app = panel.projects.app(card.app_id) if panel.projects else None
        return panel.page(
            request,
            "card.html",
            area="card",
            app_id=card.app_id,
            # What is wrong with a form is said beside it, not at the top.
            notice=None if written else notice,
            refused=notice if written else None,
            written=written or {"form": ""},
            heading=heading_of(panel, language, card),
            step=step,
            tone=tone,
            state=state_of(panel, card),
            stopped=what_stopped(panel, card),
            found_on=written_day(language, card.created_at.astimezone(panel.zone).date()),
            chart=chart_of(language, card),
            chart_label=chart_label(card),
            events=events_of(language, card),
            release_by="day" if app and app.release_by == "date" else "version",
            past_fixes=list(reversed(panel.cards.history(card.draft.problem_id, before_card=card.id))),
            back_to=f"/projects/{card.app_id}" if panel.projects else "/",
            back_text=panel.app_name(card.app_id) if panel.projects else None,
            has_work_order=card.status in _HAS_WORK_ORDER,
            today=panel.clock().date().isoformat(),
            reasons=list(RejectReason),
            ratings=list(CauseRating),
            note_limit=NOTE_LIMIT,
            work=panel.desk.work(card) if panel.desk else None,
            takes=bool(panel.desk and panel.desk.workshop_takes(card)),
            releases_on=bool(panel.desk and panel.desk.releases_on(card.app_id)),
            paused=bool(panel.desk and panel.desk.paused(card.app_id)),
            by_rules=(passed := panel.desk and panel.desk.passed_by_rules(card)) and panel.moment_of(language, passed),
            **panel.view(language, card),
        )

    @app.get("/cards/{card_id}/work-order")
    async def work_order(request: Request, card_id: str):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        card = panel.find_card(card_id)
        if card.status not in _HAS_WORK_ORDER:
            raise Refused(404, "error.no_work_order")
        order = panel.cards.work_order(card.id)
        if panel.config.demo:
            order = f"> {DEMO_MARK}\n\n{order}"
        return Response(
            order,
            media_type="text/markdown",
            headers={"Content-Disposition": f'attachment; filename="work-order-{card.id}.md"'},
        )

    def answer(session: Session, card: Card, key: str, **values: str) -> RedirectResponse:
        # Redirecting after a change means that reloading the page does not repeat it.
        session.notice = (key, values)
        return panel.redirect(f"/cards/{card.id}")

    def refuse(session: Session, card: Card, name: str, key: str, form: dict[str, str]) -> RedirectResponse:
        """Go back to the form `name` of the card, with what was written in it."""
        kept = {field: form.get(field, "") for field in _FIELDS[name]}
        # `text` uses only the values that a message names, so these can travel with it and go when it is shown.
        session.notice = (key, {"form": name, "card": str(card.id), **kept})
        return panel.redirect(f"/cards/{card.id}#{name}")

    def written_in(session: Session, card: Card) -> dict[str, str]:
        """What the last form of this card held, when it was refused."""
        values = session.notice[1] if session.notice else {}
        return values if values.get("card") == str(card.id) and "form" in values else {}

    @app.post("/cards/{card_id}/decision")
    async def decide(request: Request, card_id: str):
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(card_id)
        session, form = changed
        card = panel.find_card(card_id)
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
                return refuse(session, card, "decision", "notice.need_reason", form)
        note = form.get("note") if decision == Decision.NO else None
        if _too_long(note):
            return refuse(session, card, "decision", "notice.note_too_long", form)
        try:
            decided = panel.cards.decide(card.id, decision, panel.clock(), reason, note)
        except NotAllowed:
            return answer(session, card, "notice.already_decided")
        except ValueError:
            return answer(session, card, "notice.not_saved")
        if decision == Decision.LATER and decided.hidden_until:
            day = written_day(panel.language_of(request), decided.hidden_until)
            return answer(session, card, "notice.later", day=day)
        if decision == Decision.YES and panel.desk and panel.desk.workshop_takes(decided):
            return answer(session, card, "notice.yes_workshop")
        return answer(session, card, f"notice.{decision}")

    @app.post("/cards/{card_id}/again")
    async def write_again(request: Request, card_id: str):
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(card_id)
        session, _ = changed
        card = panel.find_card(card_id)
        try:
            if panel.desk is None:
                raise NotAllowed
            panel.desk.again(card, panel.clock())
        except NotAllowed:
            return answer(session, card, "notice.not_again")
        return answer(session, card, "notice.again")

    @app.post("/cards/{card_id}/cause")
    async def rate_cause(request: Request, card_id: str):
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(card_id)
        session, form = changed
        card = panel.find_card(card_id)
        try:
            rating = CauseRating(form.get("rating", ""))
        except ValueError:
            return answer(session, card, "notice.bad_input")
        if card.draft.cause is None:
            return answer(session, card, "notice.bad_input")
        if _too_long(form.get("note")):
            return refuse(session, card, "cause", "notice.note_too_long", form)
        try:
            panel.cards.rate_cause(card.id, rating, panel.clock(), form.get("note"))
        except ValueError:
            return answer(session, card, "notice.not_saved")
        return answer(session, card, "notice.cause_saved")

    @app.post("/cards/{card_id}/release")
    async def set_release(request: Request, card_id: str):
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(card_id)
        session, form = changed
        card = panel.find_card(card_id)
        if card.status != CardStatus.IN_REPAIR:
            return answer(session, card, "notice.not_in_repair")
        wrong = release_error(form)
        if wrong is None:
            by_day = chosen(form) == "day"
            try:
                panel.cards.set_release(
                    card.id, version=None if by_day else form["version"].strip(),
                    day=date.fromisoformat(form["day"].strip()) if by_day else None)
            except ValueError:
                wrong = "notice.not_saved"
        if wrong is not None:
            return refuse(session, card, "release", wrong, form)
        return answer(session, card, "notice.release_saved")

    def chosen(form: dict[str, str]) -> str:
        # A form without the choice comes from a page opened before there was one.
        return form.get("by") or ("version" if form.get("version", "").strip() else "day")

    def release_error(form: dict[str, str]) -> str | None:
        """The message about what is wrong. The field that was not chosen may hold anything."""
        version, day = form.get("version", "").strip(), form.get("day", "").strip()
        if "by" not in form and bool(version) == bool(day):
            return "notice.version_or_day"
        if chosen(form) == "version":
            return "notice.need_version" if not version else "notice.version_too_long" if len(version) > _MAX_VERSION else None
        if chosen(form) != "day":
            return "notice.bad_input"
        if not day:
            return "notice.need_day"
        try:
            if not _ISO_DAY.fullmatch(day):
                raise ValueError
            found = date.fromisoformat(day)
        except ValueError:
            return "notice.not_a_date"
        today = panel.clock().date()
        if found > today:
            return "notice.future_day"
        return "notice.day_too_old" if today - found > _OLDEST_RELEASE else None
