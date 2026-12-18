"""Tests dla ewikcji sesji i resume (F2c-1a)."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

from fone.sessions import SessionRegistry, SessionState
from fone.worker import IdleEvictor, JobInterruptedError, SessionWorker, WorkerState

# ── Konfiguracja testów ──────────────────────────────────────────────────

_FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"
_RPC_CMD = [sys.executable, str(_FAKE_ONE), "--scenario"]


def _read_session_jsonl(path: str | Path) -> list[dict]:
    """Odczytaj wpisy JSONL z pliku sesji."""
    p = Path(path)
    if not p.exists():
        return []
    messages: list[dict] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            messages.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return messages


def _fake_process_count(fake_path: Path) -> int:
    """Liczba żywych procesów, których cmdline zawiera ścieżkę fake'a.

    Licznik czyta `/proc/*/cmdline`, więc jest mierzalny tylko na Linuksie; test
    poniżej ma `@pytest.mark.skipif`, bo zwracanie stąd `0` udawałoby brak wycieku
    procesów na innej platformie.
    """
    count = 0
    needle = str(fake_path)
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


def _wait_for_count(fake_path: Path, expected: int, timeout: float = 3.0) -> int:
    deadline = time.monotonic() + timeout
    while True:
        count = _fake_process_count(fake_path)
        if count == expected or time.monotonic() > deadline:
            return count
        time.sleep(0.02)


# ── Test 1: captures session path and one session id ─────────────────────


def test_captures_session_path_and_one_session_id(tmp_path: Path) -> None:
    """start; worker.session_path niepusty, zaczyna się od home/sessions;
    worker.one_session_id niepusty; get_state()["data"]["sessionFile"] == worker.session_path."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        # session_path niepusty i zaczyna się od home/sessions
        assert worker.session_path is not None
        assert worker.session_path != ""
        assert worker.session_path.startswith(str(home / "sessions"))

        # one_session_id niepusty
        assert worker.one_session_id is not None
        assert worker.one_session_id != ""

        # get_state zwraca ten sam sessionFile
        state = await worker.get_state()
        assert state["success"] is True
        assert state["data"]["sessionFile"] == worker.session_path

        await worker.stop()

    asyncio.run(run())


# ── Test 2: stop restart resumes history ─────────────────────────────────


def test_stop_restart_resumes_history(tmp_path: Path) -> None:
    """start → run_prompt("t2-1","first") → path A; stop(); run_prompt("t2-2","second")
    → pid inny, session_path == A; plik A zawiera 4 wpisy w kolejności:
    user(first), assistant, user(second), assistant."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t2",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        # Pierwszy prompt
        result1 = await worker.run_prompt("t2-1", "first")
        assert result1["status"] == "completed"
        path_a = worker.session_path
        assert path_a is not None
        pid_before = worker.pid

        # Stop
        await worker.stop()
        assert worker.state == WorkerState.STOPPED

        # Restart
        await worker.start()
        assert worker.state == WorkerState.READY
        pid_after = worker.pid
        assert pid_after != pid_before, "Oczekiwano nowego PID po restartcie"
        assert worker.session_path == path_a, "session_path powinien pozostać ten sam"

        # Drugi prompt
        result2 = await worker.run_prompt("t2-2", "second")
        assert result2["status"] == "completed"

        # Sprawdź plik sesji — 4 wpisy
        messages = _read_session_jsonl(path_a)
        assert len(messages) == 4, f"Oczekiwano 4 wpisów, dostano {len(messages)}: {messages}"
        assert messages[0] == {"role": "user", "message": "first"}
        assert messages[1] == {"role": "assistant", "message": "ok"}
        assert messages[2] == {"role": "user", "message": "second"}
        assert messages[3] == {"role": "assistant", "message": "ok"}

        await worker.stop()

    asyncio.run(run())


# ── Test 3: new worker with resume_session_path continues history ────────


def test_new_worker_with_resume_session_path_continues_history(tmp_path: Path) -> None:
    """worker1 prompt "alpha" → path A; NOWY SessionWorker(..., resume_session_path=A)
    (ten sam cwd/home) → start → session_path == A → prompt "beta" →
    plik zawiera alpha przed beta (user alpha, assistant, user beta, assistant)."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    # Worker 1: "alpha"
    worker1 = SessionWorker(
        session_id="t3a",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker1.start()
        assert worker1.state == WorkerState.READY

        result1 = await worker1.run_prompt("t3-1", "alpha")
        assert result1["status"] == "completed"
        path_a = worker1.session_path
        assert path_a is not None

        await worker1.stop()

        # Worker 2: resume_session_path=A
        worker2 = SessionWorker(
            session_id="t3b",
            cwd=cwd,
            one_home_dir=home,
            rpc_command=_RPC_CMD + ["happy"],
            resume_session_path=path_a,
            max_restarts=3,
            restart_base_delay=0.02,
            restart_max_delay=0.05,
        )
        await worker2.start()
        assert worker2.state == WorkerState.READY
        assert worker2.session_path == path_a, "session_path powinien być A"

        result2 = await worker2.run_prompt("t3-2", "beta")
        assert result2["status"] == "completed"

        # Sprawdź plik — alpha przed beta
        messages = _read_session_jsonl(path_a)
        assert len(messages) == 4, f"Oczekiwano 4 wpisów, dostano {len(messages)}: {messages}"
        assert messages[0] == {"role": "user", "message": "alpha"}
        assert messages[1] == {"role": "assistant", "message": "ok"}
        assert messages[2] == {"role": "user", "message": "beta"}
        assert messages[3] == {"role": "assistant", "message": "ok"}

        await worker2.stop()

    asyncio.run(run())


# ── Test 4: crash restart resumes history ────────────────────────────────


def test_crash_restart_resumes_history(tmp_path: Path) -> None:
    """_RPC_CMD + ["--crash-flag", str(flag)]; prompt1 → JobInterruptedError;
    ensure_ready(timeout=3); prompt2 "after crash" → completed;
    session_path ten sam co przed crashem; plik zawiera user("t4-1") i user("t4-2")."""
    flag = tmp_path / "crash.flag"
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t4",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy", "--crash-flag", str(flag)],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        # Prompt 1 → crash
        with pytest.raises(JobInterruptedError):
            await worker.run_prompt("t4-1", "crash me")

        # ensure_ready → restart + READY
        await worker.ensure_ready(timeout=3.0)
        assert worker.state == WorkerState.READY

        session_path_before_crash = worker.session_path
        assert session_path_before_crash is not None

        # Prompt 2 → completed
        result2 = await worker.run_prompt("t4-2", "after crash")
        assert result2["status"] == "completed"

        # session_path ten sam
        assert worker.session_path == session_path_before_crash

        # Plik zawiera user("t4-1") i user("t4-2")
        messages = _read_session_jsonl(session_path_before_crash)
        user_messages = [m for m in messages if m.get("role") == "user"]
        assert len(user_messages) == 2, f"Oczekiwano 2 user messages, dostano {len(user_messages)}: {messages}"
        user_texts = [m["message"] for m in user_messages]
        assert "crash me" in user_texts
        assert "after crash" in user_texts

        await worker.stop()

    asyncio.run(run())


# ── Test 5: fresh workers use distinct session files ─────────────────────


def test_fresh_workers_use_distinct_session_files(tmp_path: Path) -> None:
    """dwaj workerzy z różnymi home → różne session_path."""
    home1 = tmp_path / "home1"
    home2 = tmp_path / "home2"
    cwd1 = tmp_path / "ws1"
    cwd2 = tmp_path / "ws2"

    w1 = SessionWorker(
        session_id="t5a",
        cwd=cwd1,
        one_home_dir=home1,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )
    w2 = SessionWorker(
        session_id="t5b",
        cwd=cwd2,
        one_home_dir=home2,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await w1.start()
        await w2.start()
        assert w1.state == WorkerState.READY
        assert w2.state == WorkerState.READY

        # session_path różne
        assert w1.session_path is not None
        assert w2.session_path is not None
        assert w1.session_path != w2.session_path, (
            f"Oczekiwano różnych session_path, oba: {w1.session_path}"
        )

        # sessionId różne
        assert w1.one_session_id is not None
        assert w2.one_session_id is not None
        assert w1.one_session_id != w2.one_session_id

        # get_state potwierdza różne sessionFile
        state1 = await w1.get_state()
        state2 = await w2.get_state()
        assert state1["data"]["sessionFile"] != state2["data"]["sessionFile"]

        await w1.stop()
        await w2.stop()

    asyncio.run(run())


# ── Test 6: evictor stops idle worker and marks registry ──────────────────


def test_evictor_stops_idle_worker_and_marks_registry(tmp_path: Path) -> None:
    """registry create("s"); worker z session_id sesji; start + prompt("hello");
    path_a = worker.session_path; evictor idle_timeout=0.0 → evicted == [sid];
    worker.state == STOPPED; pid None; wpis: state == EVICTED i session_path == path_a."""
    registry = SessionRegistry(data_dir=tmp_path / "data", max_sessions=4)
    info = registry.create("s")

    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id=info.session_id,
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        result = await worker.run_prompt("hello", "hello")
        assert result["status"] == "completed"

        path_a = worker.session_path
        assert path_a is not None

        evictor = IdleEvictor(
            lambda: [worker],
            registry=registry,
            idle_timeout=0.0,
            interval=0.01,
        )
        evicted = await evictor.scan_once()
        assert evicted == [info.session_id]
        assert worker.state == WorkerState.STOPPED
        assert worker.pid is None

        entry = registry.get(info.session_id)
        assert entry is not None
        assert entry.state == SessionState.EVICTED
        assert entry.session_path == path_a

        await evictor.stop()

    asyncio.run(run())


# ── Test 7: evictor skips recent and busy workers ─────────────────────────


def test_evictor_skips_recent_and_busy_workers(tmp_path: Path) -> None:
    """worker READY po prompt; a) idle_timeout=3600 → scan_once()==[], wpis IDLE;
    b) worker._state=BUSY, _last_used=old → scan_once()==[] (BUSY pomijany);
    przywróć READY."""
    registry = SessionRegistry(data_dir=tmp_path / "data", max_sessions=4)
    info = registry.create("s")

    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id=info.session_id,
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        result = await worker.run_prompt("t7", "msg")
        assert result["status"] == "completed"

        # a) idle_timeout=3600 → nie evictuje
        evictor = IdleEvictor(
            lambda: [worker],
            registry=registry,
            idle_timeout=3600.0,
            interval=0.01,
        )
        evicted = await evictor.scan_once()
        assert evicted == []
        assert worker.state == WorkerState.READY
        entry = registry.get(info.session_id)
        assert entry is not None
        assert entry.state == SessionState.IDLE

        # b) ustaw BUSY + stare last_used → nadal nie evictuje (BUSY pomijany)
        worker._state = WorkerState.BUSY
        worker._last_used = time.monotonic() - 10000.0
        evictor = IdleEvictor(
            lambda: [worker],
            registry=registry,
            idle_timeout=0.0,
            interval=0.01,
        )
        evicted = await evictor.scan_once()
        assert evicted == []
        assert worker.state == WorkerState.BUSY

        # Przywróć READY
        worker._state = WorkerState.READY

        await worker.stop()
        await evictor.stop()

    asyncio.run(run())


#: Cykle ewikcji tego pliku liczą procesy przez `/proc` (Linux). Pozostałe testy
#: pliku nie zależą od platformy.
_REQUIRES_PROC = pytest.mark.skipif(
    sys.platform != "linux",
    reason="process counting reads /proc/*/cmdline (Linux only); no portable equivalent here",
)


# ── Test 8: evict/resume cycles — no process leak ─────────────────────────


@_REQUIRES_PROC
def test_evict_resume_cycles_no_process_leak(tmp_path: Path) -> None:
    """start; 5 przeplatanych cykli: prompt → scan_once (idle_timeout=0.0) → STOPPED i 0 procesów → kolejny prompt wznawia (--session, ten sam plik); po cyklach 10 wpisów; stop → 0 procesów."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t8",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    evictor = IdleEvictor(
        lambda: [worker],
        idle_timeout=0.0,
    )

    async def run() -> None:
        # Baseline: brak procesów fake z wcześniejszych testów
        assert _wait_for_count(_FAKE_ONE, 0, timeout=1.0) == 0

        await worker.start()
        assert worker.state == WorkerState.READY

        path_a = worker.session_path
        assert path_a is not None
        assert _wait_for_count(_FAKE_ONE, 1) == 1

        # 5 przeplatanych cykli: prompt (resume/start) → evict → 0 procesów
        for i in range(5):
            r = await worker.run_prompt(f"c{i}", f"msg{i}")
            assert r["status"] == "completed"
            assert _wait_for_count(_FAKE_ONE, 1) == 1

            evicted = await evictor.scan_once()
            assert evicted == ["t8"]
            assert worker.state == WorkerState.STOPPED
            assert _wait_for_count(_FAKE_ONE, 0) == 0
            assert worker.session_path == path_a

        # Po cyklach: plik sesji ma 10 wpisów (5× user + 5× assistant)
        messages = _read_session_jsonl(path_a)
        assert len(messages) == 10, f"Oczekiwano 10 wpisów, dostano {len(messages)}"
        user_msgs = [m for m in messages if m["role"] == "user"]
        assert len(user_msgs) == 5
        for i in range(5):
            assert user_msgs[i] == {"role": "user", "message": f"msg{i}"}

        await worker.stop()
        assert _wait_for_count(_FAKE_ONE, 0) == 0

    asyncio.run(run())


# ── Test 9: evictor run loop and stop ─────────────────────────────────────


def test_evictor_run_loop_and_stop(tmp_path: Path) -> None:
    """worker start; evictor interval=0.02, idle_timeout=0.0; evictor.start();
    poll do 2s aż worker.state==STOPPED; await evictor.stop(); evictor.task is None."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t9",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    evictor = IdleEvictor(
        lambda: [worker],
        interval=0.02,
        idle_timeout=0.0,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        evictor.start()

        # Poll do 2s aż worker stanie się STOPPED przez evictor
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if worker.state == WorkerState.STOPPED:
                break
            await asyncio.sleep(0.05)

        assert worker.state == WorkerState.STOPPED
        await evictor.stop()
        assert evictor.task is None

    asyncio.run(run())


# ── Test 10: evictor waits for lock and does not kill active job ─────────


def test_evictor_waits_for_lock_and_does_not_kill_active_job(tmp_path: Path) -> None:
    """Evictor nie zatrzyma workera, dopóki lock jest trzymany (aktywny job);
    po zwolnieniu locka evictuje. Bez poprawki M1 stop() zabiłby proces mimo locka."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="t10", cwd=cwd, one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3, restart_base_delay=0.02, restart_max_delay=0.05,
    )
    evictor = IdleEvictor(lambda: [worker], idle_timeout=0.0)

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        # Symuluj aktywny job: trzymaj lock workera
        await worker._lock.acquire()
        scan_task = asyncio.create_task(evictor.scan_once())
        await asyncio.sleep(0.15)

        # Evictor czeka na lock — proces NADAL żyje (bez fixu byłby już ubity)
        assert worker.state == WorkerState.READY
        assert worker.pid is not None

        worker._lock.release()
        evicted = await scan_task
        assert evicted == ["t10"]
        assert worker.state == WorkerState.STOPPED
        await worker.stop()

    asyncio.run(run())
