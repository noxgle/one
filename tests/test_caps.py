"""Testy capów zasobów, kolejki i rozmiarów payloadów."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fone.config import ConfigError, LimitsConfig
from fone.errors import install_error_handlers
from fone.jobs import (InMemoryJobStore, Job, JobManager, QueueFullError)
from fone.models import (MAX_PROMPT_MESSAGE_BYTES, MAX_PROMPT_MESSAGE_LENGTH,
                         PromptJobRequest, validate_message_bytes)
from fone.sessions import SessionLimitError, SessionRegistry

_LIMIT_ENVS = (
    "FONE_MAX_SESSIONS",
    "FONE_MAX_QUEUED_PER_SESSION",
    "FONE_MAX_RUNNING_JOBS",
    "FONE_MAX_MESSAGE_BYTES",
    "FONE_MAX_TRANSCRIPT_BYTES",
)


def _clear_limit_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _LIMIT_ENVS:
        monkeypatch.delenv(name, raising=False)


def test_limits_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env nadpisuje defaults limitów."""
    _clear_limit_env(monkeypatch)
    assert LimitsConfig.from_env() == LimitsConfig()

    monkeypatch.setenv("FONE_MAX_SESSIONS", "2")
    monkeypatch.setenv("FONE_MAX_QUEUED_PER_SESSION", "3")
    monkeypatch.setenv("FONE_MAX_RUNNING_JOBS", "4")
    monkeypatch.setenv("FONE_MAX_MESSAGE_BYTES", "1024")
    monkeypatch.setenv("FONE_MAX_TRANSCRIPT_BYTES", "2048")

    assert LimitsConfig.from_env() == LimitsConfig(
        max_sessions=2,
        max_queued_per_session=3,
        max_running_jobs=4,
        max_message_bytes=1024,
        max_transcript_bytes=2048,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FONE_MAX_SESSIONS", "0"),
        ("FONE_MAX_QUEUED_PER_SESSION", "-5"),
        ("FONE_MAX_RUNNING_JOBS", "0"),
        ("FONE_MAX_MESSAGE_BYTES", "0"),
        ("FONE_MAX_TRANSCRIPT_BYTES", "-1"),
    ],
)
def test_limits_config_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """Wartości poniżej minimum zatrzymują start (fail-fast)."""
    _clear_limit_env(monkeypatch)
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=name):
        LimitsConfig.from_env()


def test_message_bytes_cap_accepts_exact_and_rejects_over() -> None:
    """Cap liczy bajty UTF-8, nie tylko znaki."""
    assert len(
        PromptJobRequest(message="x" * MAX_PROMPT_MESSAGE_LENGTH).message
    ) == MAX_PROMPT_MESSAGE_LENGTH

    over_bytes = "ą" * (MAX_PROMPT_MESSAGE_BYTES // 2 + 1)
    assert len(over_bytes) < MAX_PROMPT_MESSAGE_LENGTH
    with pytest.raises(ValidationError, match="bytes"):
        PromptJobRequest(message=over_bytes)

    assert validate_message_bytes("abc", max_bytes=3) == "abc"
    with pytest.raises(ValueError, match="exceeds 1 bytes"):
        validate_message_bytes("ą", max_bytes=1)


def test_message_bytes_http_422_has_machine_code() -> None:
    """Przekroczenie bajtów daje 422 ``validation``, nie 500."""
    app = FastAPI()
    install_error_handlers(app)

    @app.post("/stub")
    async def stub(request: PromptJobRequest) -> dict[str, bool]:
        return {"ok": True}

    client = TestClient(app)
    response = client.post(
        "/stub", json={"message": "ą" * (MAX_PROMPT_MESSAGE_BYTES // 2 + 1)}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"


def test_max_sessions_raises_session_limit(tmp_path: Path) -> None:
    """Cap sesji jest egzekwowany przez rejestr (API mapuje na 409)."""
    registry = SessionRegistry(tmp_path, max_sessions=1)
    registry.create()
    with pytest.raises(SessionLimitError):
        registry.create()


def test_max_queued_zero_rejects_immediately(tmp_path: Path) -> None:
    """``max_queued_per_session=0`` nie przyjmuje żadnego joba."""
    registry = SessionRegistry(tmp_path)
    session_id = registry.create().session_id
    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        max_queued_per_session=0,
    )

    async def scenario() -> None:
        with pytest.raises(QueueFullError):
            manager.submit(session_id, "hello")

    asyncio.run(scenario())


def test_max_running_jobs_zero_is_clamped(tmp_path: Path) -> None:
    """Semaphore nie może mieć zera miejsc — limit 0 oznacza 1."""
    registry = SessionRegistry(tmp_path)
    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        max_running_jobs=0,
    )
    assert manager._semaphore._value == 1


def test_transcript_cap_truncates_events() -> None:
    """Po przekroczeniu capu transkryptu rośnie tylko licznik."""
    store = InMemoryJobStore(max_transcript_bytes=10)
    job = Job(session_id="s1", message="hello")
    store.save(job)

    assert store.append_events(job.job_id, [{"type": "message_update",
                                              "text": "x" * 100}]) is True
    assert job.transcript_truncated is True
    assert store.get_events(job.job_id) == []
