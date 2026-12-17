"""Testy endpointów sterowania sesją (Faza 3).

Pokrycie:
- steer/follow-up/abort w trakcie aktywnej tury,
- 404 dla nieznanej sesji, 409 bez żywego workera, 422 walidacji tekstu,
- historia wiadomości (także po eksmisji workera — lazy resume),
- pytania oczekujące na odpowiedź,
- auth i kontrakt OpenAPI.
"""
from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_session_control import build_session_control_router
from fone.api_sessions import build_sessions_router
from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry, SessionState
from fone.worker import SessionWorker, WorkerState


@contextmanager
def _client(
    tmp_path: Path,
    *extra: str,
    keys: list[str] | None = None,
    idle_timeout: float = 900.0,
    evictor_interval: float = 30.0,
) -> Iterator[tuple[TestClient, JobManager, SessionRegistry]]:
    """Aplikacja testowa: sesje + joby + sterowanie na fake `one`."""
    registry = SessionRegistry(tmp_path)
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
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        idle_timeout=idle_timeout,
        evictor_interval=evictor_interval,
    )

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(
        build_jobs_router(manager)
    )
    app.include_router(
        build_session_control_router(
            registry,
            get_worker=manager.get_worker,
            get_or_create_worker=manager.get_or_create_worker,
        )
    )
    if keys is not None:
        install_auth(app, keys_provider=lambda: keys)

    with TestClient(app) as client:
        yield client, manager, registry


def _create_session(client: TestClient, headers: dict | None = None) -> str:
    response = client.post("/v1/sessions", headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _submit(client: TestClient, session_id: str, message: str = "start") -> dict:
    response = client.post(
        f"/v1/sessions/{session_id}/prompts", json={"message": message}
    )
    assert response.status_code == 202, response.text
    return response.json()


def _wait_job(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def _wait_worker(
    manager: JobManager, session_id: str, timeout: float = 3.0
) -> SessionWorker:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        worker = manager.get_worker(session_id)
        if worker is not None:
            return worker
        time.sleep(0.01)
    raise AssertionError("worker did not appear")


def _wait_worker_state(
    worker: SessionWorker, expected: WorkerState, timeout: float = 3.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if worker.state == expected:
            return
        time.sleep(0.01)
    raise AssertionError(f"worker state {worker.state} != {expected}")


def _wait_registry_state(
    registry: SessionRegistry, session_id: str, expected: SessionState, timeout: float = 3.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = registry.get(session_id)
        if info is not None and info.state == expected:
            return
        time.sleep(0.01)
    raise AssertionError("registry state did not reach expected value")


# ── Sterowanie w trakcie tury ─────────────────────────────────────────────


def test_steer_is_accepted_during_turn(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang") as (client, manager, _):
        sid = _create_session(client)
        job = _submit(client, sid)
        _wait_worker(manager, sid)

        response = client.post(
            f"/v1/sessions/{sid}/steer", json={"message": "skup się na testach"}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {
            "session_id": sid,
            "command": "steer",
            "accepted": True,
        }

        assert client.post(f"/v1/sessions/{sid}/abort").status_code == 200
        assert _wait_job(client, job["job_id"])["status"] == "aborted"


def test_steer_starts_stopped_worker(tmp_path: Path) -> None:
    """Sterowanie musi zadziałać, gdy worker istnieje, ale proces nie wstał."""
    with _client(tmp_path) as (client, manager, _):
        sid = _create_session(client)
        worker = manager.get_or_create_worker(sid)
        assert worker.state == WorkerState.STOPPED

        response = client.post(
            f"/v1/sessions/{sid}/steer", json={"message": "start"}
        )
        assert response.status_code == 200, response.text
        assert worker.state == WorkerState.READY


def test_follow_up_is_accepted_during_turn(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang") as (client, manager, _):
        sid = _create_session(client)
        job = _submit(client, sid)
        _wait_worker(manager, sid)

        response = client.post(
            f"/v1/sessions/{sid}/follow-up", json={"message": "a potem podsumuj"}
        )
        assert response.status_code == 200, response.text
        assert response.json()["command"] == "follow_up"
        assert response.json()["accepted"] is True

        assert client.post(f"/v1/sessions/{sid}/abort").status_code == 200
        assert _wait_job(client, job["job_id"])["status"] == "aborted"


def test_session_abort_marks_running_job_aborted(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang") as (client, manager, _):
        sid = _create_session(client)
        job = _submit(client, sid)
        _wait_worker(manager, sid)

        response = client.post(f"/v1/sessions/{sid}/abort")
        assert response.status_code == 200, response.text
        assert response.json()["command"] == "abort"

        finished = _wait_job(client, job["job_id"])
        assert finished["status"] == "aborted"


# ── Błędy: brak sesji / brak workera / walidacja ──────────────────────────


@pytest.mark.parametrize("action", ["steer", "follow-up", "abort"])
def test_control_unknown_session_returns_404(tmp_path: Path, action: str) -> None:
    with _client(tmp_path) as (client, _, _):
        url = f"/v1/sessions/{'a' * 32}/{action}"
        response = client.post(url, json={"message": "x"} if action != "abort" else None)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


@pytest.mark.parametrize("action", ["steer", "follow-up", "abort"])
def test_control_without_worker_returns_409(tmp_path: Path, action: str) -> None:
    with _client(tmp_path) as (client, manager, _):
        sid = _create_session(client)
        url = f"/v1/sessions/{sid}/{action}"
        response = client.post(url, json={"message": "x"} if action != "abort" else None)
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "conflict"
        # 409 nie może powodować spawnu procesu.
        assert manager.get_worker(sid) is None


def test_steer_whitespace_message_returns_422(tmp_path: Path) -> None:
    with _client(tmp_path, "--hang") as (client, manager, _):
        sid = _create_session(client)
        job = _submit(client, sid)
        _wait_worker(manager, sid)

        response = client.post(
            f"/v1/sessions/{sid}/steer", json={"message": "   "}
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"

        assert client.post(f"/v1/sessions/{sid}/abort").status_code == 200
        assert _wait_job(client, job["job_id"])["status"] == "aborted"


def test_steer_too_long_message_returns_422(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        sid = _create_session(client)
        response = client.post(
            f"/v1/sessions/{sid}/steer", json={"message": "x" * 32769}
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"


# ── Historia wiadomości ───────────────────────────────────────────────────


def test_messages_returns_history_after_job(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        sid = _create_session(client)
        job = _submit(client, sid, "co słychać?")
        assert _wait_job(client, job["job_id"])["status"] == "succeeded"

        response = client.get(f"/v1/sessions/{sid}/messages")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["session_id"] == sid
        roles = [item["role"] for item in body["messages"]]
        assert roles == ["user", "assistant"]
        assert body["messages"][0]["message"] == "co słychać?"


def test_messages_empty_for_new_session_does_not_spawn_worker(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, manager, _):
        sid = _create_session(client)
        response = client.get(f"/v1/sessions/{sid}/messages")
        assert response.status_code == 200
        assert response.json() == {"session_id": sid, "messages": []}
        assert manager.get_worker(sid) is None


def test_messages_unknown_session_returns_404(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        response = client.get(f"/v1/sessions/{'b' * 32}/messages")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


def test_messages_resume_history_after_eviction(tmp_path: Path) -> None:
    with _client(
        tmp_path, idle_timeout=0.01, evictor_interval=0.02
    ) as (client, manager, registry):
        sid = _create_session(client)
        job = _submit(client, sid, "zapamiętaj mnie")
        assert _wait_job(client, job["job_id"])["status"] == "succeeded"

        worker = manager.get_worker(sid)
        assert worker is not None
        _wait_worker_state(worker, WorkerState.STOPPED)
        _wait_registry_state(registry, sid, SessionState.EVICTED)

        response = client.get(f"/v1/sessions/{sid}/messages")
        assert response.status_code == 200, response.text
        messages = response.json()["messages"]
        assert [item["role"] for item in messages] == ["user", "assistant"]
        assert messages[0]["message"] == "zapamiętaj mnie"
        # Historia wymusiła lazy restart procesu z `--session`.
        assert manager.get_worker(sid).state == WorkerState.READY


# ── Pytania oczekujące ────────────────────────────────────────────────────


def test_pending_questions_empty_without_worker(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, manager, _):
        sid = _create_session(client)
        response = client.get(f"/v1/sessions/{sid}/pending-questions")
        assert response.status_code == 200
        assert response.json() == {"session_id": sid, "questions": []}
        assert manager.get_worker(sid) is None


def test_pending_questions_returns_live_question(tmp_path: Path) -> None:
    with _client(tmp_path, "--pending-question", "Co dalej?") as (client, _, _):
        sid = _create_session(client)
        job = _submit(client, sid)
        assert _wait_job(client, job["job_id"])["status"] == "awaiting_input"

        response = client.get(f"/v1/sessions/{sid}/pending-questions")
        assert response.status_code == 200, response.text
        questions = response.json()["questions"]
        assert questions == [{"questionId": "q1", "question": "Co dalej?"}]


def test_pending_questions_unknown_session_returns_404(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        response = client.get(f"/v1/sessions/{'c' * 32}/pending-questions")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


# ── Auth i OpenAPI ────────────────────────────────────────────────────────


def test_control_endpoints_require_auth(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer k1"}
    with _client(tmp_path, keys=["k1"]) as (client, _, _):
        sid = _create_session(client, headers=headers)

        assert client.post(f"/v1/sessions/{sid}/steer", json={"message": "x"}).status_code == 401
        assert client.post(f"/v1/sessions/{sid}/follow-up", json={"message": "x"}).status_code == 401
        assert client.post(f"/v1/sessions/{sid}/abort").status_code == 401
        assert client.get(f"/v1/sessions/{sid}/messages").status_code == 401
        assert client.get(f"/v1/sessions/{sid}/pending-questions").status_code == 401

        # Z kluczem: brak workera → 409 (nie 401).
        response = client.post(
            f"/v1/sessions/{sid}/steer", json={"message": "x"}, headers=headers
        )
        assert response.status_code == 409


def test_openapi_contains_session_control_endpoints(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _, _):
        paths = client.app.openapi()["paths"]
        assert "/v1/sessions/{session_id}/steer" in paths
        assert "/v1/sessions/{session_id}/follow-up" in paths
        assert "/v1/sessions/{session_id}/abort" in paths
        assert "/v1/sessions/{session_id}/messages" in paths
        assert "/v1/sessions/{session_id}/pending-questions" in paths
