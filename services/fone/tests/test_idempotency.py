"""Testy idempotencji promptów (`Idempotency-Key`, Faza 4)."""
from __future__ import annotations

import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_attachments import build_attachments_router
from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.attachments import AttachmentStore
from fone.errors import install_error_handlers
from fone.jobs import Job, JobManager
from fone.sessions import SessionRegistry
from fone.store import SQLiteJobStore, SQLiteStore
from fone.worker import SessionWorker

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _query(db_path: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@contextmanager
def _client(
    tmp_path: Path,
    *extra: str,
    idempotency_ttl: float = 86400.0,
    max_queued_per_session: int = 10,
) -> Iterator[tuple[TestClient, JobManager, SessionRegistry, SQLiteStore]]:
    """Aplikacja testowa z trwałym store, uploadem i idempotencją."""
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    attachment_store = AttachmentStore(tmp_path)
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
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
        event_flush_interval=0.01,
        idempotency_ttl=idempotency_ttl,
        max_queued_per_session=max_queued_per_session,
    )

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_attachments_router(attachment_store, registry))
    app.include_router(
        build_jobs_router(manager, attachment_resolver=attachment_store.resolve)
    )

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
    attachments: list[str] | None = None,
) -> object:
    headers = {"Idempotency-Key": key} if key is not None else {}
    payload: dict = {"message": message}
    if attachments is not None:
        payload["attachments"] = attachments
    return client.post(
        f"/v1/sessions/{session_id}/prompts", json=payload, headers=headers
    )


def _wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def _upload_png(client: TestClient, session_id: str, name: str = "a.png") -> str:
    response = client.post(
        f"/v1/sessions/{session_id}/attachments",
        files=[("files[]", (name, PNG, "image/png"))],
    )
    assert response.status_code == 201, response.text
    return response.json()["attachment_ids"][0]


# ── Powtórzenie żądania ───────────────────────────────────────────────────


def test_repeated_posts_return_same_job_and_single_db_row(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang", "--delay-ms", "20") as (
        client, _, _, sqlite_store
    ):
        sid = _create_session(client)
        responses = [_submit(client, sid, "ten sam prompt", key="key-1") for _ in range(3)]
        assert all(response.status_code == 202 for response in responses)
        job_ids = {response.json()["job_id"] for response in responses}
        assert len(job_ids) == 1
        job_id = job_ids.pop()

        rows = _query(sqlite_store.db_path, "SELECT * FROM jobs")
        assert len(rows) == 1
        assert rows[0]["id"] == job_id
        assert rows[0]["idempotency_key"] == "key-1"

        assert client.post(f"/v1/jobs/{job_id}/abort").status_code == 202
        assert _wait_job(client, job_id)["status"] == "aborted"

        # Powtórzenie po zakończeniu nadal wskazuje ten sam job.
        replay = _submit(client, sid, "ten sam prompt", key="key-1")
        assert replay.status_code == 202
        assert replay.json()["job_id"] == job_id
        assert replay.json()["status"] == "aborted"
        assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 1


def test_replayed_request_does_not_consume_queue_slot(tmp_path: Path) -> None:
    with _client(
        tmp_path, "--hang", "--delay-ms", "20", max_queued_per_session=1
    ) as (client, _, _, _):
        sid = _create_session(client)
        first = _submit(client, sid, "jeden", key="queue-key")
        assert first.status_code == 202

        # Drugi, różny job zajmuje jedyne miejsce w kolejce.
        filler = _submit(client, sid, "inny")
        assert filler.status_code == 202
        assert _submit(client, sid, "trzeci").status_code == 409

        # Replay istniejącego joba działa mimo pełnej kolejki.
        replay = _submit(client, sid, "jeden", key="queue-key")
        assert replay.status_code == 202
        assert replay.json()["job_id"] == first.json()["job_id"]

        assert client.post(f"/v1/jobs/{first.json()['job_id']}/abort").status_code == 202


# ── Konflikty klucza ──────────────────────────────────────────────────────


def test_same_key_with_different_message_returns_422(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        first = _submit(client, sid, "pierwsza treść", key="conflict-key")
        assert first.status_code == 202

        response = _submit(client, sid, "inna treść", key="conflict-key")
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 1
        _wait_job(client, first.json()["job_id"])


def test_same_key_with_different_session_returns_422(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, sqlite_store):
        sid1 = _create_session(client)
        sid2 = _create_session(client)
        first = _submit(client, sid1, "ten sam tekst", key="session-key")
        assert first.status_code == 202

        response = _submit(client, sid2, "ten sam tekst", key="session-key")
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 1
        _wait_job(client, first.json()["job_id"])


def test_same_key_with_different_attachments_returns_422(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        first_attachment = _upload_png(client, sid, "a.png")
        second_attachment = _upload_png(client, sid, "b.png")

        first = _submit(
            client, sid, "z plikiem", key="attachment-key",
            attachments=[first_attachment],
        )
        assert first.status_code == 202

        response = _submit(
            client, sid, "z plikiem", key="attachment-key",
            attachments=[second_attachment],
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 1
        _wait_job(client, first.json()["job_id"])


# ── Retencja i brak klucza ────────────────────────────────────────────────


def test_expired_key_allows_new_job(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        first = _submit(client, sid, "wygasający", key="old-key")
        assert first.status_code == 202
        first_id = first.json()["job_id"]
        _wait_job(client, first_id)

        with sqlite3.connect(sqlite_store.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET created_at = created_at - 90000 WHERE id = ?",
                (first_id,),
            )

        second = _submit(client, sid, "wygasający", key="old-key")
        assert second.status_code == 202
        assert second.json()["job_id"] != first_id
        _wait_job(client, second.json()["job_id"])

        rows = _query(
            sqlite_store.db_path,
            "SELECT id, idempotency_key FROM jobs ORDER BY created_at",
        )
        assert len(rows) == 2
        assert rows[0]["id"] == first_id
        assert rows[0]["idempotency_key"] is None
        assert rows[1]["id"] == second.json()["job_id"]
        assert rows[1]["idempotency_key"] == "old-key"


def test_request_without_key_creates_separate_jobs(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, sqlite_store):
        sid = _create_session(client)
        first = _submit(client, sid, "bez klucza")
        second = _submit(client, sid, "bez klucza")
        assert first.status_code == 202
        assert second.status_code == 202
        assert first.json()["job_id"] != second.json()["job_id"]
        assert len(_query(sqlite_store.db_path, "SELECT id FROM jobs")) == 2
        _wait_job(client, first.json()["job_id"])
        _wait_job(client, second.json()["job_id"])


def test_release_expired_keys_is_idempotent(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    job_store = SQLiteJobStore(sqlite_store, session_provider=registry.get)

    old = Job(session_id=sid, message="old", created_at=10.0, idempotency_key="k-old")
    new = Job(session_id=sid, message="new", created_at=100.0, idempotency_key="k-new")
    job_store.save(old)
    job_store.save(new)

    assert job_store.release_expired_idempotency_keys(50.0) == 1
    assert job_store.release_expired_idempotency_keys(50.0) == 0
    assert job_store.get(old.job_id).idempotency_key is None
    assert job_store.get(new.job_id).idempotency_key == "k-new"


def test_idempotency_key_survives_store_reopen(tmp_path: Path) -> None:
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    sid = registry.create().session_id
    job = Job(session_id=sid, message="trwały klucz", idempotency_key="persisted")

    SQLiteJobStore(sqlite_store, session_provider=registry.get).save(job)

    reopened = SQLiteJobStore(SQLiteStore(tmp_path))
    found = reopened.get_by_idempotency_key("persisted")
    assert found is not None
    assert found.job_id == job.job_id
    assert found.idempotency_key == "persisted"


# ── Walidacja i OpenAPI ───────────────────────────────────────────────────


@pytest.mark.parametrize("key", ["   ", "x" * 256])
def test_invalid_idempotency_key_returns_422(tmp_path: Path, key: str) -> None:
    with _client(tmp_path) as (client, _, _, _):
        sid = _create_session(client)
        response = _submit(client, sid, "walidacja", key=key)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"


def test_openapi_documents_idempotency_header(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _, _):
        operation = client.app.openapi()["paths"][
            "/v1/sessions/{session_id}/prompts"
        ]["post"]
        parameters = {item["name"]: item for item in operation["parameters"]}
        assert parameters["Idempotency-Key"]["in"] == "header"
        assert parameters["Idempotency-Key"]["required"] is False
