"""Testy legacy shimu ``POST /prompt`` (sesja default, synchroniczny wynik)."""
from __future__ import annotations

import sys
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_legacy import DEFAULT_SESSION_NAME, build_legacy_prompt_router
from fone.api_sessions import build_sessions_router
from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager, JobStatus
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker


@contextmanager
def _client(
    tmp_path: Path,
    *extra: str,
    wait_timeout: float = 2.0,
    max_sessions: int = 8,
    max_queued: int = 10,
    keys: list[str] | None = None,
):
    """Aplikacja testowa: sesje + legacy /prompt na fake `one`."""
    registry = SessionRegistry(tmp_path, max_sessions=max_sessions)
    fake = Path(__file__).with_name("fake_one.py")

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            rpc_command=[sys.executable, str(fake), "--scenario", "happy", *extra],
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        max_queued_per_session=max_queued,
    )

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(
        build_legacy_prompt_router(manager, registry, wait_timeout=wait_timeout)
    )
    if keys is not None:
        install_auth(app, keys_provider=lambda: keys)

    with TestClient(app) as client:
        yield client, manager, registry


def _wait_terminal(manager: JobManager, job_id: str, timeout: float = 3.0) -> JobStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job is not None and job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
            return job.status
        time.sleep(0.02)
    raise AssertionError("job did not reach terminal state")


def test_prompt_returns_legacy_shape_with_events(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        response = client.post("/prompt", json={"message": "hi"})
        assert response.status_code == 200

        body = response.json()
        assert body["success"] is True
        assert body["error"] is None
        assert isinstance(body["events"], list) and body["events"]
        assert all(isinstance(event, dict) for event in body["events"])
        assert body["data"]["status"] == "completed"
        assert body["data"]["job_status"] == "succeeded"
        assert body["data"]["result_text"] == "ok"
        assert body["data"]["event_count"] == len(body["events"])
        assert body["data"]["id"] == body["data"]["job_id"]


def test_openapi_marks_prompt_deprecated(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        schema = client.app.openapi()
        assert schema["paths"]["/prompt"]["post"]["deprecated"] is True


def test_default_session_is_created_and_reused(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        first = client.post("/prompt", json={"message": "one"}).json()
        second = client.post("/prompt", json={"message": "two"}).json()

        sessions = client.get("/v1/sessions").json()["sessions"]
        assert len(sessions) == 1
        assert sessions[0]["name"] == DEFAULT_SESSION_NAME
        assert first["data"]["session_id"] == second["data"]["session_id"]
        assert first["data"]["session_id"] == sessions[0]["session_id"]


def test_default_session_is_recreated_after_delete(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        first = client.post("/prompt", json={"message": "one"}).json()
        session_id = first["data"]["session_id"]
        assert client.delete(f"/v1/sessions/{session_id}").status_code == 204

        second = client.post("/prompt", json={"message": "two"})
        assert second.status_code == 200
        assert second.json()["success"] is True
        assert second.json()["data"]["session_id"] != session_id


def test_client_supplied_id_is_echoed(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        body = client.post(
            "/prompt", json={"message": "hi", "id": "custom-request-1"}
        ).json()
        assert body["data"]["id"] == "custom-request-1"
        assert body["data"]["job_id"] != "custom-request-1"


def test_failed_prompt_returns_success_false(tmp_path: Path) -> None:
    with _client(tmp_path, "--scenario", "error") as (client, _, _):
        response = client.post("/prompt", json={"message": "hi"})
        assert response.status_code == 200

        body = response.json()
        assert body["success"] is False
        assert body["data"]["status"] == "failed"
        assert body["error"] is not None
        assert "Model call failed" in body["error"]


def test_awaiting_input_is_reported_as_success(tmp_path: Path) -> None:
    with _client(tmp_path, "--pending-question", "Co dalej?") as (client, _, _):
        body = client.post("/prompt", json={"message": "hi"}).json()
        assert body["success"] is True
        assert body["data"]["status"] == "completed"
        assert body["data"]["job_status"] == "awaiting_input"
        assert body["data"]["question"] == "Co dalej?"


def test_timeout_returns_504_and_aborts_job(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang", wait_timeout=0.3) as (client, manager, _):
        response = client.post("/prompt", json={"message": "slow"})
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "timeout"

        jobs = manager.list_jobs()
        assert len(jobs) == 1
        assert _wait_terminal(manager, jobs[0].job_id) == JobStatus.ABORTED

        # Worker po aborcie wraca do użycia (fake nie wisi już po abortcie).
        second = client.post("/prompt", json={"message": "again"})
        assert second.status_code == 200
        assert second.json()["success"] is True


def test_queue_full_returns_409(tmp_path: Path) -> None:
    with _client(tmp_path, max_queued=0) as (client, _, _):
        response = client.post("/prompt", json={"message": "hi"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "queue_full"


def test_session_limit_returns_409(tmp_path: Path) -> None:
    with _client(tmp_path, max_sessions=1) as (client, _, _):
        created = client.post("/v1/sessions", json={"name": "user"})
        assert created.status_code == 201

        response = client.post("/prompt", json={"message": "hi"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "session_limit"


def test_prompt_requires_auth(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer k1"}
    with _client(tmp_path, keys=["k1"]) as (client, _, _):
        assert client.post("/prompt", json={"message": "hi"}).status_code == 401
        response = client.post("/prompt", json={"message": "hi"}, headers=headers)
        assert response.status_code == 200
        assert response.json()["success"] is True
