"""What the panel shows of each connected application, and the two switches the owner has for it.

Hosts, users, keys, paths on the server and addresses of repositories are never given out.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from kazimiesh.cards.store import load_problem
from kazimiesh.changes.automation import Automation, State
from kazimiesh.core.db import read_utc
from kazimiesh.core.pauses import Pause, is_paused, read_pause, set_pause
from kazimiesh.core.settings import AppSettings, Settings
from kazimiesh.core.types import NotAllowed, Problem, ProblemState
from kazimiesh.diagnosis.budget import Budget
from kazimiesh.diagnosis.diagnose import PAUSE_DAYS
from kazimiesh.nightly import latest_slot
from kazimiesh.signals.queue import SqliteQueue

_MONTHS = 6
_EVERY = 10_000  # more problems than one application ever has


@dataclass(frozen=True)
class Download:
    at: datetime
    version: str | None
    first_day: date | None
    last_day: date | None
    rows: int
    rejected: int
    error: str | None  # a code


@dataclass(frozen=True)
class Data:
    """The newest state of the downloads of one application."""

    good: Download | None  # the last one that succeeded
    failed: Download | None  # the newest one, when it failed


@dataclass(frozen=True)
class Waiting:
    """A problem without a card, and why it has none."""

    problem: Problem
    why: str  # paused, next, quiet, no_new_data, budget, cards_full, resting, week_full, manual, rejected
    day: date | None = None  # when it may be looked at again


@dataclass(frozen=True)
class Month:
    month: str  # as 2026-03
    diagnosis_usd: float
    workshop_usd: float

    @property
    def total_usd(self) -> float:
        return self.diagnosis_usd + self.workshop_usd


class Projects:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self.settings = settings
        self._apps = {app.id: app for app in settings.apps}
        self._queue = SqliteQueue(conn, settings)
        self._budget = Budget(conn, settings.monthly_limit_usd)

    def app(self, app_id: str) -> AppSettings | None:
        return self._apps.get(app_id)

    def pause(self, app_id: str) -> Pause | None:
        """Give the pause that holds now."""
        pause = read_pause(self._conn, app_id)
        return pause if pause is not None and pause.paused else None

    def set_pause(self, app_id: str, paused: bool, now: datetime) -> None:
        set_pause(self._conn, app_id, paused, "owner", now)

    def automation(self, app_id: str) -> State | None:
        """None: the settings do not allow it."""
        automation = self._automation(app_id)
        return automation.state() if automation is not None and automation.configured else None

    def switch_automation(self, app_id: str, on: bool, seen: str, now: datetime) -> str:
        """Do what the owner says of the state that was shown, and name the notice. Switching on forgives
        what went wrong, so it may not answer an old page."""
        automation = self._automation(app_id)
        if automation is None or not automation.configured:
            return "notice.automation_not_allowed"
        try:
            (automation.switch_on if on else automation.switch_off)(now, seen)
        except NotAllowed:
            return "notice.automation_moved_on"
        return "notice.automation_on" if on else "notice.automation_off"

    def _automation(self, app_id: str) -> Automation | None:
        app = self._apps.get(app_id)
        return None if app is None else Automation(self._conn, app, lambda: datetime.now(UTC))

    def data(self, app_id: str) -> Data:
        good = self._downloads(app_id, "error IS NULL", 1)
        newest = next(iter(self._downloads(app_id, "1", 1)), None)
        return Data(good[0] if good else None, newest if newest and newest.error else None)

    def downloads(self, app_id: str, limit: int = 10) -> list[Download]:
        return self._downloads(app_id, "1", limit)

    def spent_usd(self, now: datetime, app_id: str | None = None) -> float:
        """The cost of the UTC month of `now`, with the calls that are still under way."""
        month = now.astimezone(UTC).strftime("%Y-%m")
        if app_id is None:
            return self._budget.spent(now) / 1_000_000
        row = self._conn.execute(
            "SELECT coalesce(sum(cost_microusd), 0) FROM (SELECT app_id, cost_microusd, called_at FROM model_calls"
            " UNION ALL SELECT app_id, cost_microusd, called_at FROM reservations)"
            " WHERE app_id = ? AND substr(called_at, 1, 7) = ?",
            (app_id, month),
        ).fetchone()
        return row[0] / 1_000_000

    def months(self, app_id: str) -> list[Month]:
        """The costs of the last months that had any, the newest first."""
        rows = self._conn.execute(
            "SELECT substr(called_at, 1, 7) AS month,"
            " sum(CASE WHEN repair_id IS NULL THEN cost_microusd ELSE 0 END),"
            " sum(CASE WHEN repair_id IS NOT NULL THEN cost_microusd ELSE 0 END)"
            " FROM (SELECT app_id, cost_microusd, called_at, repair_id FROM model_calls"
            " UNION ALL SELECT app_id, cost_microusd, called_at, repair_id FROM reservations)"
            " WHERE app_id = ? GROUP BY month ORDER BY month DESC LIMIT ?",
            (app_id, _MONTHS),
        )
        return [Month(month, diagnosis / 1_000_000, workshop / 1_000_000) for month, diagnosis, workshop in rows]

    def scheduled_runs(self, limit: int = 6) -> list[sqlite3.Row]:
        """The nightly and weekly runs. They are of all applications together."""
        return self._conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def weeks(self, app_id: str, limit: int = 4) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM week_apps WHERE app_id = ? ORDER BY slot DESC LIMIT ?", (app_id, limit)).fetchall()

    def diagnoses(self, app_id: str, limit: int = 8) -> list[tuple[sqlite3.Row, Problem | None]]:
        rows = self._conn.execute(
            "SELECT * FROM diagnoses WHERE app_id = ? ORDER BY started_at DESC, id DESC LIMIT ?", (app_id, limit)).fetchall()
        return [(row, load_problem(self._conn, row["problem_id"])) for row in rows]

    def repairs(self, app_id: str, limit: int = 8) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT r.* FROM repairs r JOIN cards c ON c.id = r.card_id WHERE c.app_id = ?"
            " ORDER BY r.id DESC LIMIT ?", (app_id, limit)).fetchall()

    def queue(self, app_id: str, now: datetime) -> list[Waiting]:
        """Problems without a card: first those that wait for a diagnosis, in the order of the queue.

        The reasons follow the rules of `diagnosis.diagnose.run`, which decides."""
        if app_id not in self._apps:
            return []
        stored = [
            load_problem(self._conn, row["id"])
            for row in self._conn.execute(
                "SELECT id FROM problems WHERE app_id = ? AND state IN ('queued', 'manual', 'rejected')"
                " ORDER BY id", (app_id,))
        ]
        ranked = [problem.id for problem in self._queue.top(app_id, _EVERY)]
        queued = {problem.id: problem for problem in stored if problem.state == ProblemState.QUEUED}
        waiting = self._reasons(app_id, [queued[found] for found in ranked if found in queued], now)
        unchanged = self._queue.without_new_data(app_id)
        waiting += [Waiting(problem, "no_new_data" if found in unchanged else "quiet")
                    for found, problem in queued.items() if found not in ranked]
        waiting += [Waiting(problem, str(problem.state)) for problem in stored if problem.state != ProblemState.QUEUED]
        return waiting

    def _reasons(self, app_id: str, problems: list[Problem], now: datetime) -> list[Waiting]:
        slot = latest_slot("week", self.settings, now)
        following = (slot + timedelta(days=7)).date()
        over_budget = self._budget.spent(now) >= self.settings.monthly_limit_usd * 1_000_000
        open_cards = self._conn.execute("SELECT count(*) FROM cards WHERE status = 'open'").fetchone()[0]
        last_calls = self._budget.last_calls(app_id, now - timedelta(days=PAUSE_DAYS))
        cut_off = self._budget.cut_off()
        taken = self._budget.paid_problems(app_id, slot)
        paused = is_paused(self._conn, app_id)
        found = []
        for problem in problems:
            called = last_calls.get(problem.id)
            if paused:
                found.append(Waiting(problem, "paused"))
            elif over_budget:
                found.append(Waiting(problem, "budget"))
            elif open_cards >= self.settings.max_open_cards:
                found.append(Waiting(problem, "cards_full"))
            elif called and problem.id not in cut_off and not self._card_since(problem.id, called):
                found.append(Waiting(problem, "resting", (called + timedelta(days=PAUSE_DAYS)).date()))
            elif len(taken) >= self.settings.problems_per_diagnosis and problem.id not in taken:
                found.append(Waiting(problem, "week_full", following))
            else:
                found.append(Waiting(problem, "next", following))
        return found

    def _card_since(self, problem_id: int, moment: datetime) -> bool:
        rows = self._conn.execute("SELECT created_at FROM cards WHERE problem_id = ?", (problem_id,))
        return any(read_utc(row[0]) >= moment for row in rows)

    def _downloads(self, app_id: str, which: str, limit: int) -> list[Download]:
        rows = self._conn.execute(
            f"SELECT * FROM fetches WHERE app_id = ? AND {which} ORDER BY id DESC LIMIT ?", (app_id, limit))
        return [_download(row) for row in rows]


def _download(row: sqlite3.Row) -> Download:
    rejected = json.loads(row["rejected"])  # line numbers, or after a failure the reasons with counts
    return Download(
        read_utc(row["fetched_at"]),
        row["service_version"],
        row["first_day"] and date.fromisoformat(row["first_day"]),
        row["last_day"] and date.fromisoformat(row["last_day"]),
        row["row_count"],
        sum(rejected.values()) if isinstance(rejected, dict) else len(rejected),
        row["error"],
    )
