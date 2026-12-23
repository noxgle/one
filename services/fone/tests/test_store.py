"""Testy magazynu SQLite i runnera migracji (Faza 4)."""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from fone.store import MigrationError, SQLiteStore

_FIXTURE_V1 = Path(__file__).parent / "fixtures" / "store_v1.sql"


def _create_v1_database(db_path: Path) -> None:
    """Zbuduj bazę w schemacie v1 z fixture."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(_FIXTURE_V1.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def _columns(db_path: Path, table: str) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
    finally:
        conn.close()


def _version_rows(db_path: Path) -> list[int]:
    conn = sqlite3.connect(db_path)
    try:
        return [row[0] for row in conn.execute("SELECT version FROM schema_version ORDER BY version")]
    finally:
        conn.close()


# ── Migracje ──────────────────────────────────────────────────────────────


def test_empty_database_migrates_to_head(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    assert store.schema_version() == 0

    assert store.migrate() == 4
    assert store.schema_version() == 4
    assert _version_rows(store.db_path) == [1, 2, 3, 4]


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    assert store.migrate() == 4
    assert store.migrate() == 4
    assert _version_rows(store.db_path) == [1, 2, 3, 4]


def test_expected_schema_columns(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    store.migrate()

    with store.connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {"schema_version", "sessions", "jobs", "job_events"} <= tables

    assert {"id", "name", "cwd", "session_path", "state", "created_at", "last_used_at"} <= set(
        _columns(store.db_path, "sessions")
    )
    assert {
        "id", "session_id", "status", "message", "attachments_json",
        "result_text", "error_code", "error_msg", "question",
        "created_at", "started_at", "finished_at", "idempotency_key",
        "events_count", "transcript_truncated", "one_run_id", "graph_id",
    } <= set(_columns(store.db_path, "jobs"))
    assert {"job_id", "seq", "event_json"} <= set(_columns(store.db_path, "job_events"))


def test_v1_fixture_migrates_to_head_and_preserves_data(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    _create_v1_database(store.db_path)
    assert store.schema_version() == 1

    session_id, job_id = "a" * 32, "b" * 32
    conn = sqlite3.connect(store.db_path)
    try:
        conn.execute(
            "INSERT INTO sessions(id, name, cwd, state, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (session_id, "stara", "/tmp/ws", "idle", 10.0, 11.0),
        )
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, session_id, "succeeded", "hello", 12.0),
        )
        conn.execute(
            "INSERT INTO job_events(job_id, seq, event_json) VALUES (?, ?, ?)",
            (job_id, 1, '{"type":"message_update"}'),
        )
        conn.commit()
    finally:
        conn.close()

    assert store.migrate() == 4
    assert _version_rows(store.db_path) == [1, 2, 3, 4]
    assert "idempotency_key" in _columns(store.db_path, "jobs")

    with store.connection() as conn:
        assert conn.execute("SELECT name FROM sessions WHERE id = ?", (session_id,)).fetchone()["name"] == "stara"
        assert conn.execute("SELECT message FROM jobs WHERE id = ?", (job_id,)).fetchone()["message"] == "hello"
        assert conn.execute("SELECT COUNT(*) AS n FROM job_events").fetchone()["n"] == 1


def test_v2_database_gains_transcript_metadata(tmp_path: Path) -> None:
    """DB w wersji 2 migruje do v3 bez utraty istniejących jobów."""
    migrations_v2 = tmp_path / "migrations_v2"
    migrations_v2.mkdir()
    source = Path(__file__).resolve().parent.parent / "fone" / "migrations"
    for name in ("001_initial.sql", "002_idempotency.sql"):
        shutil.copy(source / name, migrations_v2 / name)

    store_v2 = SQLiteStore(tmp_path, migrations_dir=migrations_v2)
    assert store_v2.migrate() == 2
    session_id, job_id = "9" * 32, "8" * 32
    with store_v2.connection() as conn:
        conn.execute(
            "INSERT INTO sessions(id, cwd, state, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, "/tmp/ws", "idle", 1.0, 1.0),
        )
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, session_id, "succeeded", "stary job", 2.0),
        )

    store = SQLiteStore(tmp_path)
    assert store.migrate() == 4

    with store.connection() as conn:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert row["message"] == "stary job"
    assert row["events_count"] == 0
    assert row["transcript_truncated"] == 0
    assert row["one_run_id"] is None
    assert row["graph_id"] is None


def test_idempotency_key_is_unique_only_when_set(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    store.migrate()
    session_id = "c" * 32

    with store.connection() as conn:
        conn.execute(
            "INSERT INTO sessions(id, cwd, state, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, "/tmp/ws", "idle", 1.0, 1.0),
        )
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, idempotency_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("d" * 32, session_id, "queued", "one", "key-1", 1.0),
        )
        # Wiele jobów bez klucza jest dozwolone (NULL nie narusza UNIQUE).
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("e" * 32, session_id, "queued", "two", 2.0),
        )
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("f" * 32, session_id, "queued", "three", 3.0),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO jobs(id, session_id, status, message, idempotency_key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("g" * 32, session_id, "queued", "dup", "key-1", 4.0),
            )


# ── PRAGMA, kaskady, spójność ─────────────────────────────────────────────


def test_wal_pragmas_are_enabled(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path, busy_timeout=2.5)
    store.migrate()

    with store.connection() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2500
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL


def test_foreign_keys_cascade_on_session_delete(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    store.migrate()
    session_id, job_id = "1" * 32, "2" * 32

    with store.connection() as conn:
        conn.execute(
            "INSERT INTO sessions(id, cwd, state, created_at, last_used_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session_id, "/tmp/ws", "idle", 1.0, 1.0),
        )
        conn.execute(
            "INSERT INTO jobs(id, session_id, status, message, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (job_id, session_id, "queued", "hi", 1.0),
        )
        conn.execute(
            "INSERT INTO job_events(job_id, seq, event_json) VALUES (?, ?, ?)",
            (job_id, 1, "{}"),
        )
        conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0] == 0


def test_crash_during_write_leaves_database_usable(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path)
    store.migrate()

    with store.connection() as conn:
        conn.execute("CREATE TABLE crash_probe (value INTEGER)")

    script = """
import os
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("PRAGMA journal_mode = WAL")
conn.execute("BEGIN IMMEDIATE")
for i in range(2000):
    conn.execute("INSERT INTO crash_probe(value) VALUES (?)", (i,))
os._exit(9)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(store.db_path)],
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 9, result.stderr

    assert store.integrity_check() == "ok"
    assert store.schema_version() == 4
    with store.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM crash_probe").fetchone()[0] == 0


# ── Walidacja migracji ────────────────────────────────────────────────────


def test_invalid_migration_filename_is_rejected(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "bad.sql").write_text("CREATE TABLE x (id INTEGER);", encoding="utf-8")

    store = SQLiteStore(tmp_path, migrations_dir=migrations)
    with pytest.raises(MigrationError):
        store.migrate()


def test_duplicate_migration_version_is_rejected(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_a.sql").write_text("CREATE TABLE a (id INTEGER);", encoding="utf-8")
    (migrations / "001_b.sql").write_text("CREATE TABLE b (id INTEGER);", encoding="utf-8")

    store = SQLiteStore(tmp_path, migrations_dir=migrations)
    with pytest.raises(MigrationError):
        store.discover_migrations()


def test_failed_migration_is_atomic(tmp_path: Path) -> None:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "001_broken.sql").write_text(
        "CREATE TABLE ok_table (id INTEGER);\n"
        "CREATE TABLE bad_table (id INTEGER, id INTEGER);\n",
        encoding="utf-8",
    )

    store = SQLiteStore(tmp_path, migrations_dir=migrations)
    with pytest.raises(sqlite3.OperationalError):
        store.migrate()

    assert store.schema_version() == 0
    with store.connection() as conn:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ok_table'"
        ).fetchone()
    assert exists is None
