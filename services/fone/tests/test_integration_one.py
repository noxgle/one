"""Integracja z realnym `one` (opt-in): API v1 na żywym modelu.

Uruchomienie:
    venv/bin/python -m pytest tests/test_integration_one.py -q -m integration

Plik jest pomijany w całości, gdy brak `one`, brak
``~/.config/one/models.json`` lub żaden backend llama.cpp nie jest osiągalny.
Scenariusze używają taniego, deterministycznego promptu („odpowiedz jednym
slowem: ok”), żeby nie generować dużych transkryptów.
"""
from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_attachments import build_attachments_router
from fone.api_jobs import build_jobs_router
from fone.api_session_control import build_session_control_router
from fone.api_sessions import build_sessions_router
from fone.attachments import AttachmentStore
from fone.errors import install_error_handlers
from fone.jobs import JobManager
from fone.sessions import SessionRegistry
from fone.store import SQLiteJobStore, SQLiteStore
from fone.worker import SessionWorker, WorkerState
from tests.integration_support import (
    PROMPT_TIMEOUT,
    REAL_ONE,
    prepare_home,
    skip_unless_available,
)

pytestmark = pytest.mark.integration

#: Minimalny, poprawny nagłówek PNG (wystarcza walidacji uploadu).
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture(scope="module", autouse=True)
def _require_model() -> None:
    """Pomiń cały moduł, gdy środowisko nie ma realnego modelu."""
    skip_unless_available()


@contextmanager
def _client(
    tmp_path: Path,
    *,
    idle_timeout: float = 900.0,
    evictor_interval: float = 30.0,
) -> Iterator[tuple[TestClient, JobManager]]:
    """Aplikacja API v1 z realnym `one` i trwałym store."""
    assert REAL_ONE is not None
    sqlite_store = SQLiteStore(tmp_path)
    sqlite_store.migrate()
    registry = SessionRegistry(tmp_path)
    attachment_store = AttachmentStore(tmp_path)
    job_store = SQLiteJobStore(
        sqlite_store,
        session_provider=registry.get,
        flush_every=1,
        flush_interval=0.01,
    )
    home = prepare_home(tmp_path)

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            home,
            resume_session_path=info.session_path,
            rpc_command=[REAL_ONE, "--mode", "rpc"],
            command_timeout=PROMPT_TIMEOUT,
            accept_timeout=30.0,
            text_fetch_timeout=30.0,
            max_restarts=1,
            restart_base_delay=0.1,
            restart_max_delay=0.2,
        )

    manager = JobManager(
        registry,
        job_store,
        one_home_dir=home,
        worker_factory=factory,
        command_timeout=PROMPT_TIMEOUT,
        accept_timeout=30.0,
        text_fetch_timeout=30.0,
        job_wallclock_max=PROMPT_TIMEOUT + 120.0,
        idle_timeout=idle_timeout,
        evictor_interval=evictor_interval,
        event_flush_interval=0.01,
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
    app.include_router(
        build_session_control_router(
            registry,
            get_worker=manager.get_worker,
            get_or_create_worker=manager.get_or_create_worker,
        )
    )

    with TestClient(app) as client:
        yield client, manager


def _create_session(client: TestClient) -> str:
    response = client.post("/v1/sessions")
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _submit(
    client: TestClient,
    session_id: str,
    message: str,
    *,
    attachments: list[str] | None = None,
) -> str:
    payload: dict = {"message": message}
    if attachments is not None:
        payload["attachments"] = attachments
    response = client.post(f"/v1/sessions/{session_id}/prompts", json=payload)
    assert response.status_code == 202, response.text
    return response.json()["job_id"]


def _job(client: TestClient, job_id: str) -> dict:
    response = client.get(f"/v1/jobs/{job_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _wait_terminal(
    client: TestClient,
    job_id: str,
    *,
    timeout: float = PROMPT_TIMEOUT + 60.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = _job(client, job_id)
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} did not finish: {_job(client, job_id)}")


def _wait_event(
    client: TestClient,
    job_id: str,
    event_type: str,
    *,
    timeout: float = 60.0,
) -> dict:
    """Czekaj, aż w transkrypcie joba pojawi się event danego typu.

    Status ``running`` jest ustawiany przed startem procesu `one`. Abort
    wysłany w tej luce jest gubiony przez `one` 0.1.106: ``prompt()`` resetuje
    ``_abort_requested`` na początku tury. Czekanie na ``agent_start``
    gwarantuje, że tura już trwa.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/v1/jobs/{job_id}?include_transcript=true")
        assert response.status_code == 200, response.text
        data = response.json()
        transcript = data.get("transcript") or []
        if any(event.get("type") == event_type for event in transcript):
            return data
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.05)
    raise AssertionError(
        f"job {job_id} did not emit {event_type!r}: {_job(client, job_id)}"
    )


# ── Scenariusze ──────────────────────────────────────────────────────────


def test_prompt_polling_returns_text(tmp_path: Path) -> None:
    """Sesja → prompt → polling → tekst i transkrypt."""
    with _client(tmp_path) as (client, _):
        session_id = _create_session(client)
        job_id = _submit(client, session_id, "Odpowiedz jednym slowem: ok")

        finished = _wait_terminal(client, job_id)
        assert finished["status"] == "succeeded", finished
        assert "ok" in (finished["result_text"] or "").lower()

        full = client.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        assert full["events_count"] > 0
        assert full["transcript"]


def test_steer_during_running_turn(tmp_path: Path) -> None:
    """Steer w trakcie tury jest przyjmowany i nie blokuje zakończenia joba."""
    with _client(tmp_path) as (client, _):
        session_id = _create_session(client)
        job_id = _submit(
            client, session_id, "Napisz krotki akapit o Pythonie."
        )
        started = _wait_event(client, job_id, "agent_start", timeout=30.0)
        assert started["status"] == "running", started

        response = client.post(
            f"/v1/sessions/{session_id}/steer",
            json={"message": "Odpowiedz jednym slowem: ok"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["accepted"] is True

        finished = _wait_terminal(client, job_id)
        assert finished["status"] in ("succeeded", "aborted"), finished


def test_abort_running_job(tmp_path: Path) -> None:
    """Abort długiego joba kończy go statusem ``aborted``."""
    with _client(tmp_path) as (client, _):
        session_id = _create_session(client)
        job_id = _submit(
            client,
            session_id,
            "Wypisz liczby od 1 do 300, kazda w nowej linii.",
        )
        started = _wait_event(client, job_id, "agent_start", timeout=30.0)
        assert started["status"] == "running", started

        response = client.post(f"/v1/jobs/{job_id}/abort")
        assert response.status_code == 202, response.text

        finished = _wait_terminal(client, job_id)
        assert finished["status"] == "aborted", finished


def test_eviction_resume_continues_history(tmp_path: Path) -> None:
    """Po eviction kolejny prompt wznawia historię (``--session``)."""
    with _client(
        tmp_path, idle_timeout=0.05, evictor_interval=0.02
    ) as (client, manager):
        session_id = _create_session(client)
        first_job = _submit(
            client,
            session_id,
            "Zapamietaj slowo: banan. Odpowiedz jednym slowem: ok",
        )
        assert _wait_terminal(client, first_job)["status"] == "succeeded"

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            worker = manager.get_worker(session_id)
            if worker is None or worker.state in (
                WorkerState.STOPPED,
                WorkerState.DEAD,
            ):
                break
            time.sleep(0.02)
        else:
            pytest.fail("worker nie został wyewakuowany w 5 s")

        second_job = _submit(
            client,
            session_id,
            "Jakie slowo mialem zapamietac? Odpowiedz jednym slowem.",
        )
        finished = _wait_terminal(client, second_job)
        assert finished["status"] == "succeeded", finished
        assert "banan" in (finished["result_text"] or "").lower()


def test_upload_then_prompt_with_attachment(tmp_path: Path) -> None:
    """Upload PNG → prompt z ``attachments`` kończy się sukcesem."""
    with _client(tmp_path) as (client, _):
        session_id = _create_session(client)
        upload = client.post(
            f"/v1/sessions/{session_id}/attachments",
            files=[("files[]", ("a.png", PNG, "image/png"))],
        )
        assert upload.status_code == 201, upload.text
        attachment_id = upload.json()["attachment_ids"][0]

        job_id = _submit(
            client,
            session_id,
            "Odpowiedz jednym slowem: ok",
            attachments=[attachment_id],
        )
        finished = _wait_terminal(client, job_id)
        assert finished["status"] == "succeeded", finished


def test_pending_questions_and_messages_are_read_only(tmp_path: Path) -> None:
    """Odczyt bez historii nie spawnuje procesu `one`."""
    with _client(tmp_path) as (client, manager):
        session_id = _create_session(client)

        questions = client.get(f"/v1/sessions/{session_id}/pending-questions")
        assert questions.status_code == 200, questions.text
        assert questions.json()["questions"] == []
        assert manager.get_worker(session_id) is None

        messages = client.get(f"/v1/sessions/{session_id}/messages")
        assert messages.status_code == 200, messages.text
        assert messages.json()["messages"] == []
        assert manager.get_worker(session_id) is None
