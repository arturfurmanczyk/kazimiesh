"""The monthly limit for the model. Every call goes through here and is written down.

Two diagnoses must not run at the same time on one database: each would see only the other's
finished calls, so together they could pass the limit by the cost of one call.
"""

import contextlib
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from kazimiesh.core import own
from kazimiesh.core.db import read_utc, transaction, utc_text
from kazimiesh.core.profiles import GROWTH_LIMIT_USD
from kazimiesh.core.settings import Settings
from kazimiesh.core.version import engine_version
from kazimiesh.diagnosis.model import Model, ModelError, Reply, Request, Usage, cost, highest_cost
from kazimiesh.growth.types import Idea


MOST_PAID_TRIES = 3  # at one problem in one week; then it rests like a failed one


class BudgetReached(RuntimeError):
    """No more calls may be made: the next could pass the monthly limit, or the costs cannot be
    written down. str() is a reason code."""


class Budget:
    def __init__(
        self, conn: sqlite3.Connection, monthly_limit_usd: Decimal, *, clock: Callable[[], float] = time.monotonic,
        repair_id: int | None = None, own_app: str | None = None, idea: Idea | None = None,
        project_limit_usd: Decimal = GROWTH_LIMIT_USD, project_apps: tuple[str, ...] = (),
    ):
        """`clock` gives running seconds, not the time of day. `own_app` is Kazimiesh itself, which has
        a lower limit of its own within the monthly one. `idea`: the calls are for it, and stay within
        what all ideas, and those of its project, may cost. `project_apps`: the parts of that project."""
        if not monthly_limit_usd.is_finite() or monthly_limit_usd < 0:
            raise ValueError("the monthly limit must be a number of at least 0")
        self._conn = conn
        self._limit = monthly_limit_usd * 1_000_000
        self._own_app = own_app
        self._idea = idea
        self._project_apps = project_apps or (() if idea is None else (idea.app_id,))
        self._project_limit = min(project_limit_usd, GROWTH_LIMIT_USD) * 1_000_000
        self._clock = clock
        self._start: tuple[datetime, float] | None = None
        self.booked = 0  # calls written by this object
        self._diagnosis: int | None = None
        self._repair = repair_id  # of the workshop, whose calls belong to no diagnosis

    @classmethod
    def of(
        cls, conn: sqlite3.Connection, settings: Settings, *, repair_id: int | None = None, idea: Idea | None = None
    ) -> "Budget":
        own_app = settings.own_app
        profile = None if idea is None else settings.profile_of(idea.app_id)
        # As the parts are grouped now, not as they were when the idea was written down.
        project = next((app.project_id for app in settings.apps if idea and app.id == idea.app_id), None)
        parts = tuple(app.id for app in settings.apps if app.project_id == project)
        return cls(conn, settings.monthly_limit_usd, repair_id=repair_id, own_app=own_app and own_app.id, idea=idea,
                   project_limit_usd=GROWTH_LIMIT_USD if profile is None else profile.monthly_limit_usd,
                   project_apps=parts)

    def moment(self, now: datetime) -> datetime:
        """Return the present time: `now` plus the time since `now` was first given here.

        A run gets one `now` but may last for hours, also over the end of a month."""
        if self._start is None or self._start[0] != now:
            self._start = (now, self._clock())
        return now + timedelta(seconds=self._clock() - self._start[1])

    def spent(self, now: datetime, app_id: str | None = None) -> int:
        """Return the cost of the calls in the UTC month of `now`, in millionths of a dollar, with
        those that never came back. `app_id`: only of this application."""
        month = now.astimezone(UTC).strftime("%Y-%m")
        row = self._conn.execute(
            "SELECT coalesce(sum(cost_microusd), 0) FROM (SELECT app_id, cost_microusd, called_at FROM model_calls"
            " UNION ALL SELECT app_id, cost_microusd, called_at FROM reservations)"
            " WHERE substr(called_at, 1, 7) = ?1 AND (?2 IS NULL OR app_id = ?2)",
            (month, app_id),
        ).fetchone()
        return row[0]

    def _spent_on_ideas(self, now: datetime, apps: tuple[str, ...] = ()) -> int:
        """The part of the month's cost that went to ideas; `apps`: to those about these parts."""
        among = f" AND app_id IN ({', '.join('?' * len(apps))})" if apps else ""
        row = self._conn.execute(
            "SELECT coalesce(sum(cost_microusd), 0) FROM"
            " (SELECT app_id, idea_id, cost_microusd, called_at FROM model_calls"
            " UNION ALL SELECT app_id, idea_id, cost_microusd, called_at FROM reservations)"
            f" WHERE substr(called_at, 1, 7) = ? AND idea_id IS NOT NULL{among}",
            (now.astimezone(UTC).strftime("%Y-%m"), *apps),
        ).fetchone()
        return row[0]

    def last_calls(self, app_id: str, since: datetime) -> dict[int, datetime]:
        """Give the time of the last call for each problem that had one at `since` or later."""
        rows = self._conn.execute(
            "SELECT problem_id, max(called_at) FROM (SELECT app_id, problem_id, called_at FROM model_calls"
            " UNION ALL SELECT app_id, problem_id, called_at FROM reservations)"
            " WHERE app_id = ? AND called_at >= ? AND problem_id IS NOT NULL GROUP BY problem_id",
            (app_id, utc_text(since)),
        )
        return {problem_id: read_utc(called_at) for problem_id, called_at in rows}

    def begin(
        self, app_id: str, problem_id: int, slot: datetime, now: datetime, *,
        model: str | None = None, prompt: str | None = None,
    ) -> int:
        """Note that a diagnosis starts; give the number to end it with."""
        with transaction(self._conn):
            self._diagnosis = self._conn.execute(
                "INSERT INTO diagnoses (app_id, problem_id, slot, started_at, engine_version, prompt_version,"
                " model) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (app_id, problem_id, utc_text(slot), utc_text(self.moment(now)), engine_version(), prompt, model),
            ).lastrowid
        return self._diagnosis

    def end(self, diagnosis: int, now: datetime, reason: str | None = None, card_id: int | None = None) -> None:
        with transaction(self._conn):
            self._conn.execute(
                "UPDATE diagnoses SET ended_at = ?, reason = ?, card_id = ? WHERE id = ?",
                (utc_text(self.moment(now)), reason, card_id, diagnosis),
            )

    def stop(self, diagnosis: int, reason: str) -> None:
        """Say why a diagnosis was left without an end: it is still to be made up."""
        with transaction(self._conn):
            self._conn.execute("UPDATE diagnoses SET reason = ? WHERE id = ?", (reason, diagnosis))

    def cut_off(self) -> set[int]:
        """Give the problems whose newest diagnosis never ended and is to be made up: those with
        fewer than MOST_PAID_TRIES paid tries in its week."""
        rows = self._conn.execute(
            "SELECT d.problem_id FROM diagnoses d WHERE d.ended_at IS NULL"
            " AND d.id IN (SELECT max(id) FROM diagnoses GROUP BY problem_id)"
            " AND (SELECT count(*) FROM diagnoses e WHERE e.problem_id = d.problem_id"
            "      AND e.slot = d.slot AND e.calls > 0) < ?",
            (MOST_PAID_TRIES,),
        )
        return {row[0] for row in rows}

    def paid_problems(self, app_id: str, slot: datetime) -> set[int]:
        """Give the problems of an application that were paid for in this week."""
        rows = self._conn.execute(
            "SELECT DISTINCT problem_id FROM diagnoses WHERE app_id = ? AND slot = ? AND calls > 0",
            (app_id, utc_text(slot)),
        )
        return {row[0] for row in rows}

    def call(
        self, model: Model, request: Request, *, prompt_tokens: int, app_id: str, problem_id: int | None,
        now: datetime,
    ) -> Reply:
        """Make one call, or raise BudgetReached. `prompt_tokens` is an upper bound for the request."""
        price = getattr(model, "price", None)
        highest = highest_cost(model.name, prompt_tokens, request.max_tokens, price)
        moment = self.moment(now)
        if self.spent(moment) + highest > self._limit:
            raise BudgetReached("budget_reached")
        if app_id == self._own_app and self.spent(moment, app_id) + highest > own.LIMIT_USD * 1_000_000:
            raise BudgetReached("own_budget_reached")
        if self._idea is not None and (
            self._spent_on_ideas(moment) + highest > GROWTH_LIMIT_USD * 1_000_000
            or self._spent_on_ideas(moment, self._project_apps) + highest > self._project_limit
        ):
            raise BudgetReached("growth_budget_reached")
        lost = (app_id, problem_id, model.name, Usage(prompt_tokens, request.max_tokens), highest, moment)
        reservation = self._reserve(*lost)
        booking: tuple | None = lost  # until a cheaper result is certain
        try:
            reply = model.turn(request)
            booking = (app_id, problem_id, model.name, reply.usage, cost(model.name, reply.usage, price), moment)
            return reply
        except ModelError as error:
            if not error.maybe_billed:
                booking = None
            raise
        finally:
            # Also when the process is told to end during the call.
            if booking is None:
                # It cost nothing. A reservation that cannot be removed only counts too much.
                with contextlib.suppress(sqlite3.Error), transaction(self._conn):
                    self._release(reservation)
                    self._count(-1)
            else:
                self._write(reservation, *booking)
                self.booked += 1

    def _reserve(self, *booking) -> int:
        """Commit the highest cost before anything is paid, so that even a killed process leaves
        it behind, and prove that the call itself can be written down."""
        app_id, problem_id, _, _, highest, moment = booking
        try:
            with transaction(self._conn):
                self._conn.execute("SAVEPOINT trial")
                self._insert(*booking)
                self._conn.execute("ROLLBACK TO trial")
                # Counted before the call, so that a killed process leaves it counted.
                self._count(1)
                return self._conn.execute(
                    "INSERT INTO reservations (app_id, problem_id, cost_microusd, called_at, diagnosis_id,"
                    " repair_id, idea_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (app_id, problem_id, highest, utc_text(moment), self._diagnosis, self._repair, self._idea_id()),
                ).lastrowid
        except sqlite3.Error:
            raise BudgetReached("cost_not_written") from None

    def _count(self, calls: int) -> None:
        self._conn.execute("UPDATE diagnoses SET calls = calls + ? WHERE id = ?", (calls, self._diagnosis))

    def _release(self, reservation: int) -> None:
        self._conn.execute("DELETE FROM reservations WHERE id = ?", (reservation,))

    def _write(self, reservation: int, *booking) -> None:
        """Put the call's row in the place of its reservation."""

        def settle() -> None:
            with transaction(self._conn):
                self._insert(*booking)
                self._release(reservation)

        try:
            try:
                settle()
            except sqlite3.Error:
                raise
            except BaseException:
                # The process is told to end just now. Counting a call twice is safer than losing it.
                settle()
                raise
        except sqlite3.Error:
            raise BudgetReached("cost_not_written") from None

    def _insert(
        self, app_id: str, problem_id: int, model: str, usage: Usage, cost_microusd: int, moment: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO model_calls (app_id, problem_id, model, input_tokens, output_tokens,"
            " cost_microusd, called_at, diagnosis_id, repair_id, idea_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (app_id, problem_id, model, usage.prompt_tokens, usage.output_tokens, cost_microusd,
             utc_text(moment), self._diagnosis, self._repair, self._idea_id()),
        )

    def _idea_id(self) -> int | None:
        return None if self._idea is None else self._idea.id
