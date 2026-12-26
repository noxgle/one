"""Testy trwałości jobów i transkryptów w SQLite (Faza 4)."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.errors import install_error_handlers
from fone.jobs import Job, JobManager
from fone.sessions import SessionRegistry
from fone.store import SQLiteJobStore, SQLiteStore
from fone.worker import SessionWorker


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Wykonaj zapytanie read-only na pliku DB."""
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _event_count(db_path: Path, job_id: str) -> int:
    """Liczba eventów zapisanych dla joba."""
    rows = _query(
        db_path, "SELECT COUNT(*) AS n FROM job_events WHERE job_id = ?", (job_id,)
    )
    return int(rows[0]["n"])


def _wait_event_count(
    db_path: Path, job_id: str, *, minimum: int = 1, timeout: float = 5.0
) -> int:
    """Czekaj, aż w DB pojawi się ``minimum`` eventów joba."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        count = _event_count(db_path, job_id)
        if count >= minimum:
            return count
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} persisted fewer than {minimum} events")


@contextmanager
def _client(
    tmp_path: Path,
    *extra: str,
    max_transcript_bytes: int = 5 * 1024 * 1024,
    event_flush_interval: float = 0.02,
    max_running_jobs: int = 8,
) -> Iterator[tuple[TestClient, JobManager, SessionRegistry, SQLiteStore]]:
    """Aplikacja testowa z trwałym magazynem jobów na wspólnej DB."""
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        max_transcript_bytes=max_transcript_bytes,
        flush_every=50,
        flush_interval=0.05,
    )

    fake = Path(__file__).with_name("fake_one.py")

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            resume_session_path=info.session_path,
            rpc_command=[sys.executable, str(fake), "--scenario", "happy", *extra],
        )

    manager = JobManager(
        registry,
        job_store,
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        event_flush_interval=event_flush_interval,
        max_running_jobs=max_running_jobs,
    )

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_jobs_router(manager))

    with TestClient(app) as client:
        yield client, manager, registry, sqlite_store


def _create_session(client: TestClient) -> str:
    response = client.post("/v1/sessions")
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _submit(client: TestClient, session_id: str, message: str = "hello") -> str:
    response = client.post(
        f"/v1/sessions/{session_id}/prompts", json={"message": message}
    )
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def _wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def _restarted_jobs_client(tmp_path: Path) -> TestClient:
    """Klient tylko-do-odczytu z nowym rejestrem (symulacja restartu)."""
    registry = SessionRegistry(tmp_path)
    manager = JobManager(
        registry,
        SQLiteJobStore(SQLiteStore(tmp_path), session_provider=registry.get),
        one_home_dir=tmp_path / "one-home",
    )
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_jobs_router(manager))
    return TestClient(app)


# ── Zapis ukończonego joba ────────────────────────────────────────────────


def test_completed_job_and_transcript_are_persisted(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, registry, sqlite_store):
        sid = _create_session(client)
        job_id = _submit(client, sid)
        finished = _wait_job(client, job_id)
        assert finished["status"] == "succeeded"
        assert finished["transcript_truncated"] is False
        assert finished["events_count"] > 0

        rows = _query(
            sqlite_store.db_path, "SELECT * FROM jobs WHERE id = ?", (job_id,)
        )
        assert len(rows) == 1
        row = rows[0]
        assert row["session_id"] == sid
        assert row["status"] == "succeeded"
        assert row["events_count"] == finished["events_count"]
        assert row["result_text"] == finished["result_text"]
        assert _event_count(sqlite_store.db_path, job_id) == row["events_count"]

        # FK jobs.session_id wymagał wiersza sesji — resolver ją zapisał.
        session_rows = _query(
            sqlite_store.db_path, "SELECT * FROM sessions WHERE id = ?", (sid,)
        )
        assert len(session_rows) == 1
        assert session_rows[0]["cwd"] == str(registry.get(sid).cwd)

        full = client.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        assert len(full["transcript"]) == full["events_count"]

        listed = client.get(f"/v1/jobs?session_id={sid}").json()["jobs"]
        assert [item["job_id"] for item in listed] == [job_id]
        assert "transcript" not in listed[0]


def test_job_is_readable_from_database_after_restart(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, _):
        sid = _create_session(client)
        job_id = _submit(client, sid)
        finished = _wait_job(client, job_id)
        expected_count = finished["events_count"]
        expected_text = finished["result_text"]

    with _restarted_jobs_client(tmp_path) as restarted:
        data = restarted.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        assert data["job_id"] == job_id
        assert data["status"] == "succeeded"
        assert data["result_text"] == expected_text
        assert data["events_count"] == expected_count
        assert len(data["transcript"]) == expected_count
        assert data["transcript_truncated"] is False


@pytest.mark.parametrize("same_session", [True, False], ids=["session-queue", "global-slot"])
def test_abort_queued_job_survives_queue_drain(tmp_path: Path, same_session: bool) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release), max_running_jobs=1) as (
        client, _, _, sqlite_store,
    ):
        first_sid = _create_session(client)
        first = _submit(client, first_sid, "block the only slot")
        _wait_event_count(sqlite_store.db_path, first)

        sid = first_sid if same_session else _create_session(client)
        queued = _submit(client, sid, "cancel me")
        assert client.get(f"/v1/jobs/{queued}").json()["status"] == "queued"
        response = client.post(f"/v1/jobs/{queued}/abort")
        assert response.status_code == 202
        assert response.json()["status"] == "aborted"

        assert client.post(f"/v1/jobs/{first}/abort").status_code == 202
        release.touch()
        assert _wait_job(client, first)["status"] == "aborted"
        # Następny job w tej samej sesji kończy się dopiero po obsłużeniu kolejki.
        following = _submit(client, sid, "after cancellation")
        assert _wait_job(client, following)["status"] == "succeeded"

        saved = client.get(f"/v1/jobs/{queued}?include_transcript=true").json()
        assert saved["status"] == "aborted"
        assert saved.get("started_at") is None
        assert saved["events_count"] == 0
        assert saved["transcript"] == []


# ── Zapis przyrostowy i recovery ──────────────────────────────────────────


def test_events_are_written_before_job_finishes(tmp_path: Path) -> None:
    with _client(
        tmp_path, "--hang", "--delay-ms", "20", event_flush_interval=0.01
    ) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        job_id = _submit(client, sid)

        count = _wait_event_count(sqlite_store.db_path, job_id, minimum=1)
        assert count > 0
        rows = _query(
            sqlite_store.db_path, "SELECT status FROM jobs WHERE id = ?", (job_id,)
        )
        assert rows[0]["status"] == "running"

        assert client.post(f"/v1/jobs/{job_id}/abort").status_code == 202
        assert _wait_job(client, job_id)["status"] == "aborted"


def test_interrupted_job_keeps_partial_transcript(tmp_path: Path) -> None:
    with _client(
        tmp_path, "--hang", "--delay-ms", "5", event_flush_interval=0.01
    ) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        job_id = _submit(client, sid)
        persisted = _wait_event_count(sqlite_store.db_path, job_id, minimum=2)

    # Shutdown anulował konsumenta; job pozostał w stanie running.
    rows = _query(
        sqlite_store.db_path, "SELECT status FROM jobs WHERE id = ?", (job_id,)
    )
    assert rows[0]["status"] == "running"
    assert persisted > 0

    job_store = SQLiteJobStore(SQLiteStore(tmp_path))
    assert job_store.interrupt_active() == 1
    assert job_store.interrupt_active() == 0

    with _restarted_jobs_client(tmp_path) as restarted:
        data = restarted.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        assert data["status"] == "interrupted"
        assert data["error"]["code"] == "interrupted"
        assert 0 < len(data["transcript"]) <= data["events_count"]
        assert data["finished_at"] is not None


# ── Limit rozmiaru transkryptu ────────────────────────────────────────────


def test_transcript_is_truncated_at_byte_limit(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        max_transcript_bytes=300,
        flush_every=1,
        flush_interval=0.0,
    )

    job = Job(session_id=sid, message="duży transkrypt")
    job_store.save(job)
    events = [{"type": "message_delta", "delta": "x" * 80} for _ in range(10)]
    truncated = job_store.append_events(job.job_id, events)
    assert truncated is True

    job.events_count, job.transcript_truncated = 10, True
    job_store.save(job)

    loaded = job_store.get(job.job_id)
    assert loaded is not None
    assert loaded.events_count == 10
    assert loaded.transcript_truncated is True

    stored = job_store.get_events(job.job_id)
    assert 0 < len(stored) < 10
    # Każdy zapisany event mieści się w limicie łącznie.
    total = sum(
        len(json.dumps(e, ensure_ascii=False).encode("utf-8"))
        for e in stored
    )
    assert total <= 300


def test_save_flushes_buffered_events(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        flush_every=100,
        flush_interval=3600.0,
    )

    job = Job(session_id=sid, message="bufory")
    job_store.save(job)
    events = [{"type": "message_delta", "delta": str(i)} for i in range(3)]
    assert job_store.append_events(job.job_id, events) is False
    assert _event_count(sqlite_store.db_path, job.job_id) == 0

    job.events_count = len(events)
    job_store.save(job)
    assert _event_count(sqlite_store.db_path, job.job_id) == len(events)

    loaded = job_store.get(job.job_id)
    assert loaded is not None
    assert loaded.events_count == len(events)
    assert job_store.get_events(job.job_id) == events


def test_job_event_stream_reports_history_truncation_and_replay_gap(tmp_path: Path) -> None:
    """T045 / P9-005 variant A: SSE exposes truncated history and replay gaps.

    After the transcript byte limit is hit, subsequent events are not stored.
    A client asking for an older sequence cannot replay that history, so the
    stream metadata must say so explicitly instead of silently omitting it.
    """
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        max_transcript_bytes=300,
        flush_every=1,
        flush_interval=0.0,
    )
    from fone.jobs import Job, JobManager

    job = Job(session_id=sid, message="historii")
    job_store.save(job)
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")
    events = [{"type": "task_started", "graphId": "g1", "taskId": f"t{i}", "pad": "x" * 80}
              for i in range(10)]
    for event in events:
        manager._record_event(job, event)
    job_store.flush_events(job.job_id)
    stored = job_store.get_events(job.job_id)
    assert 0 < len(stored) < len(events)

    meta = manager.job_event_stream_meta(job.job_id, after_seq=0)
    assert meta["historyTruncated"] is True
    assert meta["eventsCount"] == len(events)
    assert meta["earliestSeq"] == 1
    assert meta["replayUnavailable"] is False

    # A reconnect whose Last-Event-ID points beyond the persisted prefix
    # cannot replay that history: flagged explicitly.
    gap = manager.job_event_stream_meta(job.job_id, after_seq=len(stored) + 3)
    assert gap["replayUnavailable"] is True
    assert gap["historyTruncated"] is True
    assert gap["requestedAfterSeq"] == len(stored) + 3

    # Unknown job is still an error.
    import pytest as _pytest

    from fone.jobs import JobNotFoundError

    with _pytest.raises(JobNotFoundError):
        manager.job_event_stream_meta("missing", after_seq=0)


def test_transcript_byte_limit_counts_utf8_bytes_after_store_restart(tmp_path: Path) -> None:
    """T076 / R9-005: the byte limit stays a real UTF-8 byte limit after restart."""
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    path = sqlite_store.db_path
    job_store = SQLiteJobStore(
        sqlite_store, session_provider=registry.get,
        max_transcript_bytes=400, flush_every=1, flush_interval=0.0,
    )
    job = Job(session_id=sid, message="unicode")
    job_store.save(job)
    # Multibyte payloads: 100 characters but ~300 bytes each.
    events = [{"type": "message_delta", "delta": "ż" * 50 + "🙂" * 25} for _ in range(4)]
    job_store.append_events(job.job_id, events)
    job_store.flush_events(job.job_id)
    stored_before = job_store.get_events(job.job_id)
    assert 0 < len(stored_before) < len(events)

    # Restart: a brand-new store instance over the same SQLite file.
    restarted = SQLiteStore(tmp_path)
    restarted.migrate()
    job_store2 = SQLiteJobStore(
        restarted, session_provider=registry.get,
        max_transcript_bytes=400, flush_every=1, flush_interval=0.0,
    )
    assert Path(path).exists()
    truncated = job_store2.append_events(job.job_id, [{"type": "message_delta", "delta": "ż" * 60}])
    # The limit was already reached in bytes; characters alone would have room.
    assert truncated is True
    stored_after = job_store2.get_events(job.job_id)
    total_bytes = sum(len(json.dumps(e, ensure_ascii=False).encode("utf-8")) for e in stored_after)
    assert total_bytes <= 400
    assert len(stored_after) == len(stored_before)
