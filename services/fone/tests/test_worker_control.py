"""Tests dla sterowania sesją: abort, steer, follow_up, get_messages, validation (F2d)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from fone.worker import (
    ControlCommandError,
    SessionWorker,
    WorkerNotRunningError,
    WorkerState,
)

_FAKE_ONE = Path(__file__).parent / "fake_one.py"
_RPC_CMD = [sys.executable, str(_FAKE_ONE), "--scenario"]


async def _make_worker(tmp_path: Path, extra_args: list[str] | None = None) -> SessionWorker:
    """Utwórz SessionWorker z domyślnymi parametrami testowymi."""
    args = extra_args or []
    rpc_cmd = _RPC_CMD + args
    worker = SessionWorker(
        session_id="c1",
        cwd=tmp_path / "worker",
        one_home_dir=tmp_path / "home",
        command_timeout=30.0,
        max_restarts=1,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
        rpc_command=rpc_cmd,
    )
    await worker.start()
    return worker


def test_abort_interrupts_inflight_job_and_worker_ready(tmp_path: Path) -> None:
    """T1: abort przerywa job w toku i przywraca READY."""
    asyncio.run(_test_abort(tmp_path))


async def _test_abort(tmp_path: Path) -> None:
    hang_path = str(tmp_path / "hang_release")
    worker = await _make_worker(tmp_path, ["happy", "--hang", "--hang-until", hang_path])
    try:
        saved_pid = worker.pid
        assert saved_pid is not None

        task = asyncio.create_task(worker.run_prompt("j1", "first"))

        # Czekaj aż worker będzie BUSY
        deadline = asyncio.get_event_loop().time() + 3.0
        while worker.state != WorkerState.BUSY:
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError("Worker never became BUSY within 3s")
            await asyncio.sleep(0.05)

        await asyncio.sleep(0.2)

        # Abort
        resp = await asyncio.wait_for(worker.abort(), timeout=5)
        assert resp.get("success") is True

        # Task powinien zwrócić status "aborted"
        res1 = await asyncio.wait_for(task, timeout=10)
        assert res1["status"] == "aborted"

        # Worker powinien wrócić do READY
        assert worker.state == WorkerState.READY
        assert worker.pid == saved_pid  # PID bez zmian

        # Następny prompt powinien być completed
        res2 = await worker.run_prompt("j2", "second")
        assert res2["status"] == "completed"
    finally:
        await worker.stop()


def test_steer_and_follow_up_do_not_block_during_job(tmp_path: Path) -> None:
    """T2: steer + follow_up nie blokują podczas joba."""
    asyncio.run(_test_steer_follow_up(tmp_path))


async def _test_steer_follow_up(tmp_path: Path) -> None:
    hang_path = str(tmp_path / "hang_release")
    worker = await _make_worker(tmp_path, ["happy", "--hang", "--hang-until", hang_path])
    try:
        task = asyncio.create_task(worker.run_prompt("j1", "first"))

        deadline = asyncio.get_event_loop().time() + 3.0
        while worker.state != WorkerState.BUSY:
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError("Worker never became BUSY within 3s")
            await asyncio.sleep(0.05)

        await asyncio.sleep(0.2)

        # Steer i follow_up powinny odpowić szybko (nie blokują joba)
        st = await asyncio.wait_for(worker.steer("skup sie"), timeout=3)
        assert st.get("success") is True

        fu = await asyncio.wait_for(worker.follow_up("a potem sprawdz logi"), timeout=3)
        assert fu.get("success") is True

        # Abort
        await worker.abort()

        # Task zwraca aborted
        res1 = await asyncio.wait_for(task, timeout=10)
        assert res1["status"] == "aborted"

        # queue_update z steer/follow_up w eventach
        events_str = str(res1["events"])
        assert "skup sie" in events_str, f"steer message not in events: {events_str}"
        assert "a potem sprawdz logi" in events_str, f"follow_up message not in events: {events_str}"
    finally:
        await worker.stop()


def test_control_error_mapping_and_not_running(tmp_path: Path) -> None:
    """T3: błąd not-running i control_error."""
    asyncio.run(_test_control_errors(tmp_path))


async def _test_control_errors(tmp_path: Path) -> None:
    # (a) Świeży worker (nigdy nie startowany)
    worker = SessionWorker(
        session_id="c3",
        cwd=tmp_path / "worker",
        one_home_dir=tmp_path / "home",
        rpc_command=_RPC_CMD + ["happy"],
    )

    with pytest.raises(WorkerNotRunningError):
        await worker.steer("x")
    with pytest.raises(WorkerNotRunningError):
        await worker.abort()

    await worker.stop()

    # (b) Worker z --fail-command steer
    worker2 = await _make_worker(tmp_path, ["happy", "--fail-command", "steer"])
    try:
        with pytest.raises(ControlCommandError) as exc_info:
            await worker2.steer("test")
        assert exc_info.value.command == "steer"
    finally:
        await worker2.stop()


def test_get_messages_and_pending_questions(tmp_path: Path) -> None:
    """T4: get_messages i get_pending_questions."""
    asyncio.run(_test_get_messages(tmp_path))


async def _test_get_messages(tmp_path: Path) -> None:
    worker = await _make_worker(tmp_path, ["happy"])
    try:
        res = await worker.run_prompt("j1", "zapamietaj to")
        assert res["status"] == "completed"

        msgs = await worker.get_messages()
        assert isinstance(msgs, list)
        assert len(msgs) >= 1
        assert "zapamietaj to" in str(msgs)

        questions = await worker.get_pending_questions()
        assert questions == []
    finally:
        await worker.stop()


def test_steer_follow_up_validation_text_only(tmp_path: Path) -> None:
    """T5: walidacja text-only."""
    asyncio.run(_test_validation(tmp_path))


async def _test_validation(tmp_path: Path) -> None:
    worker = SessionWorker(
        session_id="c5",
        cwd=tmp_path / "worker",
        one_home_dir=tmp_path / "home",
        rpc_command=_RPC_CMD + ["happy"],
    )

    # TypeError dla None
    with pytest.raises(TypeError):
        await worker.steer(None)  # type: ignore[arg-type]

    # ValueError dla pustego
    with pytest.raises(ValueError):
        await worker.steer("")
    with pytest.raises(ValueError):
        await worker.steer("   ")

    # TypeError dla int
    with pytest.raises(TypeError):
        await worker.follow_up(123)  # type: ignore[arg-type]

    # ValueError dla pustego
    with pytest.raises(ValueError):
        await worker.follow_up("")

    await worker.stop()


def test_control_runtime_error_maps_to_not_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """T6: wyścig z stop() (RuntimeError z bridge) → WorkerNotRunningError."""
    asyncio.run(_test_runtime_error_race(tmp_path, monkeypatch))


async def _test_runtime_error_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = await _make_worker(tmp_path, ["happy"])
    try:
        async def boom(cmd):  # type: ignore[no-untyped-def]
            raise RuntimeError("Bridge is not running. Call start() first.")

        assert worker._bridge is not None
        monkeypatch.setattr(worker._bridge, "send_command", boom)

        with pytest.raises(WorkerNotRunningError):
            await worker.steer("x")
        with pytest.raises(WorkerNotRunningError):
            await worker.abort()
    finally:
        await worker.stop()


def test_worker_lock_serializes_concurrent_prompts(tmp_path: Path) -> None:
    """T7: równoległe ``run_prompt`` nie wchodzą do bridge'a jednocześnie."""
    asyncio.run(_test_worker_lock(tmp_path))


async def _test_worker_lock(tmp_path: Path) -> None:
    worker = await _make_worker(tmp_path, ["happy", "--delay-ms", "20"])
    try:
        assert worker._bridge is not None
        original = worker._bridge.run_prompt
        active = 0
        max_active = 0

        async def wrapped(*args, **kwargs):  # type: ignore[no-untyped-def]
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                return await original(*args, **kwargs)
            finally:
                active -= 1

        worker._bridge.run_prompt = wrapped  # type: ignore[method-assign]

        results = await asyncio.gather(
            worker.run_prompt("lock-1", "first"),
            worker.run_prompt("lock-2", "second"),
        )

        assert [result["status"] for result in results] == [
            "completed",
            "completed",
        ]
        assert max_active == 1
    finally:
        await worker.stop()
