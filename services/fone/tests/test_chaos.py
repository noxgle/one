"""Testy chaos: zabicie `one`, nagły restart API, read-only volume, restart×3.

Każdy scenariusz kończy się asercją, że serwis przyjmuje nowy prompt i kończy
go statusem ``succeeded`` — czyli po awarii wraca do pracy.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import fone.main as main_module
from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.errors import install_error_handlers
from fone.jobs import JobManager
from fone.sessions import SessionRegistry
from fone.store import SQLiteJobStore, SQLiteSessionStore, SQLiteStore
from fone.worker import SessionWorker

_FAKE_ONE = Path(__file__).with_name("fake_one.py")


# ── Infrastruktura testowa ───────────────────────────────────────────────


@contextmanager
def _client(
    tmp_path: Path,
    *extra: str,
    recover: bool = False,
) -> Iterator[tuple[TestClient, JobManager, SessionRegistry, SQLiteStore]]:
    """Aplikacja z trwałym store; ``recover`` odwzorowuje startup po awarii."""
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    session_store = SQLiteSessionStore(sqlite_store)
    registry = SessionRegistry(tmp_path, store=session_store)
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        flush_every=1,
        flush_interval=0.01,
    )

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            resume_session_path=info.session_path,
            rpc_command=[sys.executable, str(_FAKE_ONE), "--scenario", "happy", *extra],
            max_restarts=3,
            restart_base_delay=0.02,
            restart_max_delay=0.05,
        )

    manager = JobManager(
        registry,
        job_store,
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        event_flush_interval=0.01,
    )

    @asynccontextmanager
    async def lifespan(app):
        if recover:
            session_store.recover()
            job_store.interrupt_active()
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


def _submit(
    client: TestClient,
    session_id: str,
    message: str = "hello",
    *,
    key: str | None = None,
) -> str:
    headers = {"Idempotency-Key": key} if key is not None else {}
    response = client.post(
        f"/v1/sessions/{session_id}/prompts",
        json={"message": message},
        headers=headers,
    )
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def _job(client: TestClient, job_id: str) -> dict:
    response = client.get(f"/v1/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _wait_status(
    client: TestClient,
    job_id: str,
    expected: str,
    timeout: float = 10.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = _job(client, job_id)
        if data["status"] == expected:
            return data
        time.sleep(0.02)
    raise AssertionError(
        f"job {job_id} did not reach {expected!r}: {_job(client, job_id)}"
    )


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _wait_event_count(
    db_path: Path,
    job_id: str,
    *,
    minimum: int = 1,
    timeout: float = 5.0,
) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = _query(
            db_path,
            "SELECT COUNT(*) AS n FROM job_events WHERE job_id = ?",
            (job_id,),
        )
        count = int(rows[0]["n"])
        if count >= minimum:
            return count
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} persisted fewer than {minimum} events")


def _checkpoint_and_remove_wal(db_path: Path) -> None:
    """Zamknij WAL, żeby read-only symulacja nie zależała od otwartego pliku."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        path = db_path.with_name(db_path.name + suffix)
        if path.exists():
            path.unlink()


# ── (a) kill -9 `one` w trakcie joba ────────────────────────────────────


def test_kill_one_mid_job_interrupts_and_worker_recovers(tmp_path: Path) -> None:
    """Ubicie procesu `one` kończy job jako interrupted; następny prompt działa."""
    release = tmp_path / "release.flag"
    with _client(
        tmp_path, "--hang", "--hang-until", str(release)
    ) as (client, manager, _, sqlite_store):
        session_id = _create_session(client)
        job_id = _submit(client, session_id, "zabij mnie")

        _wait_status(client, job_id, "running")
        persisted = _wait_event_count(sqlite_store.db_path, job_id, minimum=1)

        worker = manager.get_worker(session_id)
        assert worker is not None
        old_pid = worker.pid
        assert old_pid is not None

        os.kill(old_pid, 9)

        interrupted = _wait_status(client, job_id, "interrupted")
        assert interrupted["error"]["code"] == "interrupted"
        assert interrupted["events_count"] > 0
        assert persisted > 0

        # Restartowany fake `one` ma zejść z hanga przy kolejnym prompcie.
        release.touch()

        fresh_job = _submit(client, session_id, "po killu")
        finished = _wait_status(client, fresh_job, "succeeded")
        assert finished["result_text"] == "ok"

        assert worker.pid is not None
        assert worker.pid != old_pid
        assert worker.total_restarts >= 1


# ── (b) nagły restart API w trakcie joba ────────────────────────────────


def test_abrupt_api_restart_marks_interrupted_with_partial_transcript(
    tmp_path: Path,
) -> None:
    """Brak recovery w starym procesie → job running; po starcie interrupted."""
    with _client(tmp_path, "--hang", "--delay-ms", "5") as (
        client,
        _,
        _,
        sqlite_store,
    ):
        session_id = _create_session(client)
        job_id = _submit(client, session_id, "przerwany")
        _wait_status(client, job_id, "running")
        persisted = _wait_event_count(sqlite_store.db_path, job_id, minimum=2)

    # Stary proces nie wykonał interrupt_active — job został w DB jako running.
    rows = _query(
        sqlite_store.db_path, "SELECT status FROM jobs WHERE id = ?", (job_id,)
    )
    assert rows[0]["status"] == "running"
    assert persisted > 0

    # Nowy proces przechodzi normalny startup (recover + interrupt_active).
    with _client(tmp_path, recover=True) as (client, _, _, _):
        interrupted = client.get(
            f"/v1/jobs/{job_id}?include_transcript=true"
        ).json()
        assert interrupted["status"] == "interrupted"
        assert interrupted["error"]["code"] == "interrupted"
        assert 0 < len(interrupted["transcript"]) <= interrupted["events_count"]

        # Serwis przyjmuje nową pracę i kończy ją sukcesem.
        fresh_job = _submit(client, session_id, "po restarcie API")
        assert _wait_status(client, fresh_job, "succeeded")["result_text"] == "ok"


# ── (c) read-only volume ─────────────────────────────────────────────────


def test_readonly_data_dir_ready_503_and_database_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read-only DATA_DIR → /ready 503; po powrocie zapisu DB jest spójna."""
    with _client(tmp_path) as (client, _, _, sqlite_store):
        session_id = _create_session(client)
        job_id = _submit(client, session_id, "przed awarią")
        assert _wait_status(client, job_id, "succeeded")["result_text"] == "ok"

    db_path = sqlite_store.db_path
    _checkpoint_and_remove_wal(db_path)

    try:
        os.chmod(db_path, 0o444)
        os.chmod(tmp_path, 0o555)
        readonly_store = SQLiteStore(tmp_path)

        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            readonly_store.ping()

        # /ready w głównej aplikacji korzysta z tego samego mechanizmu ping().
        monkeypatch.setattr(main_module.store, "ping", readonly_store.ping)
        monkeypatch.setattr(
            main_module,
            "_get_bridge",
            lambda: type(
                "Bridge",
                (),
                {"bridge": type("Inner", (), {"_running": True})()},
            )(),
        )
        monkeypatch.setattr(
            main_module.job_manager,
            "model_health",
            lambda: {
                "reachable": None,
                "last_success_at": None,
                "last_failure_at": None,
            },
        )
        probe = TestClient(main_module.app, raise_server_exceptions=False)
        response = probe.get("/ready")
        assert response.status_code == 503, response.text
        body = response.json()
        assert body["ready"] is False
        assert body["checks"]["db"] is False
        assert any("readonly" in reason for reason in body["reasons"])
    finally:
        os.chmod(tmp_path, 0o755)
        os.chmod(db_path, 0o644)

    # Po przywróceniu zapisu baza jest spójna, a stary job nadal czytelny.
    recovered_store = SQLiteStore(tmp_path)
    assert recovered_store.integrity_check() == "ok"
    recovered_store.ping()

    with _client(tmp_path, recover=True) as (client, _, _, _):
        old = _job(client, job_id)
        assert old["status"] == "succeeded"
        assert old["result_text"] == "ok"

        fresh_job = _submit(client, session_id, "po odzyskaniu miejsca")
        assert _wait_status(client, fresh_job, "succeeded")["result_text"] == "ok"


# ── (d) trzy szybkie restarty bez dubli jobów ────────────────────────────


def test_three_quick_restarts_do_not_duplicate_jobs(tmp_path: Path) -> None:
    """Ten sam Idempotency-Key po 3 restartach wskazuje wciąż jeden job."""
    key = "chaos-restart-key"
    with _client(tmp_path, "--hang") as (client, _, _, sqlite_store):
        session_id = _create_session(client)
        job_id = _submit(client, session_id, "ten sam prompt", key=key)
        _wait_status(client, job_id, "running")

    for _ in range(3):
        with _client(tmp_path, "--hang", recover=True) as (client, _, _, _):
            replay = client.post(
                f"/v1/sessions/{session_id}/prompts",
                json={"message": "ten sam prompt"},
                headers={"Idempotency-Key": key},
            )
            assert replay.status_code == 202, replay.text
            assert replay.json()["job_id"] == job_id
            assert replay.json()["status"] == "interrupted"
            assert _job(client, job_id)["status"] == "interrupted"

    rows = _query(sqlite_store.db_path, "SELECT id, status FROM jobs")
    assert [row["id"] for row in rows] == [job_id]
    assert rows[0]["status"] == "interrupted"

    keys = _query(
        sqlite_store.db_path,
        "SELECT idempotency_key FROM jobs WHERE idempotency_key IS NOT NULL",
    )
    assert [row["idempotency_key"] for row in keys] == [key]

    with _client(tmp_path, recover=True) as (client, _, _, _):
        fresh_job = _submit(client, session_id, "nowy prompt", key="chaos-new-key")
        assert _wait_status(client, fresh_job, "succeeded")["result_text"] == "ok"

    rows = _query(sqlite_store.db_path, "SELECT id FROM jobs")
    assert len(rows) == 2
    assert job_id in {row["id"] for row in rows}
