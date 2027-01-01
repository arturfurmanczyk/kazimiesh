"""The conversion from schema 6, where rows of the workshop and of releases could only belong to cards."""

import sqlite3
from pathlib import Path

import pytest

from kazimiesh.core import db
from kazimiesh.core.db import DatabaseError, connect

OLD = (Path(__file__).parent / "fixtures" / "schema_v6.sql").read_text(encoding="utf-8")
TIME = "2026-01-31T02:00:00Z"
REBUILT = ("changes", "orders", "repairs", "messages", "automatic_decisions")
TABLES = (*REBUILT, "release_steps", "release_tries", "cards", "ideas", "decisions")
APPEND_ONLY = ("changes", "orders", "release_steps", "automatic_decisions")


def filled(path, cards=3):
    conn = sqlite3.connect(path)
    conn.executescript(OLD + "\nPRAGMA user_version = 6; PRAGMA journal_mode = WAL;")
    conn.execute("INSERT INTO ideas (project, app_id, words, created_at) VALUES ('demo', 'demo-shop', 'w', ?)", (TIME,))
    for number in range(1, cards + 1):
        commit = f"{number:040x}"
        conn.execute("INSERT INTO problems (app_id, fingerprint, kind, first_seen)"
                     " VALUES ('demo-shop', ?, 'error_volume', '2026-01-30')", (str(number),))
        conn.execute("INSERT INTO cards (app_id, problem_id, kind, evidence, fix, risk, created_at)"
                     " VALUES ('demo-shop', ?, 'fix', 'e', 'f', 'low', ?)", (number, TIME))
        conn.execute("INSERT INTO decisions (card_id, decision, decided_at) VALUES (?, 'yes', ?)", (number, TIME))
        # Ids with gaps, so that a conversion that numbers anew shows.
        change = number * 10
        conn.execute(
            "INSERT INTO changes VALUES (?, 'demo-shop', ?, ?, ?, '[\"a.py\"]', 1, 1, 'a', 'b', 0, 'low', 'p', 'd',"
            " 'r', ?)", (change, commit, "f" * 40, number, TIME))
        conn.execute("INSERT INTO orders VALUES (?, ?, ?, 'approve', ?)", (change + 1, number, change, TIME))
        conn.execute("INSERT INTO orders VALUES (?, ?, NULL, 'again', ?)", (change + 2, number, TIME))
        conn.execute("INSERT INTO release_steps VALUES (?, ?, 'merging', ?)", (change, change, TIME))
        conn.execute("INSERT INTO release_tries VALUES (?, 'busy', ?, ?)", (change, change + 1, TIME))
        conn.execute("INSERT INTO repairs (id, card_id, order_id, started_at, reason) VALUES (?, ?, 0, ?, 'ready')",
                     (change, number, TIME))
        conn.execute("INSERT INTO messages VALUES (?, ?, ?, 'failed', NULL, ?, NULL)",
                     (change, f"change {number}", number, TIME))
        conn.execute("INSERT INTO automatic_decisions VALUES (?, 'demo-shop', ?, ?, 'asked', '{}', 'v', ?)",
                     (change, number, change, TIME))
    conn.commit()
    conn.close()


def everything(conn):
    rows = {}
    for table in TABLES:
        found = conn.execute(f"SELECT * FROM {table} ORDER BY rowid")
        names = [column[0] for column in found.description]
        rows[table] = [{name: value for name, value in zip(names, row) if not (name in ("idea_id", "topics") and value is None)}
                       for row in found.fetchall()]
    return rows


def before(path):
    conn = sqlite3.connect(path)
    try:
        return everything(conn), sorted(conn.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    finally:
        conn.close()


def test_every_row_and_link_survives(tmp_path):
    filled(tmp_path / "p.db")
    old, _ = before(tmp_path / "p.db")
    conn = connect(tmp_path / "p.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 7
    assert everything(conn) == old
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("INSERT INTO release_steps (change_id, step, recorded_at) VALUES (999, 'merged', ?)", (TIME,))
    for table in APPEND_ONLY:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(f"DELETE FROM {table}")
    conn.close()


def test_the_converted_database_is_a_new_one_in_everything(tmp_path):
    filled(tmp_path / "old.db")
    connect(tmp_path / "old.db").close()
    connect(tmp_path / "new.db").close()
    _, converted = before(tmp_path / "old.db")
    _, fresh = before(tmp_path / "new.db")
    changed = (*REBUILT, "changes_card", "changes_idea", "automatic_decisions_card", "automatic_decisions_idea",
               *(f"{table}_no_{what}" for table in APPEND_ONLY for what in ("update", "delete")))

    def of(found):
        return {name: " ".join(sql.split()) for name, sql in found if name in changed}

    assert of(converted) == of(fresh) and len(of(fresh)) == len(changed)


def test_a_conversion_cut_off_anywhere_leaves_the_old_database(tmp_path, monkeypatch):
    filled(tmp_path / "p.db")
    state = before(tmp_path / "p.db")
    script = db._read_sql("migrate_6_7.sql")
    lines = script.splitlines(keepends=True)
    ends = [at for at in range(1, len(lines) + 1) if sqlite3.complete_statement("".join(lines[:at]))
            and lines[at - 1].rstrip().endswith(";")]
    assert len(ends) > 20
    for at in ends:
        monkeypatch.setattr(db, "_read_sql", lambda name: "".join(lines[:at]) + "\nNOT SQL;\n")
        with pytest.raises(sqlite3.OperationalError):
            connect(tmp_path / "p.db")
        assert before(tmp_path / "p.db") == state
    monkeypatch.undo()
    conn = connect(tmp_path / "p.db")
    assert everything(conn) == state[0]
    conn.close()


def test_a_conversion_that_would_lose_a_link_changes_nothing(tmp_path):
    filled(tmp_path / "p.db")
    old = sqlite3.connect(tmp_path / "p.db")  # foreign keys are off here
    old.execute("INSERT INTO release_steps (change_id, step, recorded_at) VALUES (999, 'merged', ?)", (TIME,))
    old.commit()
    old.close()
    state = before(tmp_path / "p.db")
    with pytest.raises(DatabaseError, match="link"):
        connect(tmp_path / "p.db")
    assert before(tmp_path / "p.db") == state


def many_ideas(path, ideas=300):
    """A large database with ideas in every state an earlier version knew."""
    filled(path, cards=400)
    states = ("waiting", "draft", "open", "later", "talking", "rejected", "building", "measuring", "closed")
    conn = sqlite3.connect(path)
    for number in range(ideas):
        state = states[number % len(states)]
        conn.execute(
            "INSERT INTO ideas (project, app_id, words, status, created_at, release_version)"
            " VALUES ('demo', 'demo-shop', ?, ?, ?, ?)",
            (f"invented {number}", state, TIME, "1.0" if state == "building" and number % 2 else None))
    conn.commit()
    conn.close()


def test_drafts_open_and_ideas_given_as_a_file_wait_to_be_asked(tmp_path):
    many_ideas(tmp_path / "p.db")
    old = sqlite3.connect(tmp_path / "p.db")
    statuses = dict(old.execute("SELECT id, status FROM ideas"))
    old.close()
    conn = connect(tmp_path / "p.db")
    wanted = {number: "open" if status == "draft" else status for number, status in statuses.items()}
    assert dict(conn.execute("SELECT id, status FROM ideas")) == wanted
    marked = [row[0] for row in conn.execute(
        "SELECT idea_id FROM automatic_decisions WHERE idea_id IS NOT NULL AND change_id IS NULL AND result = 'asked'"
        " ORDER BY idea_id")]
    assert marked == sorted(number for number, status in statuses.items() if status == "building") and marked
    assert conn.execute("SELECT count(*) FROM changes").fetchone()[0] == 400
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
    again = connect(tmp_path / "p.db")  # a second start marks nothing twice
    assert again.execute("SELECT count(*) FROM automatic_decisions WHERE idea_id IS NOT NULL").fetchone()[0] \
        == len(marked)
    again.close()


def test_a_large_conversion_cut_off_near_its_end_leaves_the_old_database(tmp_path, monkeypatch):
    many_ideas(tmp_path / "p.db")
    state = before(tmp_path / "p.db")
    script = db._read_sql("migrate_6_7.sql")
    for end in ("PRAGMA legacy_alter_table = OFF;", "WHERE status = 'draft';", "WHERE status = 'building';"):
        cut = script[:script.index(end) + len(end)]
        monkeypatch.setattr(db, "_read_sql", lambda name: cut + "\nNOT SQL;\n")
        with pytest.raises(sqlite3.OperationalError):
            connect(tmp_path / "p.db")
        assert before(tmp_path / "p.db") == state
