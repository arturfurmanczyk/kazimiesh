"""A card and what the owner answers to it."""

from __future__ import annotations

import re
from datetime import date, timedelta

from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse, Response

from kazimiesh.core.types import NOTE_LIMIT, Card, CardStatus, CauseRating, Decision, NotAllowed, RejectReason, owner_note
from kazimiesh.core.words import day as written_day
from kazimiesh.web.config import DEMO_MARK
from kazimiesh.web.panel import Panel
from kazimiesh.web.security import Refused, Session

_MAX_VERSION = 100
# An older release day is taken for a slip of the hand, such as a wrong year.
_OLDEST_RELEASE = timedelta(days=92)
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_HAS_WORK_ORDER = (CardStatus.IN_REPAIR, CardStatus.MEASURING, CardStatus.CLOSED)


def _too_long(note: str | None) -> bool:
    try:
        owner_note(note)
    except ValueError:
        return True
    return False


def add(app: FastAPI, panel: Panel) -> None:
    @app.get("/cards/{card_id}")
    async def card_page(request: Request, card_id: str):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        card = panel.find_card(card_id)
        return panel.page(
            request,
            "card.html",
            area="card",
            app_id=card.app_id,
            notice=panel.take_notice(request),
            history=list(reversed(panel.cards.history(card.draft.problem_id, before_card=card.id))),
            back_to=f"/projects/{card.app_id}" if panel.projects else "/",
            back_text="back.project" if panel.projects else "back",
            has_work_order=card.status in _HAS_WORK_ORDER,
            today=panel.clock().date().isoformat(),
            reasons=list(RejectReason),
            ratings=list(CauseRating),
            note_limit=NOTE_LIMIT,
            work=panel.desk.work(card) if panel.desk else None,
            takes=bool(panel.desk and panel.desk.workshop_takes(card)),
            paused=bool(panel.desk and panel.desk.paused(card.app_id)),
            by_rules=(passed := panel.desk and panel.desk.passed_by_rules(card)) and panel.moment_of(panel.language_of(request), passed),
            **panel.view(panel.language_of(request), card),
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
                return answer(session, card, "notice.need_reason")
        note = form.get("note") if decision == Decision.NO else None
        if _too_long(note):
            return answer(session, card, "notice.note_too_long")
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
            return answer(session, card, "notice.note_too_long")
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
            today = panel.clock().date()
            if day > today:
                return answer(session, card, "notice.future_day")
            if today - day > _OLDEST_RELEASE:
                return answer(session, card, "notice.day_too_old")
        try:
            panel.cards.set_release(card.id, version=version or None, day=day)
        except ValueError:
            return answer(session, card, "notice.not_saved")
        return answer(session, card, "notice.release_saved")
