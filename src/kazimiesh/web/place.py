"""Where a card stands on its path. One place for all pages, so that no two of them disagree."""

from __future__ import annotations

from typing import NamedTuple

from kazimiesh.core.changes import ReleaseStep
from kazimiesh.core.types import Card, CardStatus
from kazimiesh.web.panel import Panel


class Place(NamedTuple):
    step: str  # of `ui.path`
    tone: str  # only what waits for the owner is a "turn"
    why: str | None = None  # the name of the text that says what stopped an approved card


def place_of(panel: Panel, card: Card) -> Place:
    if card.status == CardStatus.OPEN:
        return Place("decision", "turn")
    if card.status in (CardStatus.LATER, CardStatus.REJECTED):
        return Place("decision", "stopped")
    if panel.waits(card):
        return Place("release", "turn")
    work = panel.desk.work(card) if panel.desk else None
    newest = work.changes[0] if work and work.changes else None
    released = bool(card.release_version or card.release_day)
    if newest is not None and newest.last_step == ReleaseStep.FAILED:
        # Taking back can fail after the release was saved on the card. A release by hand that
        # followed a failed one leaves no healthy step, and then the card is right.
        if not released or any(step == ReleaseStep.HEALTHY for step, _ in newest.steps):
            return Place("release", "stopped", "today.release_stopped")
    if card.status == CardStatus.CLOSED:
        return Place("done", "run")
    if card.status == CardStatus.MEASURING:
        return Place("measure", "run")
    if released:
        return Place("release", "run")
    if work is None or work.state in ("waiting", "working", "later"):
        return Place("fix", "run")
    if newest is not None and not newest.over:
        return Place("release", "run")
    if newest is not None and newest.last_step == ReleaseStep.ROLLED_BACK:
        return Place("release", "stopped", "today.change_over")
    if work.state == "stopped":
        return Place("fix", "stopped", f"repair.{work.reason}")
    if newest is not None and work.state == "off":
        return Place("fix", "stopped", "today.by_hand")
    if newest is not None and newest.outdated and newest.code == "closed_path":
        return Place("fix", "stopped", "code.closed_path")
    # The workshop writes again by itself after a change that main has overtaken.
    if newest is not None and not newest.outdated:
        return Place("fix", "stopped", f"repair.{work.reason}" if work.reason else "today.change_over")
    return Place("fix", "run")


def state_of(panel: Panel, card: Card) -> tuple[str, str]:
    """The name of the text for the state of one card, and its tone. They agree with the path of the card."""
    step, tone, why = place_of(panel, card)
    if why is not None:  # also on a closed card, when taking its fix back has failed
        return "state.stopped", "bad"
    if card.status not in (CardStatus.IN_REPAIR, CardStatus.MEASURING):
        return f"status.{card.status}", "turn" if card.status == CardStatus.OPEN else ""
    if tone == "turn":
        return "project.change_waits", "turn"
    return "state.release" if step == "release" else f"status.{card.status}", "run"


def stopped_of(why: str | None) -> str | None:
    """The name of the text about what stopped the card, on its own page: there the reason stands below."""
    if why is not None and why.startswith("repair."):
        return "card.stopped_workshop"
    return {"today.release_stopped": "card.stopped_release", "today.change_over": "card.stopped_change"}.get(why, why)
