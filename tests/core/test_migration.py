import sqlite3
from pathlib import Path

import pytest

from kazimiesh.core import db
from kazimiesh.core.db import DatabaseError, connect

V3 = (Path(__file__).parent / "fixtures" / "schema_v3.sql").read_text(encoding="utf-8")
TIME = "2026-01-31T02:00:00Z"


def old_database(path):
    conn = sqlite3.connect(path)
    conn.executescript(V3 + "\nPRAGMA user_version = 3; PRAGMA journal_mode = WAL;")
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


def test_an_old_database_is_converted_and_keeps_its_cards(tmp_path):
    old_database(tmp_path / "p.db")
    conn = connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    assert conn.execute("SELECT decision, note FROM decisions").fetchone()[:] == ("yes", None)
    conn.close()


def test_a_converted_database_has_the_columns_of_a_new_one(tmp_path):
    old_database(tmp_path / "old.db")
    converted, fresh = connect(tmp_path / "old.db"), connect(tmp_path / "new.db")
    assert columns(converted) == columns(fresh)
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


def test_a_copy_of_the_old_database_is_made_first(tmp_path):
    old_database(tmp_path / "p.db")
    connect(tmp_path / "p.db").close()
    kept = tmp_path / "p.db.before-v4"
    copy = sqlite3.connect(kept)
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 3
    assert copy.execute("SELECT count(*) FROM cards").fetchone()[0] == 1
    copy.close()


def test_an_older_copy_is_never_overwritten(tmp_path):
    old_database(tmp_path / "p.db")
    (tmp_path / "p.db.before-v4").write_bytes(b"precious")
    connect(tmp_path / "p.db").close()
    assert (tmp_path / "p.db.before-v4").read_bytes() == b"precious"
    assert (tmp_path / "p.db.before-v4-2").is_file()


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
