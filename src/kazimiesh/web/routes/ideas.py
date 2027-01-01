"""The owner's ideas: the tab of a project, the card of one idea and what the owner answers to it.

Every form of a decision carries the state it was drawn from, so that an old page changes nothing.
Words of the owner, a model and a profile reach the page only as text, and reach no log."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import UTC, date, timedelta

from fastapi import FastAPI, Request
from starlette.responses import Response

from kazimiesh.core.profiles import Profile
from kazimiesh.core.types import NOTE_LIMIT, Confidence, NotAllowed, Risk, Verdict, owner_note
from kazimiesh.core.words import day as written_day
from kazimiesh.core.words import say
from kazimiesh.diagnosis.risk import names_sensitive_words
from kazimiesh.growth.brief import render
from kazimiesh.growth.draft import choices
from kazimiesh.growth.jobs import AGAIN_AFTER, MOST_TRIES
from kazimiesh.growth.measure import LAST_DAYS
from kazimiesh.growth.store import IdeaUnreadable
from kazimiesh.growth.types import (
    WORDS_LIMIT, ChangeKind, Expected, Idea, IdeaDecision, IdeaDraft, IdeaReject, IdeaStatus, Measure,
    MeasureKind, Size, Stage, size_of,
)
from kazimiesh.web.config import DEMO_MARK
from kazimiesh.web.panel import Panel
from kazimiesh.web.security import Refused, Session, local_path
from kazimiesh.web.texts import keys, number, text

_DOUBLE_CLICK = timedelta(seconds=60)
# A model writes up to 2000 characters a field and may add the list of files, so a card has more room.
_FIELD_LIMIT = 8000
# Polish letters and emoji take several bytes each in a form, so the panel's usual limit is too small here.
_CARD_BYTES = 5 * _FIELD_LIMIT * 12
_WORDS_BYTES = WORDS_LIMIT * 12 + 1000
_TITLE = 90
_MOST_TARGET = 1_000_000_000
_USES = (MeasureKind.ACTION_USE, MeasureKind.OPERATION_USE)
_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_OLDEST_RELEASE = timedelta(days=92)  # as for cards: an older day is a slip of the hand
_WITH_FILE = (IdeaStatus.TALKING, IdeaStatus.BUILDING)
# The order of the groups on the tab: what asks for the owner comes first.
_GROUPS = ("waits", "card", "under_way", "later", "over")
_GROUP_OF = {IdeaStatus.WAITING: "card", IdeaStatus.TALKING: "under_way", IdeaStatus.BUILDING: "under_way",
             IdeaStatus.MEASURING: "under_way", IdeaStatus.LATER: "later"}
_TONES = {IdeaStatus.OPEN: "turn", IdeaStatus.TALKING: "run",
          IdeaStatus.BUILDING: "run", IdeaStatus.MEASURING: "run"}
_VERDICT_TONES = {Verdict.HELPED: "good", Verdict.WORSE: "bad"}
_TEXT_FIELDS = ("seen", "proposal", "serves", "alternative", "why_unsure")


def idea_title(idea: Idea) -> str:
    first = idea.words.split("\n", 1)[0]
    return first if len(first) <= _TITLE else first[:_TITLE].rstrip() + "…"


def _normalised(value: str) -> str:
    return value.replace("\r\n", "\n").strip()  # a form sends two characters for one line break


class _Wrong(Exception):
    """What was written cannot be kept; `key` says why."""


def add(app: FastAPI, panel: Panel, show: Callable) -> None:
    settings = panel.projects.settings

    def find(idea_id: str) -> Idea:
        # At most 18 digits, so that the number fits in the database.
        try:
            idea = panel.ideas.get(int(idea_id)) if re.fullmatch(r"[0-9]{1,18}", idea_id) else None
        except IdeaUnreadable:
            raise Refused(500, "idea.error_unreadable") from None
        if idea is None:
            raise Refused(404, "idea.error_unknown")
        return idea

    def lost(idea_id: str) -> Response:
        return panel.redirect(f"/login?next={local_path(f'/ideas/{idea_id}')}&lost=1")

    def done(session: Session, idea: Idea, key: str) -> Response:
        session.notice = (key, {})
        return panel.redirect(f"/ideas/{idea.id}")

    async def changing(request: Request, idea_id: str, limit: int | None = None):
        """The session, form and idea of a change, or the answer that sends the visitor to sign in."""
        changed = await (panel.change(request) if limit is None else panel.change(request, limit=limit))
        if changed is None:
            return None, None, None, lost(idea_id)
        return *changed, find(idea_id), None

    # The tab of a project.

    def listed(request: Request, app_id: str, status: int = 200, written: str = "", wrong: str | None = None):
        def values(language: str, own: list) -> dict[str, object]:
            groups: dict[str, list] = {name: [] for name in _GROUPS}
            for idea in reversed(panel.ideas.list()):
                if idea.app_id != app_id:
                    continue
                asks = panel.idea_waits(idea)
                state = panel.idea_state(idea)
                groups["waits" if asks else _GROUP_OF.get(idea.status, "over")].append({
                    "id": idea.id, "title": idea_title(idea), "state": state,
                    "tone": "turn" if asks else _TONES.get(idea.status, ""),
                    "day": written_day(language, idea.created_at.astimezone(panel.zone).date()),
                })
            return {
                "groups": [(name, found) for name, found in groups.items() if found],
                "written": written,
                "refused": wrong and text(language, wrong, limit=WORDS_LIMIT),
                "words_limit": WORDS_LIMIT,
            }

        return show(request, app_id, "ideas", values, status)

    @app.get("/projects/{app_id}/ideas")
    async def project_ideas(request: Request, app_id: str):
        return listed(request, app_id)

    @app.post("/projects/{app_id}/ideas")
    async def create(request: Request, app_id: str):
        changed = await panel.change(request, limit=_WORDS_BYTES)
        if changed is None:
            return panel.redirect(f"/login?next={local_path(f'/projects/{app_id}/ideas')}&lost=1")
        _, form = changed
        app_settings = panel.projects.app(app_id)
        if app_settings is None:
            raise Refused(404, "error.no_project")
        words = _normalised(form.get("words", ""))
        now = panel.clock()
        for idea in panel.ideas.list(project=app_settings.project_id):
            if idea.app_id == app_id and idea.words == words and now - idea.created_at < _DOUBLE_CLICK:
                return panel.redirect(f"/ideas/{idea.id}")
        try:
            idea = panel.ideas.create(app_id, words, now)
        except ValueError:
            wrong = ("idea.words_empty" if not words else
                     "idea.words_too_long" if len(words) > WORDS_LIMIT else "idea.words_invalid")
            return listed(request, app_id, 400, form.get("words", ""), wrong)
        return panel.redirect(f"/ideas/{idea.id}")

    # One idea.

    def profile_of(idea: Idea) -> Profile | None:
        return settings.profile_of(idea.app_id)

    def measures_of(idea: Idea) -> dict[str, Measure]:
        """The measures the owner can choose from, by the ids the model is offered."""
        app_settings = panel.projects.app(idea.app_id)
        offered = [] if app_settings is None else choices(app_settings, profile_of(idea), lambda *_: None)
        found = {choice.id: choice.measure for choice in offered}
        expected = idea.draft and idea.draft.expected
        if expected:  # such as the use of a new function, which no profile lists
            found.setdefault(_measure_id(expected.measure), expected.measure)
        return found

    def expected_lines(language: str, idea: Idea) -> list[str]:
        expected = idea.draft.expected
        if expected is None:
            return [text(language, "idea.expect.none")]
        return [expectation(language, expected, idea.app_id, profile_of(idea)),
                text(language, "idea.expect.when", days=expected.days)]

    def form_values(language: str, idea: Idea) -> dict[str, str]:
        draft = idea.draft
        if draft is None:
            # No kind is chosen for the owner: it sets the size of the change.
            return {**dict.fromkeys(_TEXT_FIELDS, ""), "change": "",
                    "confidence": str(Confidence.MEDIUM), "measure": "none", "target": ""}
        target = measure = ""
        if draft.expected:
            measure = _measure_id(draft.expected.measure)
            target = _shown_value(language, draft.expected.measure.kind, draft.expected.target)
        return {**{name: getattr(draft, name) for name in _TEXT_FIELDS}, "change": str(draft.change),
                "confidence": str(draft.confidence), "measure": measure or "none", "target": target}

    def other_releases(language: str, idea: Idea) -> list[dict[str, str]]:
        """What else went out while the result was measured: it may be the real cause."""
        if idea.release_day is None:
            return []
        expected = idea.draft.expected if idea.draft else None
        first = idea.release_day - timedelta(days=expected.days if expected else 28)
        last = min(idea.release_day + timedelta(days=LAST_DAYS), panel.clock().date())
        # Nobody named the version of a release given by day: it is the one first downloaded on that
        # day or, by the night's download, on the next.
        own = idea.release_version or next(
            (version for version, _ in panel.projects.new_versions(
                idea.app_id, idea.release_day, idea.release_day + timedelta(days=1))), None)
        found = [
            (other.release_day, text(language, "idea.other_idea", id=other.id,
                                     day=written_day(language, other.release_day)), f"/ideas/{other.id}")
            for other in panel.ideas.list(project=idea.project)
            if other.id != idea.id and other.app_id == idea.app_id
            and other.release_day and first <= other.release_day <= last
        ]
        found += [
            (card.release_day, text(language, "idea.other_card", id=card.id,
                                    day=written_day(language, card.release_day)), f"/cards/{card.id}")
            for card in panel.cards.list()
            if card.app_id == idea.app_id and card.release_day and first <= card.release_day <= last
        ]
        found += [
            (seen, text(language, "idea.other_version", version=version, day=written_day(language, seen)), "")
            for version, seen in panel.projects.new_versions(idea.app_id, first, last)
            if version != own
        ]
        return [{"text": line, "href": href} for _, line, href in sorted(found)]

    def failure_of(language: str, idea: Idea) -> str | None:
        """Why there is no card yet, when the owner has something to do about it."""
        code = idea.failure
        if code is None:
            if idea.status != IdeaStatus.WAITING or idea.tries < MOST_TRIES:
                return None
            # A draft that is being written looks the same, until it has had its time.
            tried = panel.ideas.tried_at(idea.id)
            if tried is not None and panel.clock() - tried < AGAIN_AFTER:
                return None
            return text(language, "idea.failure.interrupted")
        if code.startswith("status_"):
            return text(language, "idea.failure.status", code=code.removeprefix("status_"))
        known = f"idea.failure.{code}"
        return text(language, known) if known in keys(language) else text(language, "idea.failure.other", code=code)

    def page(request: Request, idea: Idea, status: int = 200, *, wrong: str | None = None,
             written: Mapping[str, str] | None = None, notice: str | None = None,
             unsaved: Mapping[str, str] | None = None) -> Response:
        language = panel.language_of(request)
        record = panel.ideas.record(idea.id)
        app_settings = panel.projects.app(idea.app_id)
        asks = panel.idea_waits(idea)
        draft = idea.draft
        judging = (idea.status == IdeaStatus.CLOSED and record.verdict == Verdict.NOT_ENOUGH_DATA)
        uses = draft is not None and draft.expected is not None and draft.expected.measure.kind in _USES
        failure = failure_of(language, idea)
        build = panel.desk.build(idea) if panel.desk else None
        builds = bool(panel.desk and panel.desk.builds(idea.app_id))
        # Without the file as the main way: the service builds it.
        alone = idea.status == IdeaStatus.BUILDING and builds and (build is None or build.state != "by_hand")
        values = None
        if idea.status in (IdeaStatus.WAITING, IdeaStatus.OPEN):
            values = {**form_values(language, idea), **(written or {})}
        share = lambda value: (text(language, "idea.no_value") if value is None else  # noqa: E731
                               _shown_value(language, draft.expected.measure.kind, value, percent=True,
                                            places=1 if draft.expected.measure.kind == MeasureKind.STEP_SHARE else 2)
                               if draft.expected else number(language, value))
        return panel.page(
            request, "idea.html", status, area="card", app_id=idea.app_id,
            notice=wrong and text(language, wrong, limit=WORDS_LIMIT) or notice,
            idea=idea, unsaved=unsaved, heading=idea_title(idea), draft=draft, record=record, values=values, written=written,
            state=panel.idea_state(idea), build=build, builds=builds, alone=alone,
            started_alone=build is not None and record.decision is None and panel.ideas.started_alone(idea.id),
            too_few=panel.ideas.entries_too_few(idea, panel.clock().astimezone(UTC).date())
            if idea.status in (IdeaStatus.OPEN, IdeaStatus.BUILDING) and idea.release_day is None else None,
            tone="turn" if asks else _TONES.get(idea.status, ""),
            verdict_tone=_VERDICT_TONES.get(record.verdict, ""),
            back=f"/projects/{idea.app_id}/ideas", app_name=panel.app_name(idea.app_id),
            hidden_until=idea.hidden_until and written_day(language, idea.hidden_until),
            released=idea.release_day and written_day(language, idea.release_day),
            large=draft is not None and draft.size == Size.LARGE,
            expected=expected_lines(language, idea) if draft else [],
            seen=draft.seen if draft else "",
            measures=[(found, _option(language, measure)) for found, measure in measures_of(idea).items()],
            changes=list(ChangeKind), confidences=list(Confidence), reasons=list(IdeaReject),
            stages=[stage for stage in Stage if stage != idea.stage], recorded=_recorded(idea),
            failure=failure, judging=judging,
            unused=record.verdict == Verdict.NO_CHANGE and uses,
            before=share(record.before), after=share(record.after),
            others=other_releases(language, idea) if idea.status in (IdeaStatus.MEASURING, IdeaStatus.CLOSED) else [],
            has_file=draft is not None and (idea.status == IdeaStatus.TALKING
                                            or idea.status == IdeaStatus.BUILDING and panel.ideas.held(idea.id)),
            can_take_over=draft is not None and idea.status == IdeaStatus.BUILDING
            and not panel.ideas.held(idea.id) and not (build and build.deployed),
            release_by="day" if app_settings and app_settings.release_by == "date" else "version",
            today=panel.clock().date().isoformat(), note_limit=NOTE_LIMIT, field_limit=_FIELD_LIMIT,
        )

    def stale(request: Request, idea_id: int) -> Response:
        # Drawn again from the database, so that the owner sees what has happened since.
        return page(request, panel.ideas.get(idea_id), 409, wrong="idea.stale")

    @app.get("/ideas/{idea_id}")
    async def idea_page(request: Request, idea_id: str):
        if panel.session_of(request) is None:
            return panel.sign_in_first(request)
        idea = find(idea_id)
        return page(request, idea, notice=panel.take_notice(request))

    @app.get("/ideas/{idea_id}/brief.md")
    async def brief(request: Request, idea_id: str):
        if panel.session_of(request) is None:
            return panel.redirect("/login")
        idea = find(idea_id)
        if idea.draft is None or idea.status not in _WITH_FILE:
            raise Refused(404, "idea.no_file")
        # In building, the file is given only for what the service no longer builds: a GET changes
        # nothing, so the owner says so with the button on the page.
        if idea.status == IdeaStatus.BUILDING and not panel.ideas.held(idea.id):
            return panel.redirect(f"/ideas/{idea.id}")
        order = render(idea, profile_of(idea), idea.draft.language, app=panel.projects.app(idea.app_id))
        if panel.config.demo:
            order = f"> {DEMO_MARK}\n\n{order}"
        return Response(order, media_type="text/markdown",
                        headers={"Content-Disposition": f'attachment; filename="idea-{idea.id}.md"'})

    def card_of(idea: Idea, form: Mapping[str, str], language: str) -> IdeaDraft:
        """The card as the owner has it. Size and risk are never read from the form."""
        texts = {name: _normalised(form.get(name, "")) for name in _TEXT_FIELDS}
        if any(len(value) > _FIELD_LIMIT or "\0" in value for value in texts.values()):
            raise _Wrong("idea.too_long")
        if not texts["proposal"]:
            raise _Wrong("idea.need_proposal")
        if not form.get("change"):
            raise _Wrong("idea.need_change")
        try:
            change = ChangeKind(form["change"])
            confidence = Confidence(form.get("confidence", ""))
        except ValueError:
            raise _Wrong("error.bad_form") from None
        draft = idea.draft
        written_in = draft.language if draft else language
        expected = None
        picked = form.get("measure", "")
        if picked != "none":
            measure = measures_of(idea).get(picked)
            if measure is None:
                raise _Wrong("error.bad_form")
            days = draft.expected.days if draft and draft.expected else 28
            expected = Expected(measure, _target(measure, form.get("target", ""), idea, profile_of(idea)), days)
        # What the model's card had can only grow: the owner may not make a change look smaller or safer.
        size = size_of(change, draft is not None and draft.size == Size.LARGE)
        risk = draft.risk if draft else Risk.MEDIUM
        # A text left as the model wrote it was judged then, without what code had added to it.
        typed = [value for name, value in texts.items() if draft is None or value != _normalised(getattr(draft, name))]
        if names_sensitive_words([*typed, idea.words]):
            risk = Risk.HIGH
        return IdeaDraft(
            seen=texts["seen"] or say(written_in, "idea.nodata"), proposal=texts["proposal"],
            serves=texts["serves"], alternative=texts["alternative"] or text(written_in, "idea.do_nothing"),
            change=change, size=size, risk=risk, confidence=confidence,
            why_unsure=texts["why_unsure"], expected=expected, language=written_in,
            # Only a file that still stands in the text, so the owner can take one off and add none.
            files=tuple(path for path in (draft.files if draft else ()) if _stands(path, texts["proposal"])),
        )

    @app.post("/ideas/{idea_id}/publish")
    async def publish(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id, _CARD_BYTES)
        if answer:
            return answer
        kept = {name: form.get(name, "") for name in (*_TEXT_FIELDS, "change", "confidence", "measure", "target")}
        if form.get("shown") != idea.status or idea.status not in (IdeaStatus.WAITING, IdeaStatus.OPEN):
            return overtaken(request, idea.id, form.get("shown"), kept)
        try:
            card = card_of(idea, form, panel.language_of(request))
        except _Wrong as error:
            return page(request, idea, 400, wrong=str(error), written=kept)
        try:
            panel.ideas.publish(idea.id, card, shown=idea.status)
        except NotAllowed:
            return overtaken(request, idea.id, form.get("shown"), kept)
        return done(session, idea, "idea.card_saved")

    def overtaken(request: Request, idea_id: int, shown: str | None, kept: Mapping[str, str]) -> Response:
        """Refuse a card form drawn from a state that has passed, and keep what was typed into it."""
        idea = panel.ideas.get(idea_id)
        if idea.status not in (IdeaStatus.WAITING, IdeaStatus.OPEN):
            # There is no form to put it back into, so it is shown to be copied.
            was = {name: getattr(idea.draft, name) if idea.draft else "" for name in _TEXT_FIELDS}
            typed = {name: kept[name] for name in _TEXT_FIELDS
                     if kept[name].strip() and _normalised(kept[name]) != _normalised(was[name])}
            return page(request, idea, 409, wrong="idea.stale", unsaved=typed)
        # Only what was typed: a field left as the empty form had it must not wipe the card of the model.
        blank = form_values(panel.language_of(request), replace(idea, draft=None))
        typed = {name: value for name, value in kept.items() if value and value != blank[name]}
        arrived = shown == IdeaStatus.WAITING and idea.status == IdeaStatus.OPEN
        return page(request, idea, 409, wrong="idea.card_arrived" if arrived else "idea.stale", written=typed)

    @app.post("/ideas/{idea_id}/decide")
    async def decide(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        try:
            shown = IdeaStatus(form.get("shown", ""))
        except ValueError:
            return stale(request, idea.id)
        if shown != idea.status:
            return stale(request, idea.id)
        try:
            decision = IdeaDecision(form.get("decision", ""))
        except ValueError:
            return page(request, idea, 400, wrong="error.bad_form")
        reason = note = None
        if decision == IdeaDecision.NO:
            note = form.get("note")
            try:
                reason = IdeaReject(form.get("reason", ""))
            except ValueError:
                return page(request, idea, 400, wrong="notice.need_reason", written={"note": note or ""})
            try:
                owner_note(note)
            except ValueError:
                return page(request, idea, 400, wrong="notice.note_too_long", written={"note": note})
        try:
            panel.ideas.decide(idea.id, decision, panel.clock(), reason, note, shown=shown)
        except NotAllowed:
            build = panel.desk.build(panel.ideas.get(idea.id)) if panel.desk else None
            if build is not None and build.deployed:
                return page(request, panel.ideas.get(idea.id), 409, wrong="idea.take_back_first")
            return stale(request, idea.id)
        return done(session, idea, "idea.decided")

    @app.post("/ideas/{idea_id}/build")
    async def build_anew(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        acts = {"again": panel.desk.again, "start": panel.desk.start} if panel.desk else {}
        act = acts.get(form.get("action", ""))
        if act is None:
            return page(request, idea, 400, wrong="error.bad_form")
        try:
            act(idea, panel.clock())
        except NotAllowed:
            return stale(request, idea.id)
        return done(session, idea, "idea.build.ordered")

    @app.post("/ideas/{idea_id}/by-hand")
    async def build_by_hand(request: Request, idea_id: str):
        session, _, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        if idea.draft is None or idea.status != IdeaStatus.BUILDING:
            return stale(request, idea.id)
        try:
            panel.ideas.hold(idea.id, panel.clock())
        except NotAllowed:
            return page(request, panel.ideas.get(idea.id), 409, wrong="idea.take_back_first")
        return done(session, idea, "idea.by_hand_done")

    @app.post("/ideas/{idea_id}/stage")
    async def set_stage(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        try:
            stage = Stage(form.get("stage", ""))
        except ValueError:
            return page(request, idea, 400, wrong="error.bad_form")
        try:
            shown = Stage(form.get("shown", ""))
        except ValueError:
            return stale(request, idea.id)
        try:
            panel.ideas.set_stage(idea.id, stage, shown=shown, now=panel.clock())
        except NotAllowed:
            return stale(request, idea.id)
        return done(session, idea, "idea.stage_saved")

    def release_error(form: Mapping[str, str]) -> str | None:
        if form.get("by") == "version":
            return None if form.get("version", "").strip() else "notice.need_version"
        if form.get("by") != "day":
            return "error.bad_form"
        day = form.get("day", "").strip()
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

    @app.post("/ideas/{idea_id}/release")
    async def set_release(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        if idea.status != IdeaStatus.BUILDING or form.get("shown") != _recorded(idea):
            return stale(request, idea.id)
        wrong = release_error(form)
        if wrong is None:
            by_day = form["by"] == "day"
            try:
                panel.ideas.set_release(
                    idea.id, version=None if by_day else form["version"],
                    day=date.fromisoformat(form["day"].strip()) if by_day else None)
            except NotAllowed:
                return stale(request, idea.id)
            except ValueError as error:
                wrong = "idea.release_under_way" if str(error) == "release_under_way" else "idea.bad_version"
        if wrong is not None:
            kept = {name: form.get(name, "") for name in ("by", "version", "day")}
            return page(request, idea, 400, wrong=wrong, written=kept)
        return done(session, idea, "notice.release_saved")

    @app.post("/ideas/{idea_id}/verdict")
    async def judge(request: Request, idea_id: str):
        session, form, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        try:
            verdict = Verdict(form.get("verdict", ""))
            if verdict == Verdict.NOT_ENOUGH_DATA:
                raise ValueError
        except ValueError:
            return page(request, idea, 400, wrong="error.bad_form")
        try:
            panel.ideas.owner_verdict(idea.id, verdict, panel.clock())
        except NotAllowed:
            return stale(request, idea.id)
        return done(session, idea, "idea.judged")

    @app.post("/ideas/{idea_id}/again")
    async def try_again(request: Request, idea_id: str):
        session, _, idea, answer = await changing(request, idea_id)
        if answer:
            return answer
        try:
            panel.ideas.try_again(idea.id)
        except NotAllowed:
            return stale(request, idea.id)
        return done(session, idea, "idea.again_done")


def _stands(path: str, written: str) -> bool:
    return re.search(rf"(?<![\w./-]){re.escape(path)}(?![\w/-]|\.\w)", written) is not None


def _recorded(idea: Idea) -> str:
    return f"{idea.release_version or ''}|{idea.release_day or ''}"


def expectation(language: str, expected: Expected, app_id: str, profile: Profile | None) -> str:
    """The target of a measure as a plain sentence."""
    measure = expected.measure
    key = f"idea.expect.{measure.kind}"
    if measure.kind == MeasureKind.METRIC:
        metric = next((m for m in (profile.metrics if profile else ())
                       if (m.id, m.app_id) == (measure.name, app_id)), None)
        if metric is not None:
            key += f"_{metric.better}"
    return text(language, key, value=_shown_value(language, measure.kind, expected.target), name=measure.name,
                first=measure.first, last=measure.last)


def _measure_id(measure: Measure) -> str:
    return ":".join([measure.kind, *filter(None, (measure.name, measure.first, measure.last))])


def _option(language: str, measure: Measure) -> str:
    return text(language, f"idea.option.{measure.kind}", name=measure.name, first=measure.first, last=measure.last)


def _shown_value(language: str, kind: MeasureKind, value: float, *, percent: bool = False,
                 places: int | None = None) -> str:
    share = kind == MeasureKind.STEP_SHARE
    shown = value * 100 if share else value
    # Without `places` the number is exact: a target goes back into its field as it was.
    written = f"{shown if places is None else round(shown, places):.10g}"
    if language == "pl":
        written = written.replace(".", ",")
    return written + "%" if share and percent else written


def _target(measure: Measure, written: str, idea: Idea, profile: Profile | None) -> float:
    try:
        value = float(written.strip().replace(",", "."))
    except ValueError:
        raise _Wrong("idea.bad_target") from None
    lower = measure.kind == MeasureKind.METRIC and any(
        (m.id, m.app_id, m.better) == (measure.name, idea.app_id, "lower") for m in (profile.metrics if profile else ()))
    most = 100 if measure.kind == MeasureKind.STEP_SHARE else _MOST_TARGET
    # A load time or a count of errors may aim at nothing; a use of nothing is no aim. NaN fails both.
    if not (math.isfinite(value) and (value >= 0 if lower else value > 0) and value <= most):
        raise _Wrong("idea.bad_target")
    return value / 100 if measure.kind == MeasureKind.STEP_SHARE else value
