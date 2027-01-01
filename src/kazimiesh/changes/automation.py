"""Small fixes that go on without a question: whether that is on for an application, and what was decided.

Off unless the settings of the application switch it on. The rules are in `release/rules.py`. The first
release that goes wrong without the owner's doing switches it off; that is read from the steps
themselves, so no crash can lose it. After that only `switch_on` helps, and it is for the panel alone.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from kazimiesh.cards.store import SqliteCards
from kazimiesh.changes.messages import AUTOMATION_OFF, CARD_PASSED, READY, Messages
from kazimiesh.changes.store import SqliteChanges
from kazimiesh.core.changes import UNFINISHED, ReadyChange
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.pauses import is_paused
from kazimiesh.core.settings import AUTOMATIC_HOURS, AppSettings
from kazimiesh.core.types import Card, CardStatus, Decision, NotAllowed, move
from kazimiesh.core.version import engine_version
from kazimiesh.release.gate import ChangedFile, Code
from kazimiesh.release.rules import Past, Rules, card_rules, change_rules
from kazimiesh.release.window import Window, in_window
from kazimiesh.repairs import rules_of

# The workshop saves a change and then notes how the run went. After this time it was cut off between.
NOTED_WITHIN = timedelta(minutes=10)


@dataclass(frozen=True)
class State:
    """What the panel shows of an application."""

    configured: bool  # by the settings
    # Why it is off although the settings switch it on; "new": the release part has not run since.
    off: Literal["owner", "went_wrong", "new"] | None
    since: datetime | None  # of the last switch
    good_releases: int  # in a row
    needed: int
    paused: bool
    card_id: int | None  # of the release that went wrong
    switch_id: int | None = None
    newest: tuple[int, int] = (0, 0)  # step of a release and verdict, so that a second failure shows

    @property
    def seen(self) -> str:
        """Stands in the form of the panel, so that an answer holds only for the state that was shown."""
        return f"{self.switch_id}-{self.off or 'on'}-{self.card_id}-{self.newest[0]}-{self.newest[1]}"

    @property
    def on(self) -> bool:
        return self.configured and self.off is None


@dataclass(frozen=True)
class AutomaticDecision:
    card_id: int
    change_id: int | None  # None: about the card
    passed: bool  # False: the owner was asked
    rules: dict[str, bool]
    engine_version: str
    decided_at: datetime


class Automation:
    """Implements `release.flow.Automatic` for one application."""

    def __init__(self, conn: sqlite3.Connection, app: AppSettings, clock: Callable[[], datetime]) -> None:
        self._conn = conn
        self._app = app
        self._clock = clock
        self._store = SqliteChanges(conn)

    @property
    def configured(self) -> bool:
        app = self._app
        return app.automatic.enabled and app.autonomy == 3 and app.workshop.enabled and app.release.enabled

    def state(self) -> State:
        switch, wrong = self._switch(), None
        off = None
        if switch is None:
            off = "new"
        elif not switch["switched_on"]:
            off = "owner" if switch["switched_by"] == "owner" else "new"
        else:
            wrong = self._went_wrong(switch)
            off = None if wrong is None else "went_wrong"
        return State(self.configured, off if self.configured else None,
                     None if switch is None else read_utc(switch["switched_at"]), self._good_releases(),
                     self._app.automatic.after_releases, is_paused(self._conn, self._app.id), wrong,
                     None if switch is None else switch["id"], self._newest())

    def follow_settings(self) -> None:
        """Note that the settings switched it on or off. That never undoes what the owner or a release
        that went wrong switched off. Called at the start of every pass of the release part."""
        with transaction(self._conn):
            switch = self._switch()
            if switch is None:
                if self.configured:
                    self._write_switch(True, "settings", *self._newest())
            elif bool(switch["switched_on"]) != self.configured and (
                    switch["switched_on"] or switch["switched_by"] == "settings"):
                self._write_switch(self.configured, "settings", switch["after_step"], switch["after_verdict"])

    def switch_on(self, now: datetime, seen: str | None = None) -> None:
        """The owner's word, given in the panel. Good releases in a row are needed all the same."""
        if not self.configured:
            raise NotAllowed("the settings do not allow it")
        with transaction(self._conn):
            self._still(seen)
            self._write_switch(True, "owner", *self._newest(), now)

    def switch_off(self, now: datetime, seen: str | None = None) -> None:
        """The owner's word, given in the panel."""
        with transaction(self._conn):
            self._still(seen)
            switch = self._switch()
            kept = self._newest() if switch is None else (switch["after_step"], switch["after_verdict"])
            self._write_switch(False, "owner", *kept, now)

    def _still(self, seen: str | None) -> None:
        if seen is not None and self.state().seen != seen:
            raise NotAllowed("the state has changed since it was shown")

    def decisions(self, card_id: int) -> list[AutomaticDecision]:
        """Give what the rules said of a card and its changes, the oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM automatic_decisions WHERE app_id = ? AND card_id = ? ORDER BY id", (self._app.id, card_id))
        return [AutomaticDecision(row["card_id"], row["change_id"], row["result"] == "passed", json.loads(row["rules"]),
                                  row["engine_version"], read_utc(row["decided_at"])) for row in rows.fetchall()]

    # The finished change.

    def judge(self, change: ReadyChange, files: Sequence[ChangedFile], patch: str) -> Code | None:
        """None: it may go out now. NOT_APPROVED: the owner is asked, and it stays so for this change."""
        view = self._store.view(change.app_id, change.commit)
        if change.app_id != self._app.id or view is None or self._said(view.change.card_id, view.id) == "asked":
            return Code.NOT_APPROVED
        repair = self._store.last_repair(change.card_id)
        noted = repair is not None and repair["finished_at"] is not None
        if not noted and self._clock() - view.saved_at < NOTED_WITHIN:
            return Code.BUSY  # the workshop is just writing down how it went
        card = self._card(change.card_id)
        state = self.state()
        # The workshop asks by itself while its settings do not know of the automation.
        told = self._conn.execute(
            "SELECT 1 FROM messages WHERE event = ? AND topic LIKE ?", (READY, f"change {view.id} %")).fetchone()
        met = {"switched_on": state.on, "made_since_the_switch": state.since is not None and view.saved_at >= state.since,
               "owner_not_asked_yet": told is None, "newest_change": view.newest, "workshop_finished": noted,
               **change_rules(self._app, card, change, files, patch, self._past(card), rules_of(self._app).is_test)}
        if not all(met.values()):
            with transaction(self._conn):
                self._write(card.id, view.id, False, met)
            return Code.NOT_APPROVED
        hours = Window(*AUTOMATIC_HOURS, self._app.release.zone)
        if not in_window(self._clock(), hours) or self._released_today(view.id):
            return Code.OUTSIDE_WINDOW
        self._met = change.commit, met
        return None

    def begin(self, change: ReadyChange) -> None:
        commit, met = self._met
        if commit != change.commit:
            raise ValueError("this change was not judged")
        view = self._store.view(change.app_id, change.commit)
        if self._said(change.card_id, view.id) is None:
            with transaction(self._conn):
                self._write(change.card_id, view.id, True, met)

    def still_on(self) -> bool:
        return self.state().on

    # The card.

    def pass_cards(self, cards: SqliteCards, messages: Messages) -> None:
        """Say yes to at most one new card a day that meets every rule. The others wait for the owner."""
        state = self.state()
        if not state.on or state.paused:
            return
        for card in cards.list(CardStatus.OPEN):
            # A card from before the switch was already put to the owner, and so was one that was asked about.
            if card.app_id != self._app.id or card.created_at < state.since or self._said(card.id, None):
                continue
            met = card_rules(self._app, card, self._past(card))
            if all(met.values()) and self._passed_card_today():
                continue
            with transaction(self._conn):
                # Asked again under the lock: the owner may have answered since.
                again = self._card(card.id)
                if again != card or self._past(again).decided_by_owner or not self.state().on or is_paused(
                        self._conn, self._app.id):
                    continue
                passed = all(met.values())
                if passed:
                    now = utc_text(self._clock())
                    self._conn.execute("UPDATE cards SET status = ? WHERE id = ?",
                                       (move(card.status, CardStatus.IN_REPAIR), card.id))
                    self._conn.execute("INSERT INTO decisions (card_id, decision, decided_at) VALUES (?, ?, ?)",
                                       (card.id, Decision.YES, now))
                    messages.add(f"card {card.id}", card.id, CARD_PASSED)
                self._write(card.id, None, passed, met)

    def tell_when_off(self, messages: Messages) -> None:
        state = self.state()
        if state.configured and state.off == "went_wrong":
            switch = self._switch()
            # Toggling the settings writes a new row with the same numbers: that is no new message.
            messages.write(f"automation {self._app.id} {switch['after_step']} {switch['after_verdict']}",
                           state.card_id, AUTOMATION_OFF)

    # What the database says.

    def _past(self, card: Card) -> Past:
        problem = card.draft.problem_id
        failed = self._conn.execute("SELECT failed_fixes FROM problems WHERE id = ?", (problem,)).fetchone()[0]
        refused = self._conn.execute(
            "SELECT 1 FROM cards c WHERE c.problem_id = ? AND ("
            " EXISTS (SELECT 1 FROM decisions WHERE card_id = c.id AND decision = 'no')"
            " OR EXISTS (SELECT 1 FROM orders WHERE card_id = c.id AND kind != 'approve')"
            " OR EXISTS (SELECT 1 FROM release_steps s JOIN changes h ON h.id = s.change_id WHERE h.card_id = c.id"
            "  AND s.step IN ('failed', 'rolling_back', 'rolled_back')))", (problem,)).fetchone()
        decided = self._conn.execute("SELECT 1 FROM decisions WHERE card_id = ?", (card.id,)).fetchone()
        # Over all runs: a fix that got through at a later try was still objected to.
        runs, known, rejections = self._conn.execute(
            "SELECT count(*), count(review_rejections), sum(review_rejections) FROM repairs"
            " WHERE card_id = ? AND (finished_at IS NOT NULL OR review_rejections > 0)", (card.id,)).fetchone()
        return Past(self._good_releases(), failed, refused is not None, decided is not None,
                    rejections if runs and runs == known else None)

    def _good_releases(self) -> int:
        """Count back from the newest release until one that did not stay, or made the numbers worse.
        One that is under way does not count yet, nor one from before a verdict "worse", however old the
        change that got it. A verdict carries only its day, so that whole day does not count."""
        worse = self._conn.execute(
            "SELECT max(v.decided_at) FROM verdicts v WHERE v.verdict = 'worse' AND EXISTS (SELECT 1 FROM changes c"
            " JOIN release_steps s ON s.change_id = c.id WHERE c.card_id = v.card_id AND c.app_id = ?"
            " AND s.step = 'healthy')", (self._app.id,)).fetchone()[0] or ""
        rows = self._conn.execute(
            "SELECT s.step, s.recorded_at, EXISTS (SELECT 1 FROM verdicts v WHERE v.card_id = c.card_id AND v.verdict = 'worse') AS worse"
            " FROM changes c JOIN release_steps s ON s.id = (SELECT max(id) FROM release_steps WHERE change_id = c.id)"
            " WHERE c.app_id = ? AND c.card_id IS NOT NULL ORDER BY s.id DESC", (self._app.id,))
        count = 0
        for row in rows.fetchall():
            if row["step"] in UNFINISHED:
                continue
            if row["step"] != "healthy" or row["worse"] or row["recorded_at"][:10] <= worse[:10]:
                break
            count += 1
        return count

    def _went_wrong(self, switch: sqlite3.Row) -> int | None:
        """Give the card of the first release since the switch that failed, was taken back without the
        owner's word, or made the numbers worse."""
        step = self._conn.execute(
            "SELECT c.card_id FROM release_steps s JOIN changes c ON c.id = s.change_id"
            " WHERE c.app_id = ? AND c.card_id IS NOT NULL AND s.id > ? AND (s.step = 'failed' OR (s.step IN ('rolling_back', 'rolled_back')"
            "  AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.change_id = c.id AND o.kind IN ('roll_back', 'reject'))))"
            " ORDER BY s.id LIMIT 1", (self._app.id, switch["after_step"])).fetchone()
        verdict = self._conn.execute(
            "SELECT v.card_id FROM verdicts v WHERE v.id > ? AND v.verdict = 'worse' AND EXISTS (SELECT 1 FROM changes c"
            " JOIN release_steps s ON s.change_id = c.id WHERE c.card_id = v.card_id AND c.app_id = ? AND s.step = 'healthy')"
            " ORDER BY v.id LIMIT 1", (switch["after_verdict"], self._app.id)).fetchone()
        found = step or verdict
        return None if found is None else found["card_id"]

    def _released_today(self, change_id: int) -> bool:
        """Whether another change went out unasked today, or began to."""
        start, end = self._today()
        return self._conn.execute(
            "SELECT 1 FROM automatic_decisions d WHERE d.app_id = ?1 AND d.change_id != ?2 AND d.result = 'passed'"
            " AND d.card_id IS NOT NULL"
            " AND (d.decided_at BETWEEN ?3 AND ?4 OR EXISTS (SELECT 1 FROM release_steps s WHERE s.change_id = d.change_id"
            "  AND s.step = 'deployed' AND s.recorded_at BETWEEN ?3 AND ?4))",
            (self._app.id, change_id, start, end)).fetchone() is not None

    def _passed_card_today(self) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM automatic_decisions WHERE app_id = ? AND change_id IS NULL AND result = 'passed'"
            " AND card_id IS NOT NULL AND decided_at BETWEEN ? AND ?", (self._app.id, *self._today())).fetchone() is not None

    def _today(self) -> tuple[str, str]:
        """The first and the last second of this day on the clock of the application."""
        zone = ZoneInfo(self._app.release.zone)
        day: date = self._clock().astimezone(zone).date()
        first, after = (datetime(d.year, d.month, d.day, tzinfo=zone) for d in (day, day + timedelta(days=1)))
        return utc_text(first), utc_text(after.astimezone(UTC) - timedelta(seconds=1))

    def _said(self, card_id: int, change_id: int | None) -> str | None:
        row = self._conn.execute(
            "SELECT result FROM automatic_decisions WHERE card_id = ? AND change_id IS ? ORDER BY id DESC LIMIT 1",
            (card_id, change_id)).fetchone()
        return None if row is None else row["result"]

    def _write(self, card_id: int, change_id: int | None, passed: bool, met: Rules) -> None:
        self._conn.execute(
            "INSERT INTO automatic_decisions (app_id, card_id, change_id, result, rules, engine_version, decided_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (self._app.id, card_id, change_id, "passed" if passed else "asked", json.dumps(dict(met)), engine_version(),
             utc_text(self._clock())))

    def _switch(self) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM automation_switches WHERE app_id = ? ORDER BY id DESC LIMIT 1", (self._app.id,)).fetchone()

    def _newest(self) -> tuple[int, int]:
        return tuple(self._conn.execute(
            "SELECT (SELECT coalesce(max(s.id), 0) FROM release_steps s JOIN changes c ON c.id = s.change_id"
            " WHERE c.card_id IS NOT NULL), (SELECT coalesce(max(id), 0) FROM verdicts)"
        ).fetchone())

    def _write_switch(self, on: bool, by: str, after_step: int, after_verdict: int, now: datetime | None = None) -> None:
        self._conn.execute(
            "INSERT INTO automation_switches (app_id, switched_on, switched_by, after_step, after_verdict, switched_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (self._app.id, int(on), by, after_step, after_verdict, utc_text(now or self._clock())))

    def _card(self, card_id: int) -> Card:
        # Only `get` is used, which needs neither the queue nor the settings.
        return SqliteCards(self._conn, None, None).get(card_id)
