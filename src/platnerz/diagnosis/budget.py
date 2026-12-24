"""The monthly limit for the model. Every call goes through here and is written down.

Two diagnoses must not run at the same time on one database: each would see only the other's
finished calls, so together they could pass the limit by the cost of one call.
"""

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal

from platnerz.core.db import read_utc, transaction, utc_text
from platnerz.diagnosis.model import Model, ModelError, Reply, Request, Usage, cost, highest_cost


class BudgetReached(RuntimeError):
    """No more calls may be made: the next could pass the monthly limit, or the costs cannot be
    written down. str() is a reason code."""


class Budget:
    def __init__(self, conn: sqlite3.Connection, monthly_limit_usd: Decimal):
        if not monthly_limit_usd.is_finite() or monthly_limit_usd < 0:
            raise ValueError("the monthly limit must be a number of at least 0")
        self._conn = conn
        self._limit = monthly_limit_usd * 1_000_000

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
        if self.spent(now) + highest > self._limit:
            raise BudgetReached("budget_reached")
        try:
            reply = model.turn(request)
        except BaseException as error:
            # Only an error that is known to be free is not counted.
            if not isinstance(error, ModelError) or error.maybe_billed:
                lost = Usage(prompt_tokens, request.max_tokens)
                self._write(app_id, problem_id, model.name, lost, highest, now)
            raise
        self._write(app_id, problem_id, model.name, reply.usage, cost(model.name, reply.usage), now)
        return reply

    def _write(
        self, app_id: str, problem_id: int, model: str, usage: Usage, cost_microusd: int, now: datetime
    ) -> None:
        try:
            with transaction(self._conn):
                self._conn.execute(
                    "INSERT INTO model_calls (app_id, problem_id, model, input_tokens, output_tokens,"
                    " cost_microusd, called_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (app_id, problem_id, model, usage.prompt_tokens, usage.output_tokens, cost_microusd,
                     utc_text(now)),
                )
        except sqlite3.Error:
            raise BudgetReached("cost_not_written") from None
