"""Testy macierzy timeoutów, rozliczenia joba i best-effort abortu."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from fone.config import ConfigError, TimeoutConfig
from fone.jobs import (InMemoryJobStore, Job, JobManager, JobStatus,
                       TERMINAL_JOB_STATUSES)
from fone.rpc_bridge import OneRPCBridge
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker, WorkerState
from tests.test_prompt_barrier import FakeProcess

_TIMEOUT_ENVS = (
    "FONE_COMMAND_TIMEOUT",
    "FONE_ACCEPT_TIMEOUT",
    "FONE_TEXT_FETCH_TIMEOUT",
    "FONE_JOB_WALLCLOCK_MAX",
    "FONE_IDLE_TIMEOUT",
    "FONE_EVICTOR_INTERVAL",
)


def _clear_timeout_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _TIMEOUT_ENVS:
        monkeypatch.delenv(name, raising=False)


def test_timeout_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env nadpisuje defaults; ``command_timeout`` z config.json jest fallbackiem."""
    _clear_timeout_env(monkeypatch)
    assert TimeoutConfig.from_env() == TimeoutConfig()
    assert TimeoutConfig.from_env(command_timeout=42.0).command_timeout == 42.0

    monkeypatch.setenv("FONE_COMMAND_TIMEOUT", "2.5")
    monkeypatch.setenv("FONE_ACCEPT_TIMEOUT", "1.5")
    monkeypatch.setenv("FONE_TEXT_FETCH_TIMEOUT", "0.75")
    monkeypatch.setenv("FONE_JOB_WALLCLOCK_MAX", "60")
    monkeypatch.setenv("FONE_IDLE_TIMEOUT", "30")
    monkeypatch.setenv("FONE_EVICTOR_INTERVAL", "5")

    cfg = TimeoutConfig.from_env(command_timeout=99.0)
    assert cfg == TimeoutConfig(
        command_timeout=2.5,
        accept_timeout=1.5,
        text_fetch_timeout=0.75,
        job_wallclock_max=60.0,
        idle_timeout=30.0,
        evictor_interval=5.0,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FONE_COMMAND_TIMEOUT", "not-a-number"),
        ("FONE_ACCEPT_TIMEOUT", "-1"),
        ("FONE_JOB_WALLCLOCK_MAX", "-5"),
        ("FONE_EVICTOR_INTERVAL", "0"),
    ],
)
def test_timeout_config_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """Błędne wartości zatrzymują start zamiast cichego fallbacku."""
    _clear_timeout_env(monkeypatch)
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=name):
        TimeoutConfig.from_env()


def test_accept_timeout_sends_abort_and_cleans_up() -> None:
    """Brak akceptacji promptu → TimeoutError, abort i brak osieroconych futures."""
    fake = FakeProcess()
    bridge = OneRPCBridge(command_timeout=1.0, accept_timeout=0.05)
    bridge._process = fake
    bridge._running = True

    async def run() -> None:
        with pytest.raises(TimeoutError, match="acceptance"):
            await bridge.run_prompt("req-accept", "hello")
        # Daj szansę zadaniu abortu z ``_bg_tasks`` na wykonanie.
        for _ in range(50):
            if not bridge._bg_tasks:
                break
            await asyncio.sleep(0.01)

    asyncio.run(run())

    assert any('"type": "abort"' in line for line in fake._sent)
    assert bridge._pending == {}
    assert bridge._prompt_waiters == {}


def _make_manager(
    tmp_path: Path,
    *extra: str,
    command_timeout: float = 0.2,
    accept_timeout: float = 1.0,
    text_fetch_timeout: float = 0.2,
    job_wallclock_max: float = 10.0,
) -> tuple[SessionRegistry, JobManager]:
    """JobManager z fake procesem `one` i krótkimi timeoutami."""
    registry = SessionRegistry(tmp_path)
    fake = Path(__file__).with_name("fake_one.py")

    def factory(info) -> SessionWorker:
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            rpc_command=[sys.executable, str(fake), "--scenario", "happy", *extra],
            command_timeout=command_timeout,
            accept_timeout=accept_timeout,
            text_fetch_timeout=text_fetch_timeout,
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
        command_timeout=command_timeout,
        accept_timeout=accept_timeout,
        text_fetch_timeout=text_fetch_timeout,
        job_wallclock_max=job_wallclock_max,
        idle_timeout=3600.0,
        evictor_interval=3600.0,
    )
    return registry, manager


async def _wait_terminal(
    manager: JobManager, job_id: str, *, timeout: float = 8.0
) -> Job:
    """Czekaj na terminalny stan joba (polling jak w API)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job is not None and job.status in TERMINAL_JOB_STATUSES:
            return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"job {job_id} did not finish")


def test_barrier_timeout_marks_timeout_and_releases_worker(tmp_path: Path) -> None:
    """Zawieszona bariera → job ``timeout``, abort, kolejny job przechodzi."""
    registry, manager = _make_manager(tmp_path, "--hang", command_timeout=0.2)

    async def scenario() -> None:
        manager.start()
        try:
            sid = registry.create().session_id
            started = time.monotonic()
            job1 = manager.submit(sid, "hang")
            result1 = await _wait_terminal(manager, job1.job_id)
            elapsed = time.monotonic() - started

            assert result1.status == JobStatus.TIMEOUT
            assert result1.error_code == "timeout"
            assert elapsed <= 0.2 + 5.0

            worker = manager.get_worker(sid)
            assert worker is not None
            assert worker.state == WorkerState.READY

            # Fake `one` wychodzi z trybu hang dopiero po odebraniu abortu,
            # więc sukces drugiego joba dowodzi, że abort faktycznie dotarł.
            job2 = manager.submit(sid, "after timeout")
            result2 = await _wait_terminal(manager, job2.job_id)
            assert result2.status == JobStatus.SUCCEEDED, result2.error_message
            assert result2.result_text == "ok"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_wallclock_timeout_sends_abort_and_releases_worker(tmp_path: Path) -> None:
    """Twardy wallclock wygrywa z długą barierą → abort i wolny worker."""
    hang_flag = tmp_path / "release-hang"
    hang_flag.write_text("release", encoding="utf-8")
    registry, manager = _make_manager(
        tmp_path,
        "--hang",
        "--hang-until",
        str(hang_flag),
        command_timeout=5.0,
        job_wallclock_max=0.2,
    )

    async def scenario() -> None:
        manager.start()
        try:
            sid = registry.create().session_id

            # Rozgrzej workera, żeby wallclock mierzył zawieszoną turę, a nie
            # czas spawnu procesu `one` (w Dockerze bywa dłuższy niż 0.2 s).
            manager.job_wallclock_max = 10.0
            warmup = manager.submit(sid, "warmup")
            warm = await _wait_terminal(manager, warmup.job_id)
            assert warm.status == JobStatus.SUCCEEDED, warm.error_message
            manager.job_wallclock_max = 0.2
            hang_flag.unlink()

            started = time.monotonic()
            job1 = manager.submit(sid, "hang")
            result1 = await _wait_terminal(manager, job1.job_id)
            elapsed = time.monotonic() - started

            assert result1.status == JobStatus.TIMEOUT
            assert result1.error_code == "timeout"
            assert "wallclock" in (result1.error_message or "")
            assert elapsed < 5.0

            worker = manager.get_worker(sid)
            assert worker is not None
            assert worker.state == WorkerState.READY

            job2 = manager.submit(sid, "after wallclock")
            result2 = await _wait_terminal(manager, job2.job_id)
            assert result2.status == JobStatus.SUCCEEDED, result2.error_message
            assert result2.result_text == "ok"
        finally:
            await manager.shutdown()

    asyncio.run(scenario())


def test_wallclock_zero_disables_limit(tmp_path: Path) -> None:
    """``job_wallclock_max=0`` wyłącza limit — normalny job kończy się sukcesem."""
    registry, manager = _make_manager(
        tmp_path, command_timeout=1.0, job_wallclock_max=0.0
    )
    assert manager.job_wallclock_max == 0.0

    async def scenario() -> None:
        manager.start()
        try:
            sid = registry.create().session_id
            job = manager.submit(sid, "hello")
            result = await _wait_terminal(manager, job.job_id)
            assert result.status == JobStatus.SUCCEEDED, result.error_message
        finally:
            await manager.shutdown()

    asyncio.run(scenario())
