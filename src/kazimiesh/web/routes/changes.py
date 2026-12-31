"""A finished change of the workshop, and the yes or no to it."""

from __future__ import annotations

import re

from fastapi import FastAPI, Request
from starlette.responses import Response

from kazimiesh.changes.store import ChangeView
from kazimiesh.core.types import Card, NotAllowed
from kazimiesh.web.diff import parse, visible_text
from kazimiesh.web.panel import Panel
from kazimiesh.web.place import place_of
from kazimiesh.web.routes.cards import heading_of
from kazimiesh.web.security import Refused


def add(app: FastAPI, panel: Panel) -> None:
    def find_change(card_id: str, commit: str) -> tuple[Card, ChangeView]:
        """Give a change only at the address of its own card and its exact commit."""
        card = panel.find_card(card_id)
        view = panel.desk.change(card, commit) if panel.desk and re.fullmatch(r"[0-9a-f]{40}", commit) else None
        if view is None:
            raise Refused(404, "error.no_change")
        return card, view

    @app.get("/cards/{card_id}/changes/{commit}")
    async def change_page(request: Request, card_id: str, commit: str):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        card, shown = find_change(card_id, commit)
        language = panel.language_of(request)
        waiting = panel.desk.waiting(card)
        step, tone, _ = place_of(panel, card)
        return panel.page(
            request, "change.html", area="change", app_id=card.app_id, notice=panel.take_notice(request), change=shown, files=parse(shown.material.diff),
            heading=heading_of(panel, language, card), step=step, tone=tone,
            my_turn=waiting is not None and waiting.change.commit == shown.change.commit,
            review=visible_text(shown.material.review),
            sensitive=panel.desk.sensitive_files(shown), releases_on=panel.desk.releases_on(card.app_id),
            can_take_back=shown.can_roll_back and panel.desk.can_take_back(card.app_id),
            can_decide=panel.desk.can_decide(card, shown), saved=panel.moment_of(language, shown.saved_at),
            steps=[(step, panel.moment_of(language, moment)) for step, moment in shown.progress], **panel.view(language, card),
        )

    @app.get("/cards/{card_id}/changes/{commit}/patch")
    async def patch(request: Request, card_id: str, commit: str):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        card, shown = find_change(card_id, commit)
        return Response(
            shown.material.diff, media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="card-{card.id}-{commit[:12]}.patch"'})

    @app.post("/cards/{card_id}/changes/{commit}/decision")
    async def decide_change(request: Request, card_id: str, commit: str):
        """The commit stands in the address of the form, so a yes can only mean the diff that was shown."""
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(card_id)
        session, form = changed
        card, shown = find_change(card_id, commit)
        acts = {"approve": panel.desk.approve, "reject": panel.desk.reject, "roll_back": panel.desk.roll_back}
        decision = form.get("decision", "")
        if decision not in acts:
            session.notice = ("notice.bad_input", {})
        else:
            try:
                acts[decision](card, shown, panel.clock())
                session.notice = (f"notice.change_{decision}", {})
            except NotAllowed:
                session.notice = ("notice.change_moved_on", {})
        return panel.redirect(f"/cards/{card.id}/changes/{commit}")
