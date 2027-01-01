"""Numbers about the work of Kazimiesh. Plain code over its own database: no model, nothing is sent.

Only numbers and codes are read, never the text of a card or of a note. None means that there is
nothing to count from, which is not the same as a count of zero.
"""

import sqlite3
from collections import Counter
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from statistics import median

from kazimiesh.core.db import read_utc, utc_text
from kazimiesh.core.types import CauseRating, Confidence, Decision, RejectReason, Verdict

PERIODS = (30, 90, 365)  # days
UNKNOWN = "unknown"  # the version of rows written before versions were
ENOUGH = 10  # ratings below which there are only counts
FIRST, NEEDED = 10, 6  # the threshold of the project: 6 right causes among the first 10 cards
DEMO_APP = "demo-shop"  # the invented application: it says nothing about Kazimiesh
_DIAGNOSIS_DIES = timedelta(hours=2)  # without a word for so long, it was cut off
_REPAIR_DIES = timedelta(hours=6)


@dataclass(frozen=True)
class Filters:
    days: int | None = None  # of the last days; None for all
    app: str | None = None
    version: str | None = None  # of the engine; UNKNOWN for rows without one


def report(conn: sqlite3.Connection, filters: Filters, now: datetime, *, count_demo: bool = False) -> dict:
    """Give the numbers as plain data, fit for a page and for a file.

    A card belongs to the period, application and version of the diagnosis that made it; its
    ratings, decisions and results go with it.
    """
    since = "" if filters.days is None else utc_text(now - timedelta(days=filters.days))

    def wanted(row: sqlite3.Row, time: str) -> bool:
        return (row[time] >= since
                and (filters.app is None or row["app_id"] == filters.app)
                and (filters.version is None or (row["engine_version"] or UNKNOWN) == filters.version))

    every_card = _rows(conn, "SELECT c.id, c.app_id, c.kind, c.confidence, c.created_at, c.release_day,"
                             " (SELECT engine_version FROM diagnoses WHERE card_id = c.id ORDER BY id LIMIT 1)"
                             " AS engine_version,"
                             " (SELECT rating FROM cause_ratings WHERE card_id = c.id ORDER BY id DESC LIMIT 1)"
                             " AS rating,"
                             " (SELECT decision FROM decisions WHERE card_id = c.id ORDER BY id DESC LIMIT 1)"
                             " AS decision,"
                             " (SELECT reason FROM decisions WHERE card_id = c.id ORDER BY id DESC LIMIT 1)"
                             " AS reason,"
                             " EXISTS (SELECT 1 FROM automatic_decisions a WHERE a.card_id = c.id"
                             "  AND a.change_id IS NULL AND a.result = 'passed') AS by_rules,"
                             " (SELECT verdict FROM verdicts WHERE card_id = c.id AND final = 1"
                             "  ORDER BY id DESC LIMIT 1) AS verdict"
                             " FROM cards c ORDER BY c.created_at, c.id")
    judged = [c for c in every_card if c["kind"] == "fix" and (count_demo or c["app_id"] != DEMO_APP)]
    cards = [c for c in every_card if wanted(c, "created_at")]
    diagnoses = [d for d in _rows(conn, "SELECT * FROM diagnoses ORDER BY id") if wanted(d, "started_at")]
    repairs = _rows(conn, "SELECT r.*, c.app_id FROM repairs r JOIN cards c ON c.id = r.card_id ORDER BY r.id")
    repairs = [r for r in repairs if wanted(r, "started_at")]

    return {
        "filters": asdict(filters),
        "generated_at": utc_text(now),
        "versions": _versions(conn),
        "apps": _apps(conn),
        "progress": _progress(judged),
        "accuracy": _accuracy([c for c in judged if wanted(c, "created_at")]) if cards else None,
        "decisions": _decisions(cards),
        "verdicts": _verdicts(cards),
        "costs": _costs(conn, filters, since, cards, diagnoses),
        "stops": _stops(conn, filters, since, now, cards, diagnoses),
        "workshop": _workshop(conn, now, repairs, _rollbacks(conn, every_card, wanted)),
    }


def _rows(conn: sqlite3.Connection, query: str, values: Iterable = ()) -> list[sqlite3.Row]:
    return conn.execute(query, tuple(values)).fetchall()


def _versions(conn: sqlite3.Connection) -> list[dict]:
    rows = _rows(conn, "SELECT coalesce(engine_version, ?) AS version, min(started_at) AS first FROM ("
                       "SELECT engine_version, started_at FROM diagnoses UNION ALL"
                       " SELECT engine_version, started_at FROM repairs) GROUP BY 1 ORDER BY 2, 1", (UNKNOWN,))
    return [{"version": row["version"], "first": row["first"][:10]} for row in rows]


def _apps(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in _rows(conn, "SELECT app_id FROM cards UNION SELECT app_id FROM diagnoses ORDER BY 1")]


def _progress(judged: list[sqlite3.Row]) -> dict:
    """Always over the first cards of all, whatever the filters say."""
    ratings = [c["rating"] for c in judged[:FIRST]]
    right, wrong = ratings.count(CauseRating.YES), ratings.count(CauseRating.NO)
    state = "reached" if right >= NEEDED else "missed" if wrong > FIRST - NEEDED else "pending"
    return {"of": FIRST, "needed": NEEDED, "cards": len(ratings), "rated": right + wrong, "right": right,
            "state": state}


def _score(cards: Iterable[sqlite3.Row]) -> dict:
    ratings = Counter(c["rating"] for c in cards)
    right = ratings[CauseRating.YES]
    rated = right + ratings[CauseRating.NO]
    return {"right": right, "rated": rated, "share": round(100 * right / rated) if rated >= ENOUGH else None}


def _accuracy(judged: list[sqlite3.Row]) -> dict:
    return {
        "all": _score(judged),
        "unknown": sum(c["rating"] == CauseRating.UNKNOWN for c in judged),
        "by_confidence": {str(level): _score(c for c in judged if c["confidence"] == level) for level in Confidence},
        "by_app": {app: _score(c for c in judged if c["app_id"] == app)
                   for app in sorted({c["app_id"] for c in judged})},
    }


def _decisions(cards: list[sqlite3.Row]) -> dict | None:
    if not cards:
        return None
    last = Counter("by_rules" if c["by_rules"] and c["decision"] == Decision.YES else c["decision"] for c in cards)
    reasons = Counter(c["reason"] for c in cards if c["decision"] == Decision.NO)
    return {
        "cards": len(cards),
        **{str(decision): last[decision] for decision in Decision},
        "by_rules": last["by_rules"],
        "waiting": last[None],
        "reasons": {str(reason): reasons[reason] for reason in RejectReason},
    }


def _verdicts(cards: list[sqlite3.Row]) -> dict | None:
    found = Counter(c["verdict"] for c in cards if c["verdict"])
    return {str(verdict): found[verdict] for verdict in Verdict} if found else None


def _costs(conn, filters: Filters, since: str, cards: list, diagnoses: list) -> dict | None:
    """Money spent in the period, with the calls that never came back."""
    calls = _rows(conn, "SELECT app_id, called_at, cost_microusd, diagnosis_id, idea_id,"
                        # The workshop's money goes with the card, so with the version that made it.
                        " coalesce((SELECT engine_version FROM diagnoses WHERE id = diagnosis_id),"
                        "          (SELECT d.engine_version FROM repairs r JOIN diagnoses d ON d.card_id = r.card_id"
                        "           WHERE r.id = repair_id ORDER BY d.id LIMIT 1)) AS engine_version"
                        " FROM (SELECT app_id, called_at, cost_microusd, diagnosis_id, repair_id, idea_id"
                        " FROM model_calls"
                        " UNION ALL SELECT app_id, called_at, cost_microusd, diagnosis_id, repair_id, idea_id"
                        " FROM reservations)")
    calls = [c for c in calls
             if c["called_at"] >= since
             and (filters.app is None or c["app_id"] == filters.app)
             and (filters.version is None or (c["engine_version"] or UNKNOWN) == filters.version)]
    if not calls:
        return None
    total = sum(c["cost_microusd"] for c in calls)
    ideas = sum(c["cost_microusd"] for c in calls if c["idea_id"] is not None)
    ids = {d["id"] for d in diagnoses}
    linked = [c for c in calls if c["diagnosis_id"] in ids]
    diagnosed = sum(c["cost_microusd"] for c in linked)
    # Only those whose calls are known: older rows have none, and would pull the average down.
    paid_ids = {c["diagnosis_id"] for c in linked}
    paid = len(paid_ids)
    made = sum(d["card_id"] is not None and d["id"] in paid_ids for d in diagnoses)
    helped = sum(c["verdict"] == Verdict.HELPED for c in cards)

    def usd(microusd: float, parts: int = 1) -> float | None:
        return round(microusd / parts / 1_000_000, 4) if parts else None

    return {
        "total_usd": usd(total),
        "ideas_usd": usd(ideas) if any(c["idea_id"] is not None for c in calls) else None,
        "diagnosis_usd": usd(diagnosed, paid) if diagnosed else None,
        "card_usd": usd(diagnosed, made) if diagnosed else None,
        # Money for ideas bought no fix.
        "helped_usd": usd(total - ideas, helped) if total > ideas else None,
    }


def _stops(conn, filters: Filters, since: str, now: datetime, cards: list, diagnoses: list) -> dict:
    old = utc_text(now - _DIAGNOSIS_DIES)
    # A problem tried several times in one week counts once, and not at all when it got a card.
    last: dict[tuple, str] = {}
    carded = set()
    interrupted = 0
    for row in diagnoses:
        tried = (row["app_id"], row["problem_id"], row["slot"])
        if row["card_id"] is not None:
            carded.add(tried)
        elif row["reason"] == "interrupted" or (row["ended_at"] is None and row["reason"] is None
                                                and row["started_at"] <= old):
            interrupted += 1
        elif row["reason"] is not None:  # rows from before the reason was written say nothing
            last[tried] = row["reason"]
    without = Counter(reason for tried, reason in last.items() if tried not in carded)
    failed = None
    if filters.app is None and filters.version is None:  # a run is of all applications
        runs = _rows(conn, "SELECT job, failure, finished_at FROM runs WHERE started_at >= ?", (since,))
        if runs:
            failed = dict(sorted(Counter(f"{r['job']}: {r['failure']}" for r in runs if r["failure"]).items()))
    return {
        "without_card": dict(sorted(without.items())) if diagnoses else None,
        "interrupted": interrupted if diagnoses else None,
        "failed_runs": failed,
        "days_to_decision": _median_days(_decided(conn, cards)),
        "days_to_release": _median_days(_released(conn, cards)),
    }


def _decided(conn, cards: list) -> Iterable[float]:
    """From the card to the owner's first yes or no, in days."""
    first = dict(_rows(conn, "SELECT card_id, min(decided_at) FROM decisions WHERE decision != 'later'"
                             " GROUP BY card_id"))
    for card in cards:
        if card["id"] in first and not card["by_rules"]:
            yield (read_utc(first[card["id"]]) - read_utc(card["created_at"])).total_seconds() / 86400


def _released(conn, cards: list) -> Iterable[float]:
    """From the card to its release: the day the owner gave, or the workshop's own deployment."""
    deployed = dict(_rows(conn, "SELECT c.card_id, min(s.recorded_at) FROM release_steps s"
                                " JOIN changes c ON c.id = s.change_id WHERE s.step = 'deployed'"
                                # Not one that the server put off.
                                " AND 'merged' IS NOT (SELECT n.step FROM release_steps n"
                                " WHERE n.change_id = s.change_id AND n.id > s.id ORDER BY n.id LIMIT 1)"
                                " GROUP BY c.card_id"))
    for card in cards:
        day = card["release_day"] or deployed.get(card["id"], "")[:10]
        if day:
            yield (date.fromisoformat(day) - read_utc(card["created_at"]).date()).days


def _median_days(values: Iterable[float]) -> float | None:
    found = list(values)
    return round(median(found), 1) if found else None


def _rollbacks(conn, every_card: list, wanted) -> int:
    """Releases taken back in the period, of cards of the chosen application and version."""
    cards = {c["id"]: c for c in every_card}
    steps = _rows(conn, "SELECT c.card_id, s.change_id, s.recorded_at FROM release_steps s"
                        " JOIN changes c ON c.id = s.change_id WHERE s.step = 'rolled_back' AND c.card_id IS NOT NULL")
    return len({
        s["change_id"] for s in steps
        if wanted({**dict(cards[s["card_id"]]), "recorded_at": s["recorded_at"]}, "recorded_at")
    })


def _workshop(conn, now: datetime, repairs: list, rollbacks: int) -> dict | None:
    if not repairs and not rollbacks:
        return None
    old = utc_text(now - _REPAIR_DIES)
    rejections = [r["review_rejections"] for r in repairs if r["review_rejections"] is not None]
    return {
        "runs": len(repairs),
        "attempts": sum(r["attempts"] for r in repairs),
        "review_rejections": sum(rejections) if rejections else None,
        "interrupted": sum(r["finished_at"] is None and (r["reason"] == "interrupted" or r["started_at"] <= old)
                           for r in repairs),
        "rollbacks": rollbacks,
        "outcomes": dict(sorted(Counter(r["reason"] for r in repairs if r["finished_at"]).items())),
    }
