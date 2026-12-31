"""Rows written straight into the database, for the tests of what the panel only reads."""

from datetime import date, timedelta

from kazimiesh.core.db import connect

APP = "demo-shop"
OTHER = "other-app"


def database(folder):
    return connect(folder / "panel.db")


def insert(conn, table, **values):
    columns = ", ".join(values)
    marks = ", ".join("?" * len(values))
    return conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid


def fetch(conn, at, *, app=APP, error=None, version=None, rows=1, rejected="[]"):
    return insert(conn, "fetches", app_id=app, fetched_at=at, row_count=0 if error else rows,
                  rejected=rejected, error=error, service_version=version)


def cover(conn, first, last, *, app=APP, at=None):
    """Mark the days from `first` to `last` as downloaded."""
    fetch_id = fetch(conn, at or f"{last + timedelta(days=1)}T02:00:00Z", app=app)
    for offset in range((last - first).days + 1):
        insert(conn, "covered_days", app_id=app, day=(first + timedelta(days=offset)).isoformat(), fetch_id=fetch_id)
    return fetch_id


def calls(conn, day, operation, count, error_type=None, *, app=APP, distinct_items=None):
    insert(conn, "signals", app_id=app, day=day.isoformat(), kind="daily_count", operation=operation,
           error_type=error_type, count=count, distinct_items=distinct_items)


def logged(conn, day, error_type, count, *, app=APP, module="shop", location="shop/cart.py:3", level="error"):
    insert(conn, "signals", app_id=app, day=day.isoformat(), kind="error_count", error_type=error_type,
           module=module, code_location=location, level=level, count=count)


def problem(conn, *, app=APP, kind="error_rate", operation="search.query", error_type="internal_error",
            module=None, code_location=None, level=None, fingerprint=None):
    count = conn.execute("SELECT count(*) FROM problems").fetchone()[0]
    return insert(conn, "problems", app_id=app, fingerprint=fingerprint or f"f{count}", kind=kind,
                  operation=operation, error_type=error_type, module=module, code_location=code_location,
                  level=level, first_seen="2026-03-01")


def card(conn, problem_id=None, *, app=APP, at="2026-03-02T06:00:00Z", status="open", cause="The search has no guard.",
         release_day=None, release_version=None, language="en"):
    return insert(conn, "cards", app_id=app, problem_id=problem_id or problem(conn, app=app), kind="fix",
                  evidence="e", cause=cause, confidence="high", fix="f", risk="low", status=status,
                  language=language, created_at=at, release_day=release_day, release_version=release_version)


def decision(conn, card_id, at, kind="yes", reason=None, note=None):
    return insert(conn, "decisions", card_id=card_id, decision=kind, reason=reason, decided_at=at, note=note)


def change(conn, card_id, at, *, app=APP, commit="a" * 40, tests_passed=1, review_passed=1):
    return insert(conn, "changes", app_id=app, commit_id=commit, base_commit="b" * 40, card_id=card_id, files="[]",
                  tests_passed=tests_passed, review_passed=review_passed, author_model="m", reviewer_model="r",
                  has_migration=0, risk="low", path="p", diff="d", review="ok", saved_at=at)


def step(conn, change_id, name, at):
    insert(conn, "release_steps", change_id=change_id, step=name, recorded_at=at)


def order(conn, card_id, change_id, kind, at):
    insert(conn, "orders", card_id=card_id, change_id=change_id, kind=kind, ordered_at=at)


def verdict(conn, card_id, at, result="helped", before=14.0, after=1.0):
    insert(conn, "verdicts", card_id=card_id, verdict=result, before_value=before, after_value=after,
           first_day="2026-03-10", last_day="2026-03-20", final=1, decided_at=at)


def diagnosis(conn, *, slot="2026-03-02T06:00:00Z", app=APP, problem_id=1, card_id=None, ended="2026-03-02T06:05:00Z",
              reason="card"):
    return insert(conn, "diagnoses", app_id=app, problem_id=problem_id, slot=slot, calls=1, started_at=slot,
                  ended_at=ended, card_id=card_id, reason=reason)


def model_call(conn, diagnosis_id, microusd, *, app=APP, at="2026-03-02T06:02:00Z"):
    insert(conn, "model_calls", app_id=app, model="m", input_tokens=1, output_tokens=1, cost_microusd=microusd,
           called_at=at, diagnosis_id=diagnosis_id)


def days(first, count):
    return [first + timedelta(days=n) for n in range(count)]


D = date(2026, 3, 1)
