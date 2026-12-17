"""Izolacja 4 równoległych sesji: osobne workery i transkrypty (Faza 9)."""
from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker

_FAKE_ONE = Path(__file__).with_name("fake_one.py")


@contextmanager
def _client(tmp_path: Path) -> Iterator[tuple[TestClient, JobManager]]:
    """Aplikacja z 4 sesjami i osobnym fake `one` na każdą sesję."""
    registry = SessionRegistry(tmp_path)

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            rpc_command=[
                sys.executable,
                str(_FAKE_ONE),
                "--scenario",
                "happy",
                "--delay-ms",
                "10",
            ],
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        max_running_jobs=8,
        idle_timeout=3600.0,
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
        yield client, manager


def _wait_succeeded(client: TestClient, job_id: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/v1/jobs/{job_id}").json()
        if body["status"] == "succeeded":
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not succeed: {body}")


def test_four_parallel_sessions_do_not_mix_transcripts(tmp_path: Path) -> None:
    """Każda sesja ma własny proces i tylko własne eventy w transkrypcie."""
    with _client(tmp_path) as (client, manager):
        session_ids = []
        for index in range(4):
            response = client.post("/v1/sessions", json={"name": f"parallel-{index}"})
            assert response.status_code == 201, response.text
            session_ids.append(response.json()["session_id"])

        job_ids = []
        for index, session_id in enumerate(session_ids):
            response = client.post(
                f"/v1/sessions/{session_id}/prompts",
                json={"message": f"prompt {index}"},
            )
            assert response.status_code == 202, response.text
            job_ids.append(response.json()["job_id"])

        for job_id in job_ids:
            assert _wait_succeeded(client, job_id)["result_text"] == "ok"

        pids = []
        for session_id in session_ids:
            worker = manager.get_worker(session_id)
            assert worker is not None
            assert worker.pid is not None
            pids.append(worker.pid)
        assert len(set(pids)) == 4, f"sesje współdzielą proces: {pids}"

        for session_id, job_id in zip(session_ids, job_ids):
            full = client.get(
                f"/v1/jobs/{job_id}?include_transcript=true"
            ).json()
            assert full["session_id"] == session_id
            assert full["events_count"] > 0
            request_ids = {
                event["requestId"]
                for event in full["transcript"]
                if event.get("requestId")
            }
            assert request_ids == {job_id}, (
                f"job {job_id} ma eventy innych sesji: {request_ids}"
            )
