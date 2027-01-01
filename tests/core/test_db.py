import datetime
import sqlite3
import threading

import pytest

from kazimiesh.core import db
from kazimiesh.core.db import SCHEMA_VERSION, DatabaseError, connect, transaction
from kazimiesh.core.types import (
    CardKind,
    CardStatus,
    CauseRating,
    Confidence,
    Decision,
    ProblemKind,
    ProblemState,
    RejectReason,
    Risk,
    Verdict,
)

DAY = "2026-01-30"
TIME = "2026-01-31T02:00:00Z"
HISTORY = ("decisions", "cause_ratings", "verdicts", "model_calls")


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "kazimiesh.db")
    yield connection
    connection.close()


def insert(conn, table, **values):
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    return conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())).lastrowid


def add_fetch(conn):
    return insert(conn, "fetches", app_id="demo-shop", fetched_at=TIME, row_count=0, rejected="{}")


def add_day(conn, day=DAY):
    insert(conn, "covered_days", app_id="demo-shop", day=day, fetch_id=add_fetch(conn))


def add_signal(conn, count=1, day=DAY):
    insert(conn, "signals", app_id="demo-shop", day=day, kind="daily_count", count=count)


def problem_values(**changes):
    values = dict(app_id="demo-shop", fingerprint="0" * 16, kind="error_volume", first_seen=DAY)
    return values | changes


def card_values(problem_id, **changes):
    values = dict(
        app_id="demo-shop", problem_id=problem_id, kind="needs_data", evidence="e", fix="f", risk="low", created_at=TIME
    )
    return values | changes


def add_card(conn, **changes):
    return insert(conn, "cards", **card_values(insert(conn, "problems", **problem_values()), **changes))


def history_values(table, card_id):
    return {
        "decisions": dict(card_id=card_id, decision="yes", decided_at=TIME),
        "cause_ratings": dict(card_id=card_id, rating="yes", rated_at=TIME),
        "verdicts": dict(card_id=card_id, verdict="helped", first_day=DAY, last_day=DAY, final=1, decided_at=TIME),
        "model_calls": dict(
            app_id="demo-shop", model="m", input_tokens=1, output_tokens=1, cost_microusd=1, called_at=TIME
        ),
    }[table]


def rows(conn, table):
    return [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]


def counts(conn):
    return sorted(row["count"] for row in conn.execute("SELECT count FROM signals"))


def test_connection_settings(conn):
    assert conn.row_factory is sqlite3.Row
    assert conn.isolation_level is None
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_all_tables_are_strict(conn):
    found = {row["name"]: row["strict"] for row in conn.execute("PRAGMA table_list") if row["schema"] == "main"}
    found.pop("sqlite_schema")
    assert found == dict.fromkeys(
        ("fetches", "covered_days", "signals", "problems", "cards", "runs", "reservations", "diagnoses", "week_apps",
         "changes", "orders", "release_steps", "release_tries", "repairs", "messages", "app_pauses",
         "automation_switches", "automatic_decisions", "observed_days", "observations", "ideas", "idea_decisions",
         "idea_verdicts", *HISTORY), 1
    )


def test_ac6_replacing_a_day_keeps_one_copy(conn):
    with transaction(conn):
        add_day(conn)
        add_signal(conn, 1)
        add_signal(conn, 2)
    with transaction(conn):
        conn.execute("DELETE FROM covered_days WHERE app_id = ? AND day = ?", ("demo-shop", DAY))
        add_day(conn)
        add_signal(conn, 3)
    assert counts(conn) == [3]


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_ac6_failed_replacement_keeps_old_numbers(conn, error):
    with transaction(conn):
        add_day(conn)
        add_signal(conn, 1)
        add_signal(conn, 2)
    with pytest.raises(error):
        with transaction(conn):
            conn.execute("DELETE FROM covered_days")
            raise error
    assert counts(conn) == [1, 2]
    assert not conn.in_transaction


def test_failed_commit_is_rolled_back(conn):
    with pytest.raises(sqlite3.IntegrityError):
        with transaction(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            add_signal(conn)
    assert not conn.in_transaction
    assert counts(conn) == []


def test_transaction_takes_the_write_lock_at_once(conn, tmp_path):
    other = sqlite3.connect(tmp_path / "kazimiesh.db", isolation_level=None, timeout=0)
    with transaction(conn):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
    other.close()


def test_signal_needs_a_covered_day(conn):
    with pytest.raises(sqlite3.IntegrityError):
        add_signal(conn)


@pytest.mark.parametrize("count", [0, -1])
def test_signal_count_is_positive(conn, count):
    add_day(conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        add_signal(conn, count)


def test_covered_day_without_signals_is_kept(conn, tmp_path):
    with transaction(conn):
        add_day(conn)
    again = connect(tmp_path / "kazimiesh.db")
    assert [row["day"] for row in again.execute("SELECT day FROM covered_days")] == [DAY]
    again.close()


@pytest.mark.parametrize("table", HISTORY)
@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE {table} SET id = id",
        "DELETE FROM {table}",
        "INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
    ],
)
def test_ac7_history_cannot_be_changed(conn, table, statement):
    insert(conn, table, **history_values(table, add_card(conn)))
    before = rows(conn, table)
    with pytest.raises(sqlite3.IntegrityError, match="history is append-only"):
        conn.execute(statement.format(table=table))
    assert rows(conn, table) == before


def test_one_active_card_per_problem(conn):
    problem_id = insert(conn, "problems", **problem_values())
    first = insert(conn, "cards", **card_values(problem_id))
    for status in ("open", "later", "in_repair", "measuring"):
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            insert(conn, "cards", **card_values(problem_id, status=status))
    conn.execute("UPDATE cards SET status = 'closed' WHERE id = ?", (first,))
    insert(conn, "cards", **card_values(problem_id, status="rejected"))
    insert(conn, "cards", **card_values(problem_id))


def test_problem_is_unique_per_application(conn):
    insert(conn, "problems", **problem_values())
    insert(conn, "problems", **problem_values(app_id="other-shop"))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        insert(conn, "problems", **problem_values())


def test_defaults(conn):
    add_card(conn)
    problem = conn.execute("SELECT state, failed_fixes FROM problems").fetchone()
    assert tuple(problem) == ("queued", 0)
    assert conn.execute("SELECT status FROM cards").fetchone()["status"] == "open"


@pytest.mark.parametrize("decision, reason", [("no", None), ("yes", "wrong_cause"), ("later", "wrong_cause")])
def test_reason_only_with_no(conn, decision, reason):
    card_id = add_card(conn)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        insert(conn, "decisions", card_id=card_id, decision=decision, reason=reason, decided_at=TIME)


@pytest.mark.parametrize(
    "table, column, enum",
    [
        ("problems", "kind", ProblemKind),
        ("problems", "state", ProblemState),
        ("cards", "kind", CardKind),
        ("cards", "status", CardStatus),
        ("cards", "confidence", Confidence),
        ("cards", "risk", Risk),
        ("decisions", "decision", Decision),
        ("decisions", "reason", RejectReason),
        ("cause_ratings", "rating", CauseRating),
        ("verdicts", "verdict", Verdict),
    ],
)
def test_enum_checks_match_types(conn, table, column, enum):
    card_id = add_card(conn)
    for value in [*enum, "x"]:
        if table == "problems":
            values = problem_values(fingerprint="1" * 16)
        elif table == "cards":
            values = card_values(insert_problem_once(conn))
        else:
            values = history_values(table, card_id)
        values[column] = value
        if column == "decision":
            values["reason"] = "wrong_cause" if value == "no" else None
        if column == "reason":
            values["decision"] = "no"
        conn.execute("BEGIN")
        if value == "x":
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                insert(conn, table, **values)
        else:
            insert(conn, table, **values)
        conn.execute("ROLLBACK")


def insert_problem_once(conn):
    values = problem_values(fingerprint="2" * 16)
    row = conn.execute("SELECT id FROM problems WHERE fingerprint = ?", (values["fingerprint"],)).fetchone()
    return row["id"] if row else insert(conn, "problems", **values)


def test_signal_kind_is_checked(conn):
    add_day(conn)
    insert(conn, "signals", app_id="demo-shop", day=DAY, kind="error_count", count=1)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        insert(conn, "signals", app_id="demo-shop", day=DAY, kind="x", count=1)


@pytest.mark.parametrize("day", ["30.01.2026", "2026-02-30", "2026-01-30T00:00:00Z", ""])
def test_day_must_be_iso(conn, day):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        add_day(conn, day)


@pytest.mark.parametrize("time", ["2026-01-31T02:00:00+00:00", "2026-01-31T02:00:00", "2026-01-31", "Z"])
def test_time_must_end_in_z(conn, time):
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        insert(conn, "fetches", app_id="demo-shop", fetched_at=time, row_count=0, rejected="{}")


def test_time_with_fraction_is_accepted(conn):
    insert(
        conn, "fetches", app_id="demo-shop", fetched_at="2026-01-31T02:00:00.123456Z", row_count=0, rejected="{}"
    )


def test_newer_database_is_refused(tmp_path):
    path = tmp_path / "newer.db"
    other = sqlite3.connect(path)
    other.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    other.close()
    before = path.read_bytes()
    with pytest.raises(DatabaseError):
        connect(path)
    assert path.read_bytes() == before


def test_foreign_database_is_refused_and_not_changed(tmp_path):
    path = tmp_path / "foreign.db"
    other = sqlite3.connect(path)
    other.execute("CREATE TABLE notes (text TEXT)")
    other.close()
    before = path.read_bytes()
    with pytest.raises(DatabaseError):
        connect(str(path))
    assert path.read_bytes() == before


def test_reopening_keeps_data(tmp_path):
    path = tmp_path / "kept.db"
    first = connect(path)
    with transaction(first):
        add_day(first)
        add_signal(first, 7)
    first.close()
    again = connect(path)
    assert counts(again) == [7]
    again.close()


def test_failed_creation_leaves_no_tables(tmp_path, monkeypatch):
    path = tmp_path / "broken.db"
    schema = db._read_schema()
    monkeypatch.setattr(db, "_read_schema", lambda: schema + "\nCREATE TABLE fetches (id INTEGER);\n")
    with pytest.raises(sqlite3.OperationalError):
        connect(path)
    other = sqlite3.connect(path)
    assert other.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0
    assert other.execute("PRAGMA user_version").fetchone()[0] == 0
    other.close()


def test_many_first_connections_at_once(tmp_path):
    for attempt in range(20):
        path = tmp_path / f"race{attempt}.db"
        barrier = threading.Barrier(4)
        errors = []

        def open_once():
            barrier.wait()
            try:
                connect(path).close()
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=open_once) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []


def test_times_are_written_as_the_columns_require():
    warsaw = datetime.timezone(datetime.timedelta(hours=1))
    moment = datetime.datetime(2026, 1, 2, 0, 30, tzinfo=warsaw)
    assert db.utc_text(moment) == "2026-01-01T23:30:00Z"
    assert db.read_utc(db.utc_text(moment)) == moment
    with pytest.raises(ValueError):
        db.utc_text(datetime.datetime(2026, 1, 1))


def test_a_database_of_the_first_schema_is_refused(tmp_path):
    """It lacks tables that were added since: it would be accepted and diagnosis would never work."""
    path = tmp_path / "old.db"
    other = sqlite3.connect(path)
    other.executescript("CREATE TABLE problems (id INTEGER PRIMARY KEY); PRAGMA user_version = 1")
    other.close()
    assert SCHEMA_VERSION == 6
    with pytest.raises(DatabaseError, match="schema version 1, expected 6.*no conversion"):
        connect(path)
