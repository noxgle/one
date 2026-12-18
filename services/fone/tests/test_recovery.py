"""Testy recovery przy starcie: sesje z DB, przerwane joby, metryka (Faza 4)."""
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

from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.errors import install_error_handlers
from fone.jobs import Job, JobManager
from fone.ratelimit import RateLimiter, build_metrics_router
from fone.sessions import SessionInfo, SessionRegistry, SessionState
from fone.store import SQLiteJobStore, SQLiteSessionStore, SQLiteStore
from fone.worker import SessionWorker

FAKE_ONE = Path(__file__).with_name("fake_one.py")


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    """Wykonaj zapytanie read-only na pliku DB."""
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _fake_process_count() -> int:
    """Liczba żywych procesów fake `one` (nasłuch po cmdline).

    Licznik czyta `/proc/*/cmdline`, czyli jest mierzalny tylko na Linuksie.
    Testy, które go używają, mają `@pytest.mark.skipif` poniżej: bez tej adnotacji
    `FileNotFoundError` byłby jedynym wynikiem na macOS, a podmiana na zwracanie 0
    udawałoby sukces.
    """
    count = 0
    needle = str(FAKE_ONE)
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes().decode(
                "utf-8", "replace"
            )
        except OSError:
            continue
        if needle in cmdline:
            count += 1
    return count


def _wait_process_count(expected: int, timeout: float = 3.0) -> int:
    """Czekaj na oczekiwaną liczbę procesów fake `one`."""
    deadline = time.monotonic() + timeout
    while True:
        count = _fake_process_count()
        if count == expected or time.monotonic() > deadline:
            return count
        time.sleep(0.02)


@contextmanager
def _client(
    tmp_path: Path,
    *,
    recover: bool,
) -> Iterator[tuple[TestClient, JobManager, SessionRegistry, SQLiteStore]]:
    """Aplikacja testowa z trwałym rejestrem sesji i magazynem jobów.

    ``recover=True`` odwzorowuje startup produkcyjny: sesje są oznaczane
    jako ``EVICTED``, a aktywne joby jako ``interrupted`` przed startem
    managera (żaden proces `one` nie jest wtedy uruchamiany).
    """
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    session_store = SQLiteSessionStore(sqlite_store)
    registry = SessionRegistry(
        tmp_path, max_sessions=8, store=session_store
    )
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        flush_every=1,
        flush_interval=0.01,
    )

    def factory(info: SessionInfo) -> SessionWorker:
        hang = (info.name or "").startswith("hang")
        args = ["--hang", "--delay-ms", "5"] if hang else ["--scenario", "happy"]
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            resume_session_path=info.session_path,
            rpc_command=[sys.executable, str(FAKE_ONE), *args],
            max_restarts=1,
            restart_base_delay=0.01,
            restart_max_delay=0.05,
        )

    manager = JobManager(
        registry,
        job_store,
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        event_flush_interval=0.01,
        max_running_jobs=4,
    )

    @asynccontextmanager
    async def lifespan(app):
        sqlite_store.migrate()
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


def _create_session(client: TestClient, name: str | None = None) -> str:
    payload = {"name": name} if name is not None else None
    response = client.post("/v1/sessions", json=payload)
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
    client: TestClient, job_id: str, expected: str, timeout: float = 5.0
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


def _wait_session_paths(
    db_path: Path, session_ids: list[str], timeout: float = 5.0
) -> None:
    """Czekaj, aż wszystkie sesje mają zapisany ``session_path``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = _query(
            db_path, "SELECT id, session_path FROM sessions"
        )
        paths = {row["id"]: row["session_path"] for row in rows}
        if all(paths.get(session_id) for session_id in session_ids):
            return
        time.sleep(0.01)
    raise AssertionError(f"sessions without session_path: {session_ids}")


# ── Magazyn sesji ─────────────────────────────────────────────────────────


#: Procesowy licznik tego pliku wymaga `/proc` (Linux). Pozostałe testy pliku
#: nie zależą od platformy i biegają wszędzie, gdzie biega suicie FONE.
_REQUIRES_PROC = pytest.mark.skipif(
    sys.platform != "linux",
    reason="process counting reads /proc/*/cmdline (Linux only); no portable equivalent here",
)


def test_session_store_roundtrip_and_recover(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    store = SQLiteSessionStore(sqlite_store)
    info = SessionInfo(
        session_id="a" * 32,
        name="trwała",
        cwd=tmp_path / "workspaces" / ("a" * 32),
        session_path=str(tmp_path / "sessions" / "a.jsonl"),
        created_at=10.0,
        last_used_at=20.0,
        state=SessionState.RUNNING,
    )

    store.save(info)
    reopened = SQLiteSessionStore(SQLiteStore(tmp_path))
    loaded = reopened.get(info.session_id)
    assert loaded is not None
    assert loaded.name == "trwała"
    assert loaded.cwd == info.cwd
    assert loaded.session_path == info.session_path
    assert loaded.state == SessionState.RUNNING

    assert reopened.recover() == 1
    restored = reopened.get(info.session_id)
    assert restored is not None
    assert restored.state == SessionState.EVICTED
    # `recover()` jest idempotentne — nadal raportuje wszystkie sesje.
    assert reopened.recover() == 1

    assert [item.session_id for item in reopened.list()] == [info.session_id]
    assert reopened.delete(info.session_id) is True
    assert reopened.delete(info.session_id) is False
    assert reopened.get(info.session_id) is None


def test_session_delete_cascades_jobs_and_events(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    session_store = SQLiteSessionStore(sqlite_store)
    registry = SessionRegistry(tmp_path, store=session_store)
    info = registry.create("do usunięcia")
    job_store = SQLiteJobStore(sqlite_store, session_provider=registry.get)

    job = Job(session_id=info.session_id, message="historia")
    job_store.save(job)
    job_store.append_events(job.job_id, [{"type": "agent_start"}])
    job_store.flush_events(job.job_id)

    assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 1
    assert len(_query(sqlite_store.db_path, "SELECT job_id FROM job_events")) == 1

    assert registry.remove(info.session_id) is True
    assert registry.get(info.session_id) is None
    assert _query(sqlite_store.db_path, "SELECT id FROM jobs") == []
    assert _query(sqlite_store.db_path, "SELECT job_id FROM job_events") == []


# ── Recovery po restarcie ─────────────────────────────────────────────────


@_REQUIRES_PROC
def test_restart_interrupts_hung_jobs_and_evicts_sessions(tmp_path: Path) -> None:
    with _client(tmp_path, recover=False) as (client, _, _, sqlite_store):
        first_session = _create_session(client, "hang-1")
        second_session = _create_session(client, "hang-2")
        first_job = _submit(client, first_session, "pierwszy")
        second_job = _submit(client, second_session, "drugi")
        _wait_status(client, first_job, "running")
        _wait_status(client, second_job, "running")
        _wait_session_paths(
            sqlite_store.db_path, [first_session, second_session]
        )

    assert _wait_process_count(0) == 0

    rows = _query(
        sqlite_store.db_path,
        "SELECT id, state, session_path FROM sessions ORDER BY created_at",
    )
    assert {row["id"] for row in rows} == {first_session, second_session}
    assert all(row["session_path"] for row in rows)

    started = time.monotonic()
    with _client(tmp_path, recover=True) as (client, _, registry, _):
        startup_elapsed = time.monotonic() - started
        assert startup_elapsed < 5.0, f"startup took {startup_elapsed:.2f}s"

        sessions = {
            item["session_id"]: item
            for item in client.get("/v1/sessions").json()["sessions"]
        }
        for session_id in (first_session, second_session):
            assert sessions[session_id]["state"] == "evicted"
            assert sessions[session_id]["session_path"]
            assert registry.get(session_id).state == SessionState.EVICTED

        for job_id in (first_job, second_job):
            data = _job(client, job_id)
            assert data["status"] == "interrupted"
            assert data["error"]["code"] == "interrupted"

        # Recovery nie uruchamia procesów `one` — dopiero pierwsze żądanie.
        assert _fake_process_count() == 0

        # Nowe żądanie po restarcie jest przyjmowane bez oczekiwania na recovery.
        request_started = time.monotonic()
        fresh_session = _create_session(client, "fresh")
        fresh_job = _submit(client, fresh_session, "po restarcie")
        assert time.monotonic() - request_started < 5.0
        assert _wait_status(client, fresh_job, "succeeded")["result_text"] == "ok"


def test_idempotent_replay_after_restart(tmp_path: Path) -> None:
    key = "recovery-key"
    with _client(tmp_path, recover=False) as (client, _, _, _):
        session_id = _create_session(client, "hang-replay")
        job_id = _submit(client, session_id, "ten sam prompt", key=key)
        _wait_status(client, job_id, "running")

    with _client(tmp_path, recover=True) as (client, _, _, sqlite_store):
        replay = client.post(
            f"/v1/sessions/{session_id}/prompts",
            json={"message": "ten sam prompt"},
            headers={"Idempotency-Key": key},
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["job_id"] == job_id
        assert replay.json()["status"] == "interrupted"
        assert _job(client, job_id)["status"] == "interrupted"

    rows = _query(sqlite_store.db_path, "SELECT id FROM jobs")
    assert [row["id"] for row in rows] == [job_id]


# ── Metryka recovery ──────────────────────────────────────────────────────


def test_metrics_include_recovered_jobs_total() -> None:
    limiter = RateLimiter(prompt_limit=10, default_limit=100)
    app = FastAPI()
    app.include_router(
        build_metrics_router(
            limiter,
            extra_metrics=lambda: [
                "# HELP fone_recovered_jobs_total Liczba odzyskanych jobów.",
                "# TYPE fone_recovered_jobs_total counter",
                "fone_recovered_jobs_total 2",
            ],
        )
    )

    with TestClient(app) as client:
        response = client.get("/metrics")

    assert response.status_code == 200
    assert "fone_recovered_jobs_total 2" in response.text
    assert "fone_rate_limit_allowed_total" in response.text
