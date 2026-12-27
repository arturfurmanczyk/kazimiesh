"""Which stored signals are problems, and which of them come first."""

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import mean, median

from kazimiesh.core.contracts import DayTotal
from kazimiesh.core.settings import Settings
from kazimiesh.core.types import Problem, ProblemKey, ProblemKind, ProblemState
from kazimiesh.signals.store import Window, load_window, writing

_WINDOW_DAYS = 28
_RECENT_DAYS = 7
_QUIET_DAYS = 14  # without an error: probably over, so no diagnosis is paid for


@dataclass(frozen=True)
class _Finding:
    """What the window says about one possible problem."""

    qualifies: bool  # it meets the thresholds of its kind
    measure: float | None  # error rate, errors per day (volume_measure), or calls per distinct item
    affected: int  # errors, or calls that repeated work
    first_seen: date | None = None


def volume_measure(errors: Sequence[int]) -> float:
    """Errors per covered day: the median, so that one bad day does not decide; the mean if it is 0."""
    return float(median(errors) or mean(errors))


class SqliteQueue:
    """The ProblemQueue over the database."""

    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self._conn = conn
        self._apps = {app.id: app for app in settings.apps}

    def refresh(self, app_id: str, today: date) -> None:
        # Everything is computed first: the panel must not wait for the write lock meanwhile.
        window = self._window(app_id, today)
        expected = self._apps[app_id].expected_codes
        stored = {
            row["fingerprint"]: row
            for row in self._conn.execute("SELECT * FROM problems WHERE app_id = ?", (app_id,))
        }
        found = [(key, _find(window, key, today, expected)) for key in window.keys()]
        new, again = [], []
        # A fixed order, so that equal data give equal ids.
        for key, finding in sorted(found, key=lambda pair: pair[0].fingerprint()):
            row = stored.get(key.fingerprint())
            if row is not None and row["state"] == ProblemState.SOLVED:
                returns = self._came_back(row, key, today)
            elif not finding.qualifies:
                continue
            elif row is None:
                new.append((key, finding.first_seen))
                continue
            else:
                returns = self._grew(row, finding.measure)
            if returns:
                again.append((row["id"], row["state"]))
        with writing(self._conn):
            for key, first_seen in new:
                self._insert(app_id, key, first_seen)
            # Only if nobody changed the state since it was read.
            self._conn.executemany(
                "UPDATE problems SET state = 'queued', rejected_measure = NULL WHERE id = ? AND state = ?",
                again,
            )

    def top(self, app_id: str, limit: int) -> list[Problem]:
        """Queued problems that still meet their thresholds in the newest stored days."""
        today = self._day_after_the_newest(app_id)
        if today is None:
            return []
        window = self._window(app_id, today)
        expected = self._apps[app_id].expected_codes
        since = self._recorded_since(app_id)
        ranked = []
        for row in self._conn.execute(
            "SELECT * FROM problems WHERE app_id = ? AND state = 'queued'", (app_id,)
        ):
            problem = _problem(row)
            finding = _find(window, problem.key, today, expected)
            if finding.qualifies and not _nothing_new(window, problem, since):
                ranked.append((-finding.affected, problem.id, problem))
        return [problem for _, _, problem in sorted(ranked, key=lambda item: item[:2])[:limit]]

    def without_new_data(self, app_id: str) -> frozenset[int]:
        """Queued problems that did not come back since the application began to record more about them."""
        today, since = self._day_after_the_newest(app_id), self._recorded_since(app_id)
        if today is None or not since:
            return frozenset()
        window = self._window(app_id, today)
        problems = (_problem(row) for row in self._conn.execute(
            "SELECT * FROM problems WHERE app_id = ? AND state = 'queued'", (app_id,)))
        return frozenset(problem.id for problem in problems if _nothing_new(window, problem, since))

    def _recorded_since(self, app_id: str) -> dict[int, date]:
        """For problems whose newest card only asked to record more: the day this was released."""
        return {row[0]: date.fromisoformat(row[1]) for row in self._conn.execute(
            "SELECT problem_id, release_day FROM cards c WHERE app_id = ? AND kind = 'needs_data'"
            " AND status = 'closed' AND release_day IS NOT NULL"
            " AND id = (SELECT max(id) FROM cards WHERE problem_id = c.problem_id)", (app_id,))}

    def prepare_rejection(self, problem_id: int) -> Callable[[], None]:
        row = self._conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
        current = None if row is None else self._current_measure(_problem(row))
        return lambda: self._set(problem_id, ProblemState.REJECTED, current)

    def set_state(self, problem_id: int, state: ProblemState, *, failed_fix: bool = False) -> None:
        if state == ProblemState.REJECTED and not failed_fix:
            self.prepare_rejection(problem_id)()
        else:
            self._set(problem_id, state, None, failed_fix=failed_fix)

    def _set(
        self, problem_id: int, state: ProblemState, measured: float | None, *, failed_fix: bool = False
    ) -> None:
        with writing(self._conn):
            row = self._conn.execute("SELECT * FROM problems WHERE id = ?", (problem_id,)).fetchone()
            if row is None:
                raise LookupError("unknown_problem")
            failed_fixes = row["failed_fixes"] + failed_fix
            if failed_fix and failed_fixes >= 2:
                state = ProblemState.MANUAL
            measure = measured if state == ProblemState.REJECTED else row["rejected_measure"]
            self._conn.execute(
                "UPDATE problems SET state = ?, failed_fixes = ?, rejected_measure = ? WHERE id = ?",
                (state.value, failed_fixes, measure, problem_id),
            )

    def _window(self, app_id: str, today: date) -> Window:
        if app_id not in self._apps:
            raise LookupError("unknown_application")
        return load_window(self._conn, app_id, today - timedelta(days=_WINDOW_DAYS), today - timedelta(days=1))

    def _day_after_the_newest(self, app_id: str) -> date | None:
        newest = self._conn.execute(
            "SELECT max(day) FROM covered_days WHERE app_id = ?", (app_id,)
        ).fetchone()[0]
        return None if newest is None else date.fromisoformat(newest) + timedelta(days=1)

    def _current_measure(self, problem: Problem) -> float | None:
        today = self._day_after_the_newest(problem.app_id)
        # A card of an application that left the settings can still be rejected.
        if today is None or problem.app_id not in self._apps:
            return None
        window = self._window(problem.app_id, today)
        return _find(window, problem.key, today, ()).measure

    def _insert(self, app_id: str, key: ProblemKey, first_seen: date) -> None:
        self._conn.execute(
            "INSERT INTO problems (app_id, fingerprint, kind, operation, error_type, module,"
            " code_location, level, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (app_id, key.fingerprint(), key.kind.value, key.operation, key.error_type, key.module,
             key.code_location, key.level, first_seen.isoformat()),
        )

    def _grew(self, row: sqlite3.Row, measure: float) -> bool:
        """Whether a rejected problem has grown enough to be queued again."""
        return (row["state"] == ProblemState.REJECTED and row["rejected_measure"] is not None
                and measure >= 2 * row["rejected_measure"])

    def _came_back(self, row: sqlite3.Row, key: ProblemKey, today: date) -> bool:
        """Whether a solved problem is there again, judged only on days after its fix was judged."""
        helped = self._conn.execute(
            "SELECT v.before_value, v.last_day FROM verdicts v JOIN cards c ON c.id = v.card_id"
            " WHERE c.problem_id = ? AND v.verdict = 'helped' ORDER BY v.id DESC LIMIT 1",
            (row["id"],),
        ).fetchone()
        if helped is None or helped["before_value"] is None:
            return False
        # Older days still hold the bug that was fixed.
        first = max(today - timedelta(days=_WINDOW_DAYS), date.fromisoformat(helped["last_day"]) + timedelta(days=1))
        window = load_window(self._conn, row["app_id"], first, today - timedelta(days=1))
        # No "clear rise" for an expected code: these days are too few, and before_value is the bar.
        finding = _find(window, key, today, ())
        return finding.qualifies and finding.measure >= helped["before_value"]


def _problem(row: sqlite3.Row) -> Problem:
    key = ProblemKey(ProblemKind(row["kind"]), row["operation"], row["error_type"], row["module"],
                     row["code_location"], row["level"])
    return Problem(row["id"], row["app_id"], key, ProblemState(row["state"]), row["failed_fixes"])


def _nothing_new(window: Window, problem: Problem, since: dict[int, date]) -> bool:
    """Another diagnosis would see what the last one saw. The release day itself may be from before."""
    released = since.get(problem.id)
    if released is None:
        return False
    repeated = problem.key.kind == ProblemKind.REPEATED_WORK
    return not any(
        total.day > released and (total.calls > total.distinct_items if repeated and total.distinct_items
                                  else not repeated and total.errors)
        for total in window.totals(problem.key))


def _find(window: Window, key: ProblemKey, today: date, expected: tuple[str, ...]) -> _Finding:
    totals = window.totals(key)
    if key.kind == ProblemKind.REPEATED_WORK:
        return _repeated_work(totals, today)

    rate = key.kind == ProblemKind.ERROR_RATE
    if rate:
        totals = [total for total in totals if total.calls is not None]
    errors = sum(total.errors for total in totals)
    calls = sum(total.calls for total in totals) if rate else 0
    qualifies = errors >= 5 and (not rate or calls >= 30)
    if rate:
        measure = errors / calls if calls else None
    else:
        measure = volume_measure([total.errors for total in totals]) if totals else None
    if qualifies and key.error_type in expected:
        qualifies = _clear_rise(totals, today, rate)
    if qualifies:
        last = max(total.day for total in totals if total.errors)
        qualifies = last >= today - timedelta(days=_QUIET_DAYS)
    return _Finding(
        qualifies,
        measure,
        errors,
        next((total.day for total in totals if total.errors), None),
    )


def _clear_rise(totals: list[DayTotal], today: date, rate: bool) -> bool:
    """The last days have at least 5 errors and at least twice the rate of the days before."""
    boundary = today - timedelta(days=_RECENT_DAYS)
    recent = [total for total in totals if total.day >= boundary]
    before = [total for total in totals if total.day < boundary]
    recent_errors = sum(total.errors for total in recent)
    before_errors = sum(total.errors for total in before)
    recent_size = sum(total.calls for total in recent) if rate else len(recent)
    before_size = sum(total.calls for total in before) if rate else len(before)
    # Without earlier data there is nothing to rise above.
    if recent_errors < 5 or not before_size:
        return False
    return recent_errors * before_size >= 2 * before_errors * recent_size


def _repeated_work(totals: list[DayTotal], today: date) -> _Finding:
    counted = [total for total in totals if total.distinct_items]
    runs: list[list[DayTotal]] = []  # days in a row, each with at least 5 calls per item
    for total in counted:
        if total.calls < 5 * total.distinct_items:
            continue
        if runs and total.day - runs[-1][-1].day == timedelta(days=1):
            runs[-1].append(total)
        else:
            runs.append([total])
    long = [run for run in runs if len(run) >= 3]
    qualifies = bool(long) and long[-1][-1].day >= today - timedelta(days=_RECENT_DAYS)
    days = long[-1] if qualifies else counted
    distinct = sum(total.distinct_items for total in days)
    return _Finding(
        qualifies,
        sum(total.calls for total in days) / distinct if distinct else None,
        sum(total.calls - total.distinct_items for total in counted),
        days[0].day if days else None,
    )
