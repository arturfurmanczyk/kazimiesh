"""A finished change of the workshop, and the yes or no to it. The same for a card and for an idea."""

from __future__ import annotations

import re

from fastapi import FastAPI, Request
from starlette.responses import Response

from kazimiesh.changes.desk import Subjected
from kazimiesh.changes.store import ChangeView
from kazimiesh.core.types import NotAllowed
from kazimiesh.growth.store import IdeaUnreadable
from kazimiesh.growth.types import Idea
from kazimiesh.web.diff import parse, visible_text
from kazimiesh.web.panel import Panel
from kazimiesh.web.place import place_of
from kazimiesh.web.routes.cards import heading_of
from kazimiesh.web.routes.ideas import idea_title
from kazimiesh.web.security import Refused
from kazimiesh.web.texts import text


def add(app: FastAPI, panel: Panel) -> None:
    def find_idea(idea_id: str) -> Idea:
        try:
            found = (panel.ideas.get(int(idea_id))
                     if panel.ideas and re.fullmatch(r"[0-9]{1,18}", idea_id) else None)
        except IdeaUnreadable:
            raise Refused(500, "idea.error_unreadable") from None
        if found is None:
            raise Refused(404, "idea.error_unknown")
        return found

    for kind, find in (("cards", panel.find_card), ("ideas", find_idea)):
        _add_for(app, panel, kind, find)


def _add_for(app: FastAPI, panel: Panel, kind: str, find) -> None:
    named = f"{kind[:-1]}_id"
    address = f"/{kind}/{{{named}}}/changes/{{commit}}"

    def find_change(subject_id: str, commit: str) -> tuple[Subjected, ChangeView]:
        """Give a change only at the address of its own card or idea and its exact commit."""
        found = find(subject_id)
        view = panel.desk.change(found, commit) if panel.desk and re.fullmatch(r"[0-9a-f]{40}", commit) else None
        if view is None:
            raise Refused(404, "error.no_change")
        return found, view

    def about(language: str, found: Subjected, view: ChangeView) -> dict[str, object]:
        """What differs between the page of a change of a card and of an idea."""
        waiting = panel.desk.waiting(found)
        mine = waiting is not None and waiting.change.commit == view.change.commit
        if isinstance(found, Idea):
            return {"heading": idea_title(found), "title": idea_title(found), "what": found.draft.proposal,
                    "step": None, "tone": "turn" if mine else "", "my_turn": mine,
                    "back_text": text(language, "idea.diff.back"),
                    # Without a question it goes out by itself, so only stopping it is offered.
                    "alone": not mine and view.answer is None,
                    "reject_hint": text(language, "idea.diff.reject_hint"),
                    "releases_off_hint": text(language, "idea.diff.releases_off_hint")}
        shown = panel.view(language, found)
        step, tone, _ = place_of(panel, found)
        return shown | {
            "heading": heading_of(panel, language, found), "what": found.draft.fix, "step": step, "tone": tone,
            "my_turn": mine, "back_text": text(language, "change.back"), "alone": False,
            "reject_hint": text(language, "change.reject_hint"),
            "releases_off_hint": text(language, "change.releases_off_hint")}

    @app.get(address)
    async def change_page(request: Request, commit: str):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        subject_id = request.path_params[named]
        found, shown = find_change(subject_id, commit)
        language = panel.language_of(request)
        return panel.page(
            request, "change.html", area="change", app_id=found.app_id, notice=panel.take_notice(request),
            change=shown, files=parse(shown.material.diff), base=f"/{kind}/{found.id}",
            review=visible_text(shown.material.review),
            sensitive=panel.desk.sensitive_files(shown), releases_on=panel.desk.releases_on(found.app_id),
            can_take_back=shown.can_roll_back and panel.desk.can_take_back(found.app_id),
            can_decide=panel.desk.can_decide(found, shown), saved=panel.moment_of(language, shown.saved_at),
            steps=[(step, panel.moment_of(language, moment)) for step, moment in shown.progress],
            **about(language, found, shown),
        )

    @app.get(address + "/patch")
    async def patch(request: Request, commit: str):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        found, shown = find_change(request.path_params[named], commit)
        return Response(
            shown.material.diff, media_type="text/plain",
            headers={"Content-Disposition":
                     f'attachment; filename="{kind[:-1]}-{found.id}-{commit[:12]}.patch"'})

    @app.post(address + "/decision")
    async def decide_change(request: Request, commit: str):
        """The commit stands in the address of the form, so a yes can only mean the diff that was shown."""
        subject_id = request.path_params[named]
        changed = await panel.change(request)
        if changed is None:
            return panel.lost(subject_id, kind)
        session, form = changed
        found, shown = find_change(subject_id, commit)
        acts = {"approve": panel.desk.approve, "reject": panel.desk.reject, "roll_back": panel.desk.roll_back}
        decision = form.get("decision", "")
        if decision not in acts:
            session.notice = ("notice.bad_input", {})
        else:
            try:
                acts[decision](found, shown, panel.clock())
                session.notice = (f"notice.change_{decision}", {})
            except NotAllowed:
                session.notice = ("notice.change_moved_on", {})
        return panel.redirect(f"/{kind}/{found.id}/changes/{commit}")
