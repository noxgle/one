"""Tests dla SessionWorker — nadzór, restart, kill, izolacja (F2b, etap 2)."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from fone.worker import (
    JobInterruptedError,
    SessionWorker,
    WorkerDeadError,
    WorkerState,
)

# ── Konfiguracja testów ──────────────────────────────────────────────────

_FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"
_RPC_CMD = [sys.executable, str(_FAKE_ONE), "--scenario"]
_SHORT_TIMEOUT = 5.0  # globalny timeout na każdy async test


# ── Test 1: happy path ──────────────────────────────────────────────────


def test_happy_path(tmp_path: Path) -> None:
    """start → READY; run_prompt(happy) → completed; stop → STOPPED; zreapowany."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="h1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> dict:
        await worker.start()
        assert worker.state == WorkerState.READY

        result = await worker.run_prompt("h1-req", "Hello")
        assert result["status"] == "completed"
        assert result["result_text"] == "ok"

        await worker.stop()
        assert worker.state == WorkerState.STOPPED

        # Proces zreapowany
        assert worker.pid is None

        # Bridge ma zreapowany proces
        assert worker.bridge is None or worker.bridge._process is None
        return result

    result = asyncio.run(run())
    assert result["status"] == "completed"

    # Dodatkowa weryfikacja: bridge posprzątany
    assert worker._state == WorkerState.STOPPED


# ── Test 2: crash mid-job (crash-flag) ──────────────────────────────────


def test_crash_mid_job(tmp_path: Path) -> None:
    """crash-flag: run_prompt → JobInterruptedError; ensure_ready → READY;
    drugi run_prompt → completed; total_restarts==1, restart_count==0."""
    flag = tmp_path / "crash.flag"
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="cr1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"] + ["--crash-flag", str(flag)],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> dict:
        await worker.start()
        assert worker.state == WorkerState.READY

        # 1. run_prompt — fake_one exituje z kodem 3 przy pierwszym promptcie
        with pytest.raises(JobInterruptedError) as exc_info:
            await worker.run_prompt("cr1-r1", "boom")
        assert exc_info.value.session_id == "cr1"
        assert exc_info.value.job_id == "cr1-r1"

        # Worker powinien być w CRASHED lub READY (zależnie od timingu)
        assert worker.state in (WorkerState.CRASHED, WorkerState.READY)

        # 2. ensure_ready — powinien zrestartować i wrócić do READY
        await worker.ensure_ready(timeout=3.0)
        assert worker.state == WorkerState.READY

        # 3. drugi run_prompt — flag już istnieje, więc happy path
        result = await worker.run_prompt("cr1-r2", "ok now")
        assert result["status"] == "completed"
        assert result["result_text"] == "ok"

        assert worker.total_restarts >= 1
        assert worker.restart_count == 0

        await worker.stop()
        return result

    result = asyncio.run(run())
    assert result["status"] == "completed"
    assert worker.total_restarts >= 1
    assert worker.restart_count == 0


# ── Test 3: kill -9 ─────────────────────────────────────────────────────


def test_kill_sig9(tmp_path: Path) -> None:
    """run_prompt w tasku → BUSY; kill -9 pid → JobInterruptedError;
    ensure_ready → READY; nowy pid != stary."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    hang_release = tmp_path / "release.flag"
    worker = SessionWorker(
        session_id="k1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy", "--hang", "--hang-until", str(hang_release)],
        command_timeout=1.0,
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        await worker.start()
        assert worker.state == WorkerState.READY

        old_pid = worker.pid
        assert old_pid is not None

        # Uruchom run_prompt w tle
        prompt_task = asyncio.create_task(
            worker.run_prompt("k1-r1", "hang me")
        )

        # Czekaj na BUSY (poll co 10 ms, limit 2 s)
        busy = False
        for _ in range(200):
            if worker.state == WorkerState.BUSY:
                busy = True
                break
            await asyncio.sleep(0.01)
        assert busy is True, f"Nie doczekano BUSY, state={worker.state}"

        # Ubij proces
        os.kill(old_pid, 9)

        # Task powinien rzucić JobInterruptedError
        with pytest.raises(JobInterruptedError):
            await asyncio.wait_for(prompt_task, timeout=5.0)

        # ensure_ready → nowy proces, nowy pid
        await worker.ensure_ready(timeout=3.0)
        assert worker.state == WorkerState.READY
        new_pid = worker.pid
        assert new_pid is not None
        assert new_pid != old_pid

        # Zwolnij hang przed drugim promptem
        hang_release.touch()
        await asyncio.sleep(0.1)  # Daj fake_one szansę zauważyć flagę

        # Drugi prompt powinien zadziałać
        result = await worker.run_prompt("k1-r2", "after kill")
        assert result["status"] == "completed"

        await worker.stop()

    asyncio.run(run())


# ── Test 4: niemożliwy start (exit-now) ─────────────────────────────────


def test_impossible_start(tmp_path: Path) -> None:
    """exit-now, max_restarts=2: start();
    ensure_ready → WorkerDeadError; state==DEAD; restart_count==2."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="x1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy", "--exit-now"],
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        # start() nie rzuca wyjątku
        await worker.start()
        # Po start() worker powinien być w CRASHED (ping nie przejdzie)

        # ensure_ready powinien rzucić WorkerDeadError po wyczerpaniu restartów
        with pytest.raises(WorkerDeadError) as exc_info:
            await asyncio.wait_for(
                worker.ensure_ready(timeout=3.0),
                timeout=5.0,
            )
        assert exc_info.value.session_id == "x1"

        assert worker.state == WorkerState.DEAD
        assert worker.restart_count == 2

    asyncio.run(run())


# ── Test 5: izolacja (równoległe workery) ──────────────────────────────


def test_isolation_parallel(tmp_path: Path) -> None:
    """Dwa workery (happy) równolegle, różne request_id;
    oba completed; agent_start requestId == jego id."""
    ws1 = tmp_path / "ws1"
    home1 = tmp_path / "home1"
    ws2 = tmp_path / "ws2"
    home2 = tmp_path / "home2"

    w1 = SessionWorker(
        session_id="i1",
        cwd=ws1,
        one_home_dir=home1,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )
    w2 = SessionWorker(
        session_id="i2",
        cwd=ws2,
        one_home_dir=home2,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> tuple[dict, dict]:
        await asyncio.gather(w1.start(), w2.start())
        assert w1.state == WorkerState.READY
        assert w2.state == WorkerState.READY

        r1, r2 = await asyncio.gather(
            w1.run_prompt("i1-r1", "worker1"),
            w2.run_prompt("i2-r2", "worker2"),
        )

        assert r1["status"] == "completed"
        assert r2["status"] == "completed"

        # Sprawdź requestId w eventach agent_start
        req1_id = None
        req2_id = None
        for evt in r1.get("events", []):
            if evt.get("type") == "agent_start":
                req1_id = evt.get("requestId")
                break
        for evt in r2.get("events", []):
            if evt.get("type") == "agent_start":
                req2_id = evt.get("requestId")
                break

        assert req1_id == "i1-r1", f"Oczekiwalismy i1-r1, dostalismy {req1_id}"
        assert req2_id == "i2-r2", f"Oczekiwalismy i2-r2, dostalismy {req2_id}"

        await asyncio.gather(w1.stop(), w2.stop())
        return r1, r2

    asyncio.run(run())


# ── Test 6: brak zombie ─────────────────────────────────────────────────


def test_no_zombies(tmp_path: Path) -> None:
    """3 workery happy → stop() → każdy returncode is not None."""
    workers: list[SessionWorker] = []

    async def run() -> None:
        for i in range(3):
            w = SessionWorker(
                session_id=f"z{i}",
                cwd=tmp_path / f"ws{i}",
                one_home_dir=tmp_path / f"home{i}",
                rpc_command=_RPC_CMD + ["happy"],
                max_restarts=2,
                restart_base_delay=0.02,
                restart_max_delay=0.05,
            )
            workers.append(w)

        await asyncio.gather(*[w.start() for w in workers])
        for w in workers:
            assert w.state == WorkerState.READY

        # Uruchom prompty równolegle
        results = await asyncio.gather(
            *[w.run_prompt(f"z{i}-req", "bye") for i, w in enumerate(workers)]
        )
        for r in results:
            assert r["status"] == "completed"

        # Stop wszystkie
        await asyncio.gather(*[w.stop() for w in workers])

        for i, w in enumerate(workers):
            assert w.state == WorkerState.STOPPED

        # Każdy proces ma zreapowany returncode
        for i, w in enumerate(workers):
            bridge = w.bridge
            # Po stop() bridge powinien być None (lub _process None)
            # Sprawdź bezpośrednio przez _bridge
            if w._bridge is not None:
                proc = w._bridge._process
                if proc is not None:
                    assert proc.returncode is not None, (
                        f"Worker {i}: zombie, returncode={proc.returncode}"
                    )

    asyncio.run(run())


# ── Test 7: lazy start via ensure_ready (bug fix) ───────────────────────


def test_ensure_ready_lazy_start(tmp_path: Path) -> None:
    """Lazy start: BEZ jawnego start(), ensure_ready() odpala worker;
    czas < 1 s; run_prompt → completed; stop → STOPPED."""
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="l1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> dict:
        # BEZ wywołania worker.start() — leniwy start przez ensure_ready
        t0 = time.monotonic()
        await asyncio.wait_for(
            worker.ensure_ready(timeout=3.0),
            timeout=5.0,
        )
        elapsed = time.monotonic() - t0

        assert worker.state == WorkerState.READY
        assert worker.pid is not None
        assert elapsed < 1.0, f"ensure_ready zajął {elapsed:.2f}s, oczekiwano < 1.0s"

        result = await asyncio.wait_for(
            worker.run_prompt("lazy-r1", "hi"),
            timeout=10.0,
        )
        assert result["status"] == "completed"

        await asyncio.wait_for(worker.stop(), timeout=5.0)
        assert worker.state == WorkerState.STOPPED

        return result

    result = asyncio.run(run())
    assert result["status"] == "completed"


# ── Test 8: restart failed attempts no leak (M1) ────────────────────────


#: Sprawdzenie wycieku procesu czyta `/proc/<pid>` (Linux). Na innej platformie
#: test jest pomijany zamiast udawać, że procesy zostały zreapowane.
_REQUIRES_PROC = pytest.mark.skipif(
    sys.platform != "linux",
    reason="process-leak check reads /proc/<pid> (Linux only); no portable equivalent here",
)


@_REQUIRES_PROC
def test_restart_failed_attempts_no_leak(tmp_path: Path) -> None:
    """Proces żyje, ale NIE odpowiada na ping (accept_timeout=0.15);
    worker po max_restarts restartach → DEAD; bridge=None;
    wszystkie procesy (initial + restarts) zreapowane (nie żyją w /proc)."""
    pidfile = tmp_path / "pids.txt"
    # Napiszemy skrypt do pliku (inline `-c` ma problemy z escaped \n)
    sleep_script = tmp_path / "sleep_pid.py"
    sleep_script.write_text(
        "import os, sys, time\n"
        "with open(sys.argv[1], 'a') as f:\n"
        "    f.write(str(os.getpid()) + chr(10))\n"
        "time.sleep(60)\n"
    )
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="n1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=[sys.executable, str(sleep_script), str(pidfile)],
        accept_timeout=0.15,
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> None:
        # start() nie rzuca — ping timeout → CRASHED, nadzorca startuje
        await worker.start()
        assert worker.state == WorkerState.CRASHED

        # ensure_ready powinien wyczerpać restarty → DEAD
        with pytest.raises(WorkerDeadError) as exc_info:
            await asyncio.wait_for(
                worker.ensure_ready(timeout=4.0),
                timeout=6.0,
            )
        assert exc_info.value.session_id == "n1"

        assert worker.state == WorkerState.DEAD
        assert worker.bridge is None

        # Daj nadzorcy szansę na zamknięcie
        await asyncio.sleep(0.2)

        # Odczytaj pisy PID z pidfile
        pids_text = pidfile.read_text().strip()
        pids = [int(p) for p in pids_text.splitlines() if p.strip()]
        assert len(pids) >= 3, f"Oczekiwano ≥3 PID (initial+2 restarts), dostano {len(pids)}"

        # Każdy proces powinien być martwy (nie żyje w /proc)
        for pid in pids:
            assert not Path(f"/proc/{pid}").exists(), (
                f"Wyciek procesu: PID={pid} nadal żyje w /proc"
            )

    asyncio.run(run())


# ── Test 9: stop → start restores supervision (M3) ─────────────────────


def test_stop_then_start_restores_supervision(tmp_path: Path) -> None:
    """Po stop()+start() nadzór znów działa:
    crash → JobInterruptedError → ensure_ready → READY → drugi prompt completed;
    total_restarts >= 1 (kumulatywnie)."""
    flag = tmp_path / "crash.flag"
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="s1",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"] + ["--crash-flag", str(flag)],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> dict:
        # 1. start → READY
        await worker.start()
        assert worker.state == WorkerState.READY

        # 2. stop → STOPPED, _stopping=True
        await worker.stop()
        assert worker.state == WorkerState.STOPPED

        # 3. start() → resetuje _stopping=False, znowu READY
        await worker.start()
        assert worker.state == WorkerState.READY

        # 4. prompt → crash-flag istnieje, fake_one exituje z 3
        with pytest.raises(JobInterruptedError):
            await worker.run_prompt("s1-r1", "crash me")

        # 5. ensure_ready → nadzorca restartuje, nowy proces (flag istnieje)
        await worker.ensure_ready(timeout=3.0)
        assert worker.state == WorkerState.READY

        # 6. drugi prompt → happy path, completed
        result = await worker.run_prompt("s1-r2", "after crash")
        assert result["status"] == "completed"

        # 7. total_restarts kumulatywnie > 0
        assert worker.total_restarts >= 1, (
            f"Oczekiwano total_restarts>=1, dostano {worker.total_restarts}"
        )

        await worker.stop()
        return result

    result = asyncio.run(run())
    assert result["status"] == "completed"
    assert worker.total_restarts >= 1


# ── Test 10: verify liveness after kill (race fix) ──────────────────────


def test_ensure_ready_verifies_liveness_after_kill(tmp_path: Path) -> None:
    """Ping w ensure_ready wykrywa martwy proces natychmiast (race fix).

    Worker happy → start → kill -9 pid → ensure_ready → READY (nowy pid);
    run_prompt → completed. BEZ poprawki — ping nie sprawdza _running,
    ensure_ready fast-path zwraca od razu, run_prompt pisze do martwego
    procesu → ProcessDiedError zamiast doczekać restartu nadzorcy.
    """
    cwd = tmp_path / "ws"
    home = tmp_path / "home"

    worker = SessionWorker(
        session_id="lv",
        cwd=cwd,
        one_home_dir=home,
        rpc_command=_RPC_CMD + ["happy"],
        max_restarts=3,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    async def run() -> dict:
        await worker.start()
        assert worker.state == WorkerState.READY
        old_pid = worker.pid
        assert old_pid is not None

        # Ubij proces — BEZ żadnego czekania
        os.kill(old_pid, 9)

        # ensure_ready: ping liveness wykryje śmierć → CRASHED →
        # nadzorca restartuje → READY (nowy pid)
        await asyncio.wait_for(
            worker.ensure_ready(timeout=3.0),
            timeout=5.0,
        )
        assert worker.state == WorkerState.READY
        new_pid = worker.pid
        assert new_pid is not None
        assert new_pid != old_pid

        # run_prompt → completed na nowym procesie
        result = await worker.run_prompt("lv-r1", "after kill")
        assert result["status"] == "completed"

        await worker.stop()
        return result

    result = asyncio.run(run())
    assert result["status"] == "completed"
