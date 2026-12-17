"""Podstawowe testy kontraktu HTTP jobów promptów."""
from __future__ import annotations

import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker


def _client(tmp_path: Path, *extra: str, max_queued_per_session: int = 10,
            max_running_jobs: int = 8, keys: list[str] | None = None) -> TestClient:
    registry = SessionRegistry(tmp_path)
    fake = Path(__file__).with_name("fake_one.py")

    def factory(info):
        return SessionWorker(info.session_id, info.cwd, tmp_path / "one-home",
                             rpc_command=[sys.executable, str(fake), "--scenario", "happy", *extra])

    manager = JobManager(registry, InMemoryJobStore(), one_home_dir=tmp_path / "one-home",
                          worker_factory=factory,
                          max_queued_per_session=max_queued_per_session,
                          max_running_jobs=max_running_jobs)

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_jobs_router(manager))
    if keys is not None:
        install_auth(app, keys_provider=lambda: keys)
    return TestClient(app)


def _wait(client: TestClient, job_id: str) -> dict:
    for _ in range(150):
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def _assistant_texts(transcript: list[dict]) -> list[str]:
    """Wyciągnij teksty asystenta z ``message_end`` w transkrypcie."""
    texts: list[str] = []
    for event in transcript:
        if event.get("type") != "message_end":
            continue
        message = event.get("message") or {}
        if message.get("role") != "assistant":
            continue
        content = message.get("content")
        if isinstance(content, list):
            text = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        else:
            text = str(content or "")
        if text:
            texts.append(text)
    return texts


def _wait_for_status(client: TestClient, job_id: str, status: str, *, observations: int = 1) -> dict:
    seen = 0
    for _ in range(150):
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] == status:
            seen += 1
            if seen >= observations:
                return data
        else:
            seen = 0
        time.sleep(0.02)
    raise AssertionError(f"job did not reach {status}")


def test_submit_and_poll_happy(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "hello"})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        result = _wait(client, job_id)
        assert result["status"] == "succeeded"
        assert result["result_text"] == "ok"
        assert result["events_count"] > 0

        full = client.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        texts = _assistant_texts(full["transcript"])
        assert texts, full["transcript"]
        assert result["result_text"] == texts[-1]


def test_submit_returns_202_fast(tmp_path: Path) -> None:
    with _client(tmp_path, "--delay-ms", "30") as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        started = time.monotonic()
        response = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "hello"})
        elapsed = time.monotonic() - started
        assert response.status_code == 202
        assert elapsed < 0.3
        assert response.json()["status"] == "queued"
        assert _wait(client, response.json()["job_id"])["status"] == "succeeded"


def test_queue_full_returns_409(tmp_path: Path) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release), max_queued_per_session=1) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "one"}).json()["job_id"]
        _wait_for_status(client, first, "running")
        assert client.post(f"/v1/sessions/{sid}/prompts", json={"message": "two"}).status_code == 202
        response = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "three"})
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "queue_full"
        release.touch()
        assert _wait(client, first)["status"] == "succeeded"


def test_abort_running_then_reuse_worker(tmp_path: Path) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release)) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "one"}).json()["job_id"]
        _wait_for_status(client, first, "running", observations=10)
        assert client.post(f"/v1/jobs/{first}/abort").status_code == 202
        assert _wait(client, first)["status"] == "aborted"
        second = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "two"}).json()["job_id"]
        assert _wait(client, second)["status"] == "succeeded"


def test_abort_queued_job_is_skipped(tmp_path: Path) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release), max_queued_per_session=5) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "one"}).json()["job_id"]
        _wait_for_status(client, first, "running")
        second = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "two"}).json()["job_id"]
        _wait_for_status(client, second, "queued")
        assert client.post(f"/v1/jobs/{second}/abort").status_code == 202
        assert _wait(client, second)["status"] == "aborted"
        release.touch()
        assert _wait(client, first)["status"] == "succeeded"
        time.sleep(0.2)
        data = client.get(f"/v1/jobs/{second}").json()
        assert data["status"] == "aborted"
        assert data["events_count"] == 0
        third = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "three"}).json()["job_id"]
        assert _wait(client, third)["status"] == "succeeded"


def test_global_running_cap(tmp_path: Path) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release), max_running_jobs=1) as client:
        first_session = client.post("/v1/sessions").json()["session_id"]
        second_session = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{first_session}/prompts", json={"message": "one"}).json()["job_id"]
        _wait_for_status(client, first, "running")
        second = client.post(f"/v1/sessions/{second_session}/prompts", json={"message": "two"}).json()["job_id"]
        _wait_for_status(client, second, "queued")
        release.touch()
        assert _wait(client, first)["status"] == "succeeded"
        assert _wait(client, second)["status"] == "succeeded"


def test_jobs_require_auth(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer k1"}
    with _client(tmp_path, keys=["k1"]) as client:
        assert client.get("/v1/jobs").status_code == 401
        assert client.post("/v1/sessions/missing/prompts", json={"message": "x"}).status_code == 401
        sid = client.post("/v1/sessions", headers=headers).json()["session_id"]
        assert client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}, headers=headers).status_code == 202


def test_abort_while_waiting_for_global_slot(tmp_path: Path) -> None:
    release = tmp_path / "release"
    with _client(tmp_path, "--hang", "--hang-until", str(release), max_running_jobs=1) as client:
        first_session = client.post("/v1/sessions").json()["session_id"]
        second_session = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{first_session}/prompts", json={"message": "one"}).json()["job_id"]
        _wait_for_status(client, first, "running")
        second = client.post(f"/v1/sessions/{second_session}/prompts", json={"message": "two"}).json()["job_id"]
        _wait_for_status(client, second, "queued")
        assert client.post(f"/v1/jobs/{second}/abort").status_code == 202
        release.touch()
        assert _wait(client, first)["status"] == "succeeded"
        assert _wait(client, second)["status"] == "aborted"


def test_transcript_is_opt_in(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        job_id = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}).json()["job_id"]
        _wait(client, job_id)
        assert "transcript" not in client.get(f"/v1/jobs/{job_id}").json()
        full = client.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        assert isinstance(full["transcript"], list)
        assert full["events_count"] == len(full["transcript"])


def test_unknown_job_is_not_found(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.get("/v1/jobs/missing")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


def test_unknown_session_is_not_found(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = client.post("/v1/sessions/" + "a" * 32 + "/prompts", json={"message": "x"})
        assert response.status_code == 404


def test_invalid_session_id_is_validation_error(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/v1/jobs?session_id=bad").status_code == 422


def test_invalid_status_is_validation_error(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        assert client.get("/v1/jobs?status=bad").status_code == 422


def test_awaiting_input(tmp_path: Path) -> None:
    with _client(tmp_path, "--pending-question", "Co dalej?") as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        job_id = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}).json()["job_id"]
        result = _wait(client, job_id)
        assert result["status"] == "awaiting_input"
        assert result["question"] == "Co dalej?"


def test_deleted_session_rejects_prompt(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        assert client.delete(f"/v1/sessions/{sid}").status_code == 204
        assert client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}).status_code == 404


def test_terminal_job_cannot_be_aborted(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        job_id = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}).json()["job_id"]
        _wait(client, job_id)
        assert client.post(f"/v1/jobs/{job_id}/abort").status_code == 409


def test_list_filters_by_session(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        one = client.post("/v1/sessions").json()["session_id"]
        two = client.post("/v1/sessions").json()["session_id"]
        first = client.post(f"/v1/sessions/{one}/prompts", json={"message": "one"}).json()["job_id"]
        second = client.post(f"/v1/sessions/{two}/prompts", json={"message": "two"}).json()["job_id"]
        _wait(client, first)
        _wait(client, second)
        jobs = client.get(f"/v1/jobs?session_id={one}").json()["jobs"]
        assert [item["job_id"] for item in jobs] == [first]


def test_list_limit(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        a = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "a"}).json()["job_id"]
        b = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "b"}).json()["job_id"]
        _wait(client, a)
        _wait(client, b)
        assert len(client.get("/v1/jobs?limit=1").json()["jobs"]) == 1


def test_attachment_limit_is_validated(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x", "attachments": ["a"] * 5})
        assert response.status_code == 422


def test_empty_message_is_validated(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        assert client.post(f"/v1/sessions/{sid}/prompts", json={"message": ""}).status_code == 422


def test_worker_session_path_is_synced(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        job_id = client.post(f"/v1/sessions/{sid}/prompts", json={"message": "x"}).json()["job_id"]
        _wait(client, job_id)
        assert client.get(f"/v1/sessions/{sid}").json()["session_path"]
