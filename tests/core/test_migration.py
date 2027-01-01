import sqlite3
from pathlib import Path

import pytest

from kazimiesh.core import db
from kazimiesh.core.db import DatabaseError, connect

OLD = {version: (Path(__file__).parent / "fixtures" / f"schema_v{version}.sql").read_text(encoding="utf-8")
       for version in (3, 4, 5, 6)}
both = pytest.mark.parametrize("version", OLD)
TIME = "2026-01-31T02:00:00Z"
IDEA_TABLES = ("observed_days", "observations", "ideas", "idea_decisions", "idea_verdicts")


def old_database(path, version=3):
    conn = sqlite3.connect(path)
    conn.executescript(OLD[version] + f"\nPRAGMA user_version = {version}; PRAGMA journal_mode = WAL;")
    conn.execute(
        "INSERT INTO problems (app_id, fingerprint, kind, first_seen) VALUES ('demo-shop', 'f', 'error_volume', '2026-01-30')"
    )
    conn.execute(
        "INSERT INTO cards (app_id, problem_id, kind, evidence, fix, risk, created_at)"
        " VALUES ('demo-shop', 1, 'fix', 'e', 'f', 'low', ?)", (TIME,)
    )
    conn.execute("INSERT INTO decisions (card_id, decision, decided_at) VALUES (1, 'yes', ?)", (TIME,))
    conn.commit()
    conn.close()


def columns(conn):
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {t: [tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info({t})")] for t in tables}


@both
def test_an_old_database_is_converted_and_keeps_its_cards(tmp_path, version):
    old_database(tmp_path / "p.db", version)
    conn = connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert conn.execute("SELECT decision, note FROM decisions").fetchone()[:] == ("yes", None)
    conn.close()


def rules(conn):
    """The triggers and indexes, and the whole text of the tables that were added since version 4."""
    added = ("app_pauses", "automation_switches", "automatic_decisions", *IDEA_TABLES)
    return {r[0]: " ".join(r[1].split()) for r in conn.execute(
        f"SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL AND (type != 'table' OR name IN ({', '.join('?' * len(added))}))", added)}


@both
def test_a_converted_database_has_the_columns_and_rules_of_a_new_one(tmp_path, version):
    old_database(tmp_path / "old.db", version)
    converted, fresh = connect(tmp_path / "old.db"), connect(tmp_path / "new.db")
    assert columns(converted) == columns(fresh) and rules(converted) == rules(fresh)
    converted.close()
    fresh.close()


def test_the_converted_database_refuses_what_a_new_one_refuses(tmp_path):
    old_database(tmp_path / "p.db")
    conn = connect(tmp_path / "p.db")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO cause_ratings (card_id, rating, rated_at, note) VALUES (1, 'yes', ?, ?)",
                     (TIME, "x" * 501))
    with pytest.raises(sqlite3.IntegrityError):  # a note only belongs to a no
        conn.execute("INSERT INTO decisions (card_id, decision, decided_at, note) VALUES (1, 'yes', ?, 'n')", (TIME,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE decisions SET note = NULL")
    conn.close()


@both
def test_a_conversion_switches_nothing_on(tmp_path, version):
    old_database(tmp_path / "p.db", version)
    conn = connect(tmp_path / "p.db")
    for table in ("app_pauses", "automation_switches", "automatic_decisions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("table", ["app_pauses", "automation_switches", "automatic_decisions"])
def test_what_was_decided_cannot_be_changed(tmp_path, table):
    old_database(tmp_path / "p.db", 4)
    conn = connect(tmp_path / "p.db")
    conn.execute("INSERT INTO app_pauses VALUES (1, 'demo-shop', 1, 'owner', ?)", (TIME,))
    conn.execute("INSERT INTO automation_switches VALUES (1, 'demo-shop', 1, 'owner', 0, 0, ?)", (TIME,))
    conn.execute("INSERT INTO automatic_decisions VALUES (1, 'demo-shop', 1, NULL, NULL, 'asked', '{}', 'v', ?)", (TIME,))
    for words in (f"UPDATE {table} SET app_id = 'x'", f"DELETE FROM {table}"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(words)
    conn.close()


def test_a_copy_of_the_old_database_is_made_first(tmp_path):
    old_database(tmp_path / "p.db")
    connect(tmp_path / "p.db").close()
    kept = tmp_path / "p.db.before-v7"
    copy = sqlite3.connect(kept)
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 3
    assert copy.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    copy.close()


def test_an_older_copy_is_never_overwritten(tmp_path):
    old_database(tmp_path / "p.db")
    (tmp_path / "p.db.before-v7").write_bytes(b"precious")
    connect(tmp_path / "p.db").close()
    assert (tmp_path / "p.db.before-v7").read_bytes() == b"precious"
    assert (tmp_path / "p.db.before-v7-2").is_file()


def test_nothing_changes_when_the_copy_cannot_be_made(tmp_path, monkeypatch):
    old_database(tmp_path / "p.db")

    def fail(*_):
        raise OSError

    monkeypatch.setattr(db, "_copy_before", fail)
    with pytest.raises(DatabaseError, match="copy"):
        connect(tmp_path / "p.db")
    conn = sqlite3.connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    conn.close()


def test_a_conversion_that_fails_leaves_the_old_schema(tmp_path, monkeypatch):
    old_database(tmp_path / "p.db")
    script = db._read_sql("migrate_3_4.sql")
    monkeypatch.setattr(db, "_read_sql", lambda name: script + "\nNOT SQL;\n")
    with pytest.raises(sqlite3.OperationalError):
        connect(tmp_path / "p.db")
    conn = sqlite3.connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
    assert "note" not in [r[1] for r in conn.execute("PRAGMA table_info(decisions)")]
    conn.close()


def test_a_new_database_makes_no_copy(tmp_path):
    connect(tmp_path / "p.db").close()
    connect(tmp_path / "p.db").close()
    assert not list(tmp_path.glob("*.before-*"))


def test_version_6_keeps_every_card_and_adds_no_idea(tmp_path):
    old_database(tmp_path / "p.db", 5)
    conn = connect(tmp_path / "p.db")
    assert conn.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM ideas").fetchone()[0] == 0
    conn.close()


@pytest.mark.parametrize("table", ["idea_decisions", "idea_verdicts"])
def test_the_history_of_an_idea_cannot_be_changed(tmp_path, table):
    old_database(tmp_path / "p.db", 5)
    conn = connect(tmp_path / "p.db")
    add_idea(conn)
    conn.execute("INSERT INTO idea_decisions (idea_id, decision, decided_at) VALUES (1, 'yes', ?)", (TIME,))
    conn.execute("INSERT INTO idea_verdicts (idea_id, verdict, given_by, decided_at) VALUES (1, 'helped', 'owner', ?)",
                 (TIME,))
    for words in (f"UPDATE {table} SET idea_id = 2", f"DELETE FROM {table}"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(words)
    conn.close()


def add_idea(conn, words="More examples."):
    conn.execute("INSERT INTO ideas (project, app_id, words, created_at) VALUES ('demo', 'demo-shop', ?, ?)",
                 (words, TIME))


@pytest.mark.parametrize("statement", [
    "INSERT INTO idea_decisions (idea_id, decision, decided_at) VALUES (1, 'no', :t)",       # a no without why
    "INSERT INTO idea_decisions (idea_id, decision, reason, decided_at) VALUES (1, 'yes', 'bad_idea', :t)",
    "INSERT INTO idea_decisions (idea_id, decision, decided_at) VALUES (9, 'yes', :t)",      # no such idea
    "UPDATE ideas SET words = ''",
    "UPDATE ideas SET status = 'done'",
    "INSERT INTO observations (app_id, source, day, kind, name) VALUES ('demo-shop', 'app', '2026-01-30', 'metric', 'x')",
    "INSERT INTO observed_days (app_id, source, day) VALUES ('demo-shop', 'anyone', '2026-01-30')",
])
def test_the_new_tables_refuse_what_cannot_be(tmp_path, statement):
    conn = connect(tmp_path / "p.db")
    add_idea(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement, {"t": TIME} if ":t" in statement else {})
    conn.close()


def test_observations_go_with_their_day(tmp_path):
    conn = connect(tmp_path / "p.db")
    conn.execute("INSERT INTO observed_days (app_id, source, day) VALUES ('demo-shop', 'app', '2026-01-30')")
    conn.execute("INSERT INTO observations (app_id, source, day, kind, name, count)"
                 " VALUES ('demo-shop', 'app', '2026-01-30', 'step_count', 'buy', 3)")
    conn.execute("DELETE FROM observed_days")
    assert conn.execute("SELECT count(*) FROM observations").fetchone()[0] == 0
    conn.close()
