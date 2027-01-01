"""One history of all applications, read from the tables the engine already writes.

An event carries facts, never a sentence: the screens say them in the language of the reader.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from itertools import groupby

from kazimiesh.changes.store import BACK_TO_WORKSHOP
from kazimiesh.core.db import read_utc, utc_text
from kazimiesh.core.types import CardStatus, Decision, Verdict
from kazimiesh.growth.types import IdeaStatus


class Kind(StrEnum):
    DATA = "data"  # data: apps, rows, rejected
    DATA_FAILED = "data_failed"  # code
    QUIET = "quiet"  # first, last, nights
    DIAGNOSIS = "diagnosis"  # problems, cards, cost_usd, failure
    CARD = "card"  # card_kind, status
    DECISION = "decision"  # decision, reason, note, automatic
    CHANGE = "change"  # commit, tests_passed, review_passed, risk
    ORDER = "order"  # order, commit
    RELEASE_STEP = "release_step"  # step, commit
    RELEASE = "release"  # version, date_only
    VERDICT = "verdict"  # verdict, before, after, problem_kind
    PAUSE = "pause"  # paused
    AUTOMATION = "automation"  # on, by (owner, settings, or "failure": a release went wrong)


class Tone(StrEnum):
    GOOD = "good"
    BAD = "bad"
    RUN = "run"
    TURN = "turn"  # waits for the owner
    PLAIN = "plain"


@dataclass(frozen=True)
class Event:
    at: datetime  # UTC
    day: date  # in the time zone that was asked for
    kind: Kind
    tone: Tone
    app_id: str | None  # None: several applications
    card_id: int | None
    data: Mapping[str, object]
    cursor: str  # where the next page starts after this event
    idea_id: int | None = None  # never together with `card_id`


@dataclass(frozen=True)
class Page:
    events: tuple[Event, ...]  # the newest first
    older: str | None  # pass it as `before` for the next page


_CURSOR = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)~(\d\d)~(\d{1,18})")
# Of events in the same second, the later kind happened after the earlier one.
_RANK = {kind: rank for rank, kind in enumerate(Kind)}
# Events made of other rows number them on their own, so they sort apart.
_WEEK_ONLY, _WENT_WRONG = 99, 98
# Ideas and their decisions and verdicts have numbers of their own, which those of cards would collide with.
_OF_IDEAS = 10**17

_STEP_TONES = {"healthy": Tone.GOOD, "rolling_back": Tone.BAD, "rolled_back": Tone.BAD, "failed": Tone.BAD}
_VERDICT_TONES = {Verdict.HELPED: Tone.GOOD, Verdict.WORSE: Tone.BAD}


@dataclass(frozen=True)
class _Raw:
    at: datetime
    rank: int
    number: int
    kind: Kind
    tone: Tone
    app_id: str | None
    card_id: int | None
    data: dict
    idea_id: int | None = None

    @property
    def key(self) -> tuple[datetime, int, int]:
        return self.at, self.rank, self.number


def read(
    conn: sqlite3.Connection,
    *,
    tz: tzinfo = UTC,
    app_id: str | None = None,
    card_id: int | None = None,
    before: str | None = None,
    limit: int = 30,
) -> Page:
    """Give a page of the history. `before` is the `older` of the page before; ValueError if it is not one."""
    after_key = None if before is None else _parse(before)
    only = _Filter(app_id, card_id)
    found = [
        *_downloads(conn, only, tz),
        *_diagnoses(conn, only),
        *_cards(conn, only),
        *_decisions(conn, only),
        *_changes(conn, only),
        *_orders(conn, only),
        *_steps(conn, only),
        *_releases(conn, only),
        *_verdicts(conn, only),
        *_switches(conn, only),
        *_went_wrong(conn, only),
        *_ideas(conn, only),
    ]
    found.sort(key=lambda raw: raw.key, reverse=True)
    found = _collapse_quiet(found, tz)
    if after_key is not None:
        found = [raw for raw in found if raw.key < after_key]
    events = tuple(_event(raw, tz) for raw in found[:limit])
    return Page(events, events[-1].cursor if len(found) > limit and events else None)


def by_day(events: Iterable[Event]) -> list[tuple[date, tuple[Event, ...]]]:
    """Group the events of a page under their days, in the order they came."""
    return [(day, tuple(group)) for day, group in groupby(events, key=lambda event: event.day)]


@dataclass(frozen=True)
class _Filter:
    app_id: str | None
    card_id: int | None

    def where(self, app_column: str, card_column: str | None, *more: str) -> tuple[str, list]:
        """The condition of one query. A source that has no card gives nothing when a card is asked for."""
        conditions, values = list(more), []
        if self.app_id is not None:
            conditions.append(f"{app_column} = ?")
            values.append(self.app_id)
        if self.card_id is not None:
            if card_column is None:
                conditions.append("0")
            else:
                conditions.append(f"{card_column} = ?")
                values.append(self.card_id)
        return (" WHERE " + " AND ".join(conditions)) if conditions else "", values


def _raw(kind: Kind, at: str | datetime, number: int, tone: Tone, app_id: str | None,
         card_id: int | None = None, data: dict | None = None, rank: int | None = None,
         idea_id: int | None = None) -> _Raw:
    moment = read_utc(at) if isinstance(at, str) else at
    return _Raw(moment, _RANK[kind] if rank is None else rank, number, kind, tone, app_id, card_id, data or {},
                idea_id)


def _downloads(conn: sqlite3.Connection, only: _Filter, tz: tzinfo) -> Iterable[_Raw]:
    where, values = only.where("app_id", None)
    rows = conn.execute(
        "SELECT id, app_id, fetched_at, row_count, rejected, error,"
        " CASE WHEN error IS NULL THEN json_array_length(rejected) ELSE 0 END AS refused"
        f" FROM fetches{where} ORDER BY fetched_at, id", values)
    good: dict[date, list[sqlite3.Row]] = {}
    for row in rows:
        if row["error"] is not None:
            yield _raw(Kind.DATA_FAILED, row["fetched_at"], row["id"], Tone.BAD, row["app_id"],
                       data={"code": row["error"]})
        else:
            good.setdefault(read_utc(row["fetched_at"]).astimezone(tz).date(), []).append(row)
    # All successful downloads of a day are one event, or ten applications would fill every day.
    for found in good.values():
        apps = tuple(sorted({row["app_id"] for row in found}))
        yield _raw(Kind.DATA, found[-1]["fetched_at"], max(row["id"] for row in found), Tone.PLAIN,
                   apps[0] if len(apps) == 1 else None,
                   data={"apps": apps, "rows": sum(row["row_count"] for row in found),
                         "rejected": sum(row["refused"] for row in found)})


def _diagnoses(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("d.app_id", "d.card_id")
    rows = conn.execute(
        # A run that was cut off leaves its row, so a problem may have several in a week.
        "SELECT d.app_id, d.slot, count(DISTINCT d.problem_id) AS problems, count(DISTINCT d.card_id) AS cards,"
        " max(d.id) AS number,"
        " max(coalesce(d.ended_at, d.started_at)) AS at,"
        " total((SELECT total(cost_microusd) FROM model_calls WHERE diagnosis_id = d.id))"
        " + total((SELECT total(cost_microusd) FROM reservations WHERE diagnosis_id = d.id)) AS cost"
        f" FROM diagnoses d{where} GROUP BY d.app_id, d.slot", values).fetchall()
    where, values = only.where("app_id", None, "failure IS NOT NULL")
    failures = {
        (row["app_id"], row["slot"]): row
        for row in conn.execute(f"SELECT rowid AS number, app_id, slot, failure FROM week_apps{where}", values)
    }
    for row in rows:
        failed = failures.pop((row["app_id"], row["slot"]), None)
        failure = None if failed is None else failed["failure"]
        yield _raw(Kind.DIAGNOSIS, row["at"], row["number"], _diagnosis_tone(failure), row["app_id"], only.card_id,
                   {"problems": row["problems"], "cards": row["cards"], "cost_usd": row["cost"] / 1_000_000,
                    "failure": failure})
    for row in failures.values():
        yield _raw(Kind.DIAGNOSIS, row["slot"], row["number"], _diagnosis_tone(row["failure"]), row["app_id"],
                   data={"problems": 0, "cards": 0, "cost_usd": 0.0, "failure": row["failure"]}, rank=_WEEK_ONLY)


def _diagnosis_tone(failure: str | None) -> Tone:
    # "no_data" only says that the application is new.
    return Tone.RUN if failure in (None, "no_data") else Tone.BAD


def _cards(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("app_id", "id")
    for row in conn.execute(f"SELECT id, app_id, kind, status, created_at FROM cards{where}", values):
        tone = Tone.TURN if row["status"] == CardStatus.OPEN else Tone.PLAIN
        yield _raw(Kind.CARD, row["created_at"], row["id"], tone, row["app_id"], row["id"],
                   {"card_kind": row["kind"], "status": row["status"]})


def _decisions(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("c.app_id", "c.id")
    rows = conn.execute(
        "SELECT d.id, d.card_id, d.decision, d.reason, d.note, d.decided_at, c.app_id,"
        # The rules write their yes beside the owner's, in the same table.
        " d.decision = 'yes' AND EXISTS (SELECT 1 FROM automatic_decisions a WHERE a.card_id = d.card_id"
        "  AND a.change_id IS NULL AND a.result = 'passed') AS automatic"
        f" FROM decisions d JOIN cards c ON c.id = d.card_id{where}", values)
    for row in rows:
        yield _raw(Kind.DECISION, row["decided_at"], row["id"], Tone.PLAIN, row["app_id"], row["card_id"],
                   {"decision": Decision(row["decision"]), "reason": row["reason"], "note": row["note"],
                    "automatic": bool(row["automatic"])})


def _changes(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("c.app_id", "c.card_id")
    rows = conn.execute(
        "SELECT c.id, c.card_id, c.app_id, c.commit_id, c.tests_passed, c.review_passed, c.risk, c.saved_at,"
        " k.status = 'in_repair' AND k.release_version IS NULL AND k.release_day IS NULL"
        " AND c.id = (SELECT max(id) FROM changes WHERE card_id = c.card_id)"
        " AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.change_id = c.id AND o.kind IN ('approve', 'reject'))"
        " AND NOT EXISTS (SELECT 1 FROM release_steps s WHERE s.change_id = c.id)"
        # An outdated change can never go out, so there is nothing to answer.
        " AND NOT EXISTS (SELECT 1 FROM release_tries t WHERE t.change_id = c.id"
        f"  AND t.code IN ({', '.join('?' * len(BACK_TO_WORKSHOP))})) AS waits"
        f" FROM changes c JOIN cards k ON k.id = c.card_id{where}", (*BACK_TO_WORKSHOP, *values))
    for row in rows:
        releasable = row["tests_passed"] and row["review_passed"]
        tone = Tone.BAD if not releasable else Tone.TURN if row["waits"] else Tone.RUN
        yield _raw(Kind.CHANGE, row["saved_at"], row["id"], tone, row["app_id"], row["card_id"],
                   {"commit": row["commit_id"], "tests_passed": bool(row["tests_passed"]),
                    "review_passed": bool(row["review_passed"]), "risk": row["risk"]})


def _orders(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("k.app_id", "o.card_id")
    rows = conn.execute(
        "SELECT o.id, o.card_id, o.kind, o.ordered_at, k.app_id, c.commit_id FROM orders o"
        f" JOIN cards k ON k.id = o.card_id LEFT JOIN changes c ON c.id = o.change_id{where}", values)
    for row in rows:
        yield _raw(Kind.ORDER, row["ordered_at"], row["id"], Tone.PLAIN, row["app_id"], row["card_id"],
                   {"order": row["kind"], "commit": row["commit_id"]})


def _steps(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("c.app_id", "c.card_id")
    rows = conn.execute(
        "SELECT s.id, s.change_id, s.step, s.recorded_at, c.app_id, c.card_id, c.idea_id, c.commit_id"
        f" FROM release_steps s JOIN changes c ON c.id = s.change_id{where} ORDER BY s.change_id, s.id", values)
    for _, steps in groupby(rows, key=lambda row: row["change_id"]):
        for row in _without_put_off_deploys(steps):
            yield _raw(Kind.RELEASE_STEP, row["recorded_at"], row["id"],
                       _STEP_TONES.get(row["step"], Tone.RUN), row["app_id"], row["card_id"],
                       {"step": row["step"], "commit": row["commit_id"]}, idea_id=row["idea_id"])


def _without_put_off_deploys(steps: Iterable[sqlite3.Row]) -> Sequence[sqlite3.Row]:
    """A deploy the server put off shows as "deployed, merged"; there may be hundreds (as ChangeView)."""
    shown: list[sqlite3.Row] = []
    for row in steps:
        if row["step"] == "merged" and shown and shown[-1]["step"] == "deployed":
            shown.pop()
        else:
            shown.append(row)
    return shown


def _releases(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    """Releases the owner recorded or that were recognised. Those of the service are told by their steps."""
    where, values = only.where(
        "k.app_id", "k.id", "(k.release_version IS NOT NULL OR k.release_day IS NOT NULL)",
        # The service records the day of the healthy step and never a version.
        "NOT (k.release_version IS NULL AND EXISTS (SELECT 1 FROM changes c JOIN release_steps s ON s.change_id = c.id"
        " WHERE c.card_id = k.id AND s.step = 'healthy' AND substr(s.recorded_at, 1, 10) = k.release_day))")
    rows = conn.execute(
        "SELECT k.id, k.app_id, k.release_version, k.release_day,"
        " (SELECT min(fetched_at) FROM fetches f WHERE f.app_id = k.app_id"
        "  AND f.service_version = k.release_version AND f.error IS NULL) AS first_seen"
        f" FROM cards k{where}", values)
    for row in rows:
        if found := _release_moment(row):
            yield _raw(Kind.RELEASE, found[0], row["id"], Tone.RUN, row["app_id"], row["id"],
                       {"version": row["release_version"], "date_only": found[1]})


def _release_moment(row: sqlite3.Row) -> tuple[datetime, bool] | None:
    """When a recorded release is told of, and whether only its day is known."""
    if row["first_seen"] is not None:
        return read_utc(row["first_seen"]), False
    if row["release_day"] is not None:
        # Noon, so that the day stays the same in the time zone of the reader.
        return datetime.combine(date.fromisoformat(row["release_day"]), time(12), UTC), True
    return None  # a version that no download has reported yet


def _verdicts(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("c.app_id", "c.id")
    rows = conn.execute(
        "SELECT v.id, v.card_id, v.verdict, v.before_value, v.after_value, v.decided_at, c.app_id, p.kind"
        " FROM verdicts v JOIN cards c ON c.id = v.card_id JOIN problems p ON p.id = c.problem_id"
        f"{where}", values)
    for row in rows:
        yield _raw(Kind.VERDICT, row["decided_at"], row["id"], _VERDICT_TONES.get(row["verdict"], Tone.PLAIN),
                   row["app_id"], row["card_id"],
                   {"verdict": Verdict(row["verdict"]), "before": row["before_value"], "after": row["after_value"],
                    "problem_kind": row["kind"]})


def _switches(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    where, values = only.where("app_id", None)
    for row in conn.execute(f"SELECT id, app_id, paused, changed_at FROM app_pauses{where}", values):
        yield _raw(Kind.PAUSE, row["changed_at"], row["id"], Tone.PLAIN, row["app_id"],
                   data={"paused": bool(row["paused"])})
    rows = conn.execute(
        f"SELECT id, app_id, switched_on, switched_by, switched_at FROM automation_switches{where}", values)
    for row in rows:
        yield _raw(Kind.AUTOMATION, row["switched_at"], row["id"], Tone.PLAIN, row["app_id"],
                   data={"on": bool(row["switched_on"]), "by": row["switched_by"]})


def _went_wrong(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    """Automation that switched itself off. No row says so: it is read from the steps and the verdicts,
    by the rule of `changes.automation.Automation`."""
    where, values = only.where("w.app_id", None) if only.card_id is None else only.where("w.app_id", "found.card_id")
    rows = conn.execute(
        "SELECT w.id, w.app_id, found.card_id, found.at FROM automation_switches w JOIN ("
        "  SELECT w.id AS switch_id, c.card_id, s.recorded_at AS at FROM automation_switches w"
        "  JOIN changes c ON c.app_id = w.app_id JOIN release_steps s ON s.change_id = c.id AND s.id > w.after_step"
        "  WHERE c.card_id IS NOT NULL AND (s.step = 'failed' OR (s.step IN ('rolling_back', 'rolled_back') AND NOT EXISTS"
        "   (SELECT 1 FROM orders o WHERE o.change_id = c.id AND o.kind IN ('roll_back', 'reject'))))"
        "  UNION ALL SELECT w.id, v.card_id, v.decided_at FROM automation_switches w"
        "  JOIN verdicts v ON v.id > w.after_verdict AND v.verdict = 'worse'"
        "  WHERE EXISTS (SELECT 1 FROM changes c JOIN release_steps s ON s.change_id = c.id"
        "   WHERE c.card_id = v.card_id AND c.app_id = w.app_id AND s.step = 'healthy')"
        " ) AS found ON found.switch_id = w.id"
        # Only until the next switch: what comes later belongs to that one.
        " AND found.at >= w.switched_at AND found.at <= coalesce((SELECT n.switched_at FROM automation_switches n"
        "  WHERE n.app_id = w.app_id AND n.id > w.id ORDER BY n.id LIMIT 1), '9999')"
        f"{where}{' AND' if where else ' WHERE'} w.switched_on = 1 ORDER BY found.at", values)
    told = set()
    for row in rows:
        if row["id"] not in told:
            told.add(row["id"])
            yield _raw(Kind.AUTOMATION, row["at"], row["id"], Tone.BAD, row["app_id"], row["card_id"],
                       {"on": False, "by": "failure"}, rank=_WENT_WRONG)


def _ideas(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    """What happened to ideas, beside their release steps. Nothing of a draft is read, so that one that
    cannot be read takes no history with it."""
    if only.card_id is not None:
        return
    where, values = only.where("app_id", None)
    for row in conn.execute(f"SELECT id, app_id, status, created_at FROM ideas{where}", values):
        tone = Tone.TURN if row["status"] == IdeaStatus.OPEN else Tone.PLAIN
        yield _raw(Kind.CARD, row["created_at"], _OF_IDEAS + row["id"], tone, row["app_id"], idea_id=row["id"])

    where, values = only.where("i.app_id", None)
    for row in conn.execute(
            "SELECT d.id, d.idea_id, d.decision, d.decided_at, i.app_id FROM idea_decisions d"
            f" JOIN ideas i ON i.id = d.idea_id{where}", values):
        yield _raw(Kind.DECISION, row["decided_at"], _OF_IDEAS + row["id"], Tone.PLAIN, row["app_id"],
                   data={"decision": row["decision"], "automatic": False}, idea_id=row["idea_id"])

    where, values = only.where("i.app_id", None, "a.change_id IS NULL", "json_extract(a.rules, '$.small_idea')")
    for row in conn.execute(
            "SELECT a.id, a.idea_id, a.decided_at, i.app_id FROM automatic_decisions a"
            f" JOIN ideas i ON i.id = a.idea_id{where}", values):
        yield _raw(Kind.DECISION, row["decided_at"], _OF_IDEAS * 2 + row["id"], Tone.RUN, row["app_id"],
                   data={"decision": "yes", "automatic": True}, idea_id=row["idea_id"])

    # A change of an idea waits only once the owner was asked; else it goes out by itself.
    where, values = only.where("c.app_id", None, "c.idea_id IS NOT NULL")
    rows = conn.execute(
        "SELECT c.id, c.idea_id, c.app_id, c.commit_id, c.tests_passed, c.review_passed, c.risk, c.saved_at,"
        " i.status = 'building' AND c.id = (SELECT max(id) FROM changes WHERE idea_id = c.idea_id)"
        " AND EXISTS (SELECT 1 FROM messages m WHERE m.idea_id = c.idea_id AND m.topic LIKE 'change ' || c.id || ' %')"
        " AND NOT EXISTS (SELECT 1 FROM orders o WHERE o.change_id = c.id AND o.kind IN ('approve', 'reject'))"
        " AND NOT EXISTS (SELECT 1 FROM release_steps s WHERE s.change_id = c.id) AS waits"
        f" FROM changes c JOIN ideas i ON i.id = c.idea_id{where}", values)
    for row in rows:
        releasable = row["tests_passed"] and row["review_passed"]
        tone = Tone.BAD if not releasable else Tone.TURN if row["waits"] else Tone.RUN
        yield _raw(Kind.CHANGE, row["saved_at"], row["id"], tone, row["app_id"],
                   data={"commit": row["commit_id"], "tests_passed": bool(row["tests_passed"]),
                         "review_passed": bool(row["review_passed"]), "risk": row["risk"]}, idea_id=row["idea_id"])

    # The service orders a new change, and says no to the old one, together with what the owner did;
    # only the latter is told then.
    where, values = only.where(
        "i.app_id", None,
        "NOT EXISTS (SELECT 1 FROM idea_decisions d WHERE d.idea_id = o.idea_id AND d.decided_at = o.ordered_at)",
        "NOT EXISTS (SELECT 1 FROM automatic_decisions a WHERE a.idea_id = o.idea_id AND a.change_id IS NULL"
        " AND a.decided_at = o.ordered_at)")
    for row in conn.execute(
            "SELECT o.id, o.idea_id, o.kind, o.ordered_at, i.app_id, c.commit_id FROM orders o"
            f" JOIN ideas i ON i.id = o.idea_id LEFT JOIN changes c ON c.id = o.change_id{where}", values):
        yield _raw(Kind.ORDER, row["ordered_at"], row["id"], Tone.PLAIN, row["app_id"],
                   data={"order": row["kind"], "commit": row["commit_id"]}, idea_id=row["idea_id"])

    yield from _idea_releases(conn, only)

    where, values = only.where("i.app_id", None)
    for row in conn.execute(
            "SELECT v.id, v.idea_id, v.verdict, v.decided_at, i.app_id FROM idea_verdicts v"
            f" JOIN ideas i ON i.id = v.idea_id{where}", values):
        yield _raw(Kind.VERDICT, row["decided_at"], _OF_IDEAS + row["id"],
                   _VERDICT_TONES.get(row["verdict"], Tone.PLAIN), row["app_id"],
                   data={"verdict": Verdict(row["verdict"])}, idea_id=row["idea_id"])


def _idea_releases(conn: sqlite3.Connection, only: _Filter) -> Iterable[_Raw]:
    """As `_releases`, for ideas."""
    where, values = only.where(
        "k.app_id", None, "(k.release_version IS NOT NULL OR k.release_day IS NOT NULL)",
        "NOT (k.release_version IS NULL AND EXISTS (SELECT 1 FROM changes c JOIN release_steps s ON s.change_id = c.id"
        " WHERE c.idea_id = k.id AND s.step = 'healthy' AND substr(s.recorded_at, 1, 10) = k.release_day))")
    rows = conn.execute(
        "SELECT k.id, k.app_id, k.release_version, k.release_day,"
        " (SELECT min(fetched_at) FROM fetches f WHERE f.app_id = k.app_id"
        "  AND f.service_version = k.release_version AND f.error IS NULL) AS first_seen"
        f" FROM ideas k{where}", values)
    for row in rows:
        if found := _release_moment(row):
            yield _raw(Kind.RELEASE, found[0], _OF_IDEAS + row["id"], Tone.RUN, row["app_id"],
                       data={"version": row["release_version"], "date_only": found[1]}, idea_id=row["id"])


def _collapse_quiet(found: Sequence[_Raw], tz: tzinfo) -> list[_Raw]:
    """Days in a row on which data came and nothing else happened become one event. `found` is newest first."""
    result: list[_Raw] = []
    run: list[_Raw] = []

    def close() -> None:
        if len(run) == 1:
            result.extend(run)
        elif run:
            newest, oldest = run[0], run[-1]
            days = [raw.at.astimezone(tz).date() for raw in (oldest, newest)]
            apps = {app for raw in run for app in raw.data["apps"]}
            result.append(_Raw(newest.at, newest.rank, newest.number, Kind.QUIET, Tone.PLAIN,
                               apps.pop() if len(apps) == 1 else None, None,
                               {"first": days[0], "last": days[1], "nights": len(run)}))
        run.clear()

    for day, group in groupby(found, key=lambda raw: raw.at.astimezone(tz).date()):
        events = list(group)
        quiet = len(events) == 1 and events[0].kind == Kind.DATA and not events[0].data["rejected"]
        if not quiet or (run and run[-1].at.astimezone(tz).date() - day != timedelta(days=1)):
            close()
        if quiet:
            run.append(events[0])
        else:
            result.extend(events)
    close()
    return result


def _event(raw: _Raw, tz: tzinfo) -> Event:
    cursor = f"{utc_text(raw.at)}~{raw.rank:02d}~{raw.number}"
    return Event(raw.at, raw.at.astimezone(tz).date(), raw.kind, raw.tone, raw.app_id, raw.card_id, raw.data, cursor,
                 raw.idea_id)


def _parse(cursor: str) -> tuple[datetime, int, int]:
    found = _CURSOR.fullmatch(cursor)
    if not found:
        raise ValueError("cursor_invalid")
    return read_utc(found[1]), int(found[2]), int(found[3])
