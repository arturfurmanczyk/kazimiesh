"""Put a backup in place of the database."""

import os
import signal
import sqlite3
import subprocess
import sys

import pytest
from service_helpers import environment, free_port, start

from kazimiesh import service
from kazimiesh.core.db import connect


def add_run(conn):
    conn.execute("INSERT INTO runs (job, started_at) VALUES ('night', '2026-03-01T02:30:00Z')")


def runs(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT count(*) FROM runs").fetchone()[0]
    finally:
        conn.close()


def restore(env, content: bytes):
    return subprocess.run(
        [sys.executable, "-m", "kazimiesh", "restore"], env=os.environ | env, input=content,
        capture_output=True, timeout=120,
    )


@pytest.fixture
def made(tmp_path):
    """A backup with one run, taken before two more were written."""
    env = environment(tmp_path)
    database = tmp_path / "kazimiesh.db"
    conn = connect(database)
    add_run(conn)
    service.backup(database, tmp_path / "copy.db")
    conn.close()
    return env, database, (tmp_path / "copy.db").read_bytes()


def kept(database):
    return [p for p in database.parent.glob("kazimiesh.db.before-restore-*") if not p.name.endswith(("-wal", "-shm"))]


def test_restore_after_an_unclean_stop(made):
    env, database, copy = made
    # Killed with rows that are only in the write-ahead log.
    code = (
        "import os, signal; from kazimiesh.core.db import connect; c = connect(os.environ['KAZIMIESH_DATABASE']);"
        "[c.execute(\"INSERT INTO runs (job, started_at) VALUES ('night', '2026-03-02T02:30:00Z')\")"
        " for _ in range(2)]; os.kill(os.getpid(), signal.SIGKILL)"
    )
    assert subprocess.run([sys.executable, "-c", code], env=os.environ | env).returncode == -signal.SIGKILL
    assert database.with_name("kazimiesh.db-wal").stat().st_size > 0
    result = restore(env, copy)
    assert result.returncode == service.OK, result.stderr
    conn = connect(database)
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    conn.close()
    (old,) = kept(database)
    assert runs(old) == 3  # nothing of the old database is lost
    assert not list(database.parent.glob("*.restore*"))


@pytest.mark.parametrize(("content", "reason"), [
    (b"", "empty"),
    (b"not a database, only text", "not a database"),
    ("damaged", "integrity"),
    ("foreign", "schema version"),
])
def test_a_wrong_file_changes_nothing(made, tmp_path, content, reason):
    env, database, copy = made
    if content == "damaged":
        content = copy[:4096] + b"\xff" * (len(copy) - 4096)
    elif content == "foreign":
        other = sqlite3.connect(tmp_path / "foreign.db")
        other.executescript("CREATE TABLE t (a); PRAGMA user_version = 1")
        other.close()
        content = (tmp_path / "foreign.db").read_bytes()
    before = database.read_bytes()
    result = restore(env, content)
    assert result.returncode == service.WRONG_CONFIGURATION
    assert reason in result.stderr.decode()
    assert database.read_bytes() == before and not kept(database)
    assert not list(database.parent.glob("*.restore*"))


def test_restore_of_a_damaged_old_database_keeps_its_files(made):
    env, database, copy = made
    database.write_bytes(b"damaged by the disk")
    assert restore(env, copy).returncode == service.OK
    (old,) = kept(database)
    assert old.read_bytes() == b"damaged by the disk" and runs(database) == 1


def test_restore_into_an_empty_volume(made):
    env, database, copy = made
    database.rename(database.with_name("gone.db"))
    assert restore(env, copy).returncode == service.OK
    assert runs(database) == 1 and not kept(database)


def test_restore_refuses_while_a_job_runs(made):
    env, database, copy = made
    with service.run_lock(database):
        result = restore(env, copy)
    assert result.returncode == service.BUSY and b"stop the service" in result.stderr


def test_restore_refuses_while_the_service_runs(made, tmp_path):
    env, database, copy = made
    env |= {"KAZIMIESH_PORT": str(free_port())}
    service_process = start(["serve"], env)
    try:
        for line in iter(service_process.stdout.readline, ""):
            if "starts" in line:  # the schedule runs, so the lock is held
                break
        result = restore(env, copy)
        assert result.returncode == service.BUSY and b"stop the service" in result.stderr
    finally:
        service_process.terminate()
        service_process.communicate(timeout=120)
    assert restore(env, copy).returncode == service.OK


def test_a_copy_of_the_schema_before_is_taken_back(made):
    env, database, copy = made
    old = database.parent / "old.db"
    old.write_bytes(copy)
    conn = sqlite3.connect(old)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()
    assert restore(env, old.read_bytes()).returncode == service.OK
