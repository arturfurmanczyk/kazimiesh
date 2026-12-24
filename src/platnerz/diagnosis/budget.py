"""The monthly limit for the model. Every call goes through here and is written down.

Two diagnoses must not run at the same time on one database: each would see only the other's
finished calls, so together they could pass the limit by the cost of one call.
"""

import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from platnerz.core.db import read_utc, transaction, utc_text
from platnerz.diagnosis.model import Model, ModelError, Reply, Request, Usage, cost, highest_cost


class BudgetReached(RuntimeError):
    """No more calls may be made: the next could pass the monthly limit, or the costs cannot be
    written down. str() is a reason code."""


class Budget:
    def __init__(
        self, conn: sqlite3.Connection, monthly_limit_usd: Decimal, *, clock: Callable[[], float] = time.monotonic
    ):
        """`clock` gives running seconds, not the time of day."""
        if not monthly_limit_usd.is_finite() or monthly_limit_usd < 0:
            raise ValueError("the monthly limit must be a number of at least 0")
        self._conn = conn
        self._limit = monthly_limit_usd * 1_000_000
        self._clock = clock
        self._start: tuple[datetime, float] | None = None
        self.booked = 0  # calls written by this object

    def moment(self, now: datetime) -> datetime:
        """Return the present time: `now` plus the time since `now` was first given here.

        A run gets one `now` but may last for hours, also over the end of a month."""
        if self._start is None or self._start[0] != now:
            self._start = (now, self._clock())
        return now + timedelta(seconds=self._clock() - self._start[1])

    def spent(self, now: datetime) -> int:
        """Return the cost of the calls in the UTC month of `now`, in millionths of a dollar."""
        month = now.astimezone(UTC).strftime("%Y-%m")
        row = self._conn.execute(
            "SELECT coalesce(sum(cost_microusd), 0) FROM model_calls WHERE substr(called_at, 1, 7) = ?",
            (month,),
        ).fetchone()
        return row[0]

    def last_calls(self, app_id: str, since: datetime) -> dict[int, datetime]:
        """Give the time of the last call for each problem that had one at `since` or later."""
        rows = self._conn.execute(
            "SELECT problem_id, max(called_at) FROM model_calls"
            " WHERE app_id = ? AND called_at >= ? AND problem_id IS NOT NULL GROUP BY problem_id",
            (app_id, utc_text(since)),
        )
        return {problem_id: read_utc(called_at) for problem_id, called_at in rows}

    def call(
        self, model: Model, request: Request, *, prompt_tokens: int, app_id: str, problem_id: int, now: datetime
    ) -> Reply:
        """Make one call, or raise BudgetReached. `prompt_tokens` is an upper bound for the request."""
        highest = highest_cost(model.name, prompt_tokens, request.max_tokens)
        moment = self.moment(now)
        if self.spent(moment) + highest > self._limit:
            raise BudgetReached("budget_reached")
        lost = (app_id, problem_id, model.name, Usage(prompt_tokens, request.max_tokens), highest, moment)
        self._try_to_write(*lost)
        booking: tuple | None = lost  # until a cheaper result is certain
        try:
            reply = model.turn(request)
            booking = (app_id, problem_id, model.name, reply.usage, cost(model.name, reply.usage), moment)
            return reply
        except ModelError as error:
            if not error.maybe_billed:
                booking = None
            raise
        finally:
            # Also when the process is told to end during the call.
            if booking is not None:
                self._write(*booking)
                self.booked += 1

    def _try_to_write(self, *booking) -> None:
        """Prove before anything is paid that the cost can be written down."""
        try:
            with transaction(self._conn):
                self._conn.execute("SAVEPOINT trial")
                self._insert(*booking)
                self._conn.execute("ROLLBACK TO trial")
                # Writing the same version again changes nothing, but it does reach the file.
                version = self._conn.execute("PRAGMA user_version").fetchone()[0]
                self._conn.execute(f"PRAGMA user_version = {version}")
        except sqlite3.Error:
            raise BudgetReached("cost_not_written") from None

    def _write(self, *booking) -> None:
        try:
            try:
                with transaction(self._conn):
                    self._insert(*booking)
            except sqlite3.Error:
                raise
            except BaseException:
                # The process is told to end just now. Counting a call twice is safer than losing it.
                with transaction(self._conn):
                    self._insert(*booking)
                raise
        except sqlite3.Error:
            raise BudgetReached("cost_not_written") from None

    def _insert(
        self, app_id: str, problem_id: int, model: str, usage: Usage, cost_microusd: int, moment: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO model_calls (app_id, problem_id, model, input_tokens, output_tokens,"
            " cost_microusd, called_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (app_id, problem_id, model, usage.prompt_tokens, usage.output_tokens, cost_microusd,
             utc_text(moment)),
        )
