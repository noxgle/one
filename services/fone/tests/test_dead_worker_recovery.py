"""Testy dla martwego workera sesji: podmiana i powrót sesji do pracy.

Tło (awaria na żywo): worker, który wyczerpał próby restartu, zostaje w stanie
``DEAD`` na zawsze — ``ensure_ready()`` zgłasza ``WorkerDeadError`` i nigdy więcej
nie spawnuje procesu. Każdy następny job tej sesji kończył się ``upstream_error``
z komunikatem ``Worker dead after 5 attempts`` aż do restartu procesu FONE, więc
sesja była bezpowrotnie martwa, nawet gdy przyczyna crashu zniknęła.

Pokrycie:
- ``_worker_for_job`` podmienia martwego workera na świeżego i zatrzymuje starego,
- sesja po podmianie realnie wykonuje prompt (nowy proces ``one``),
- podmiana następuje raz: kolejne joby używają tego samego zdrowego workera,
- przez HTTP: ``POST /v1/sessions/{id}/prompts`` kończy się ``succeeded``,
  a nie ``upstream_error``.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_session_control import build_session_control_router
from fone.api_sessions import build_sessions_router
from fone.errors import CODE_WORKER_UNAVAILABLE, install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager, _dead_worker_message
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker, WorkerDeadError, WorkerState

FAKE_ONE = Path(__file__).with_name("fake_one.py")

#: Obwiednia fake `one`: zlicza spawny procesu i deleguje do fake'a.
COUNTER_SCRIPT = (
    "import os, subprocess, sys\n"
    "with open(os.environ['FONE_SPAWN_COUNT_FILE'], 'a', encoding='utf-8') as f:\n"
    "    f.write('spawn' + chr(10))\n"
    "os.execv(sys.executable, [sys.executable, os.environ['FONE_FAKE_ONE'], *sys.argv[1:]])\n"
)

#: Proces, który nigdy nie odpowiada na ping liveness → DEAD po max_restartach.
UNRESPONSIVE_SCRIPT = "import sys, time\ntime.sleep(120)\n"


def _counter_script(tmp_path: Path) -> Path:
    path = tmp_path / "counting_one.py"
    path.write_text(COUNTER_SCRIPT, encoding="utf-8")
    return path


def _spawn_count(counter_file: Path) -> int:
    if not counter_file.exists():
        return 0
    return len([line for line in counter_file.read_text(encoding="utf-8").splitlines() if line])


@contextmanager
def _spawn_counter(counter_file: Path) -> Iterator[None]:
    """Ustaw środowisko, którego potrzebuje obwiednia zliczająca spawny."""
    previous_file = os.environ.get("FONE_SPAWN_COUNT_FILE")
    previous_fake = os.environ.get("FONE_FAKE_ONE")
    os.environ["FONE_SPAWN_COUNT_FILE"] = str(counter_file)
    os.environ["FONE_FAKE_ONE"] = str(FAKE_ONE)
    try:
        yield
    finally:
        for name, value in (
            ("FONE_SPAWN_COUNT_FILE", previous_file),
            ("FONE_FAKE_ONE", previous_fake),
        ):
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _healthy_worker(
    info, counter: Path, session_file: Path, one_home: Path
) -> SessionWorker:
    return SessionWorker(
        info.session_id,
        info.cwd,
        one_home,
        rpc_command=[
            sys.executable,
            str(counter),
            "--scenario",
            "happy",
            "--session",
            str(session_file),
        ],
    )


def _dead_worker(session_id: str, cwd: Path, one_home: Path) -> SessionWorker:
    """Worker realnie doprowadzony do DEAD: proces pada przy starcie."""
    return SessionWorker(
        session_id,
        cwd,
        one_home,
        rpc_command=[sys.executable, str(FAKE_ONE), "--scenario", "happy", "--exit-now"],
        max_restarts=1,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )


# ── Test 1: podmiana w warstwie domenowej ────────────────────────────────


def test_dead_worker_is_replaced_and_session_works_again(tmp_path: Path) -> None:
    """DEAD worker → następny job dostaje świeżego workera, prompt kończy się sukcesem."""
    counter_file = tmp_path / "spawns.txt"
    counter = _counter_script(tmp_path)
    dead_script = tmp_path / "unresponsive_one.py"
    dead_script.write_text(UNRESPONSIVE_SCRIPT, encoding="utf-8")

    registry = SessionRegistry(tmp_path)
    info = registry.create("martwa-sesja")
    one_home = tmp_path / "one-home"

    made: list[SessionWorker] = []

    def factory(session_info) -> SessionWorker:
        if not made:
            # Pierwszy worker nigdy nie przeżyje pingu liveness → DEAD.
            worker = SessionWorker(
                session_info.session_id,
                session_info.cwd,
                one_home,
                rpc_command=[sys.executable, str(dead_script)],
                accept_timeout=0.2,
                max_restarts=1,
                restart_base_delay=0.02,
                restart_max_delay=0.05,
            )
        else:
            worker = _healthy_worker(
                session_info, counter, tmp_path / "session.jsonl", one_home
            )
        made.append(worker)
        return worker

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=one_home,
        worker_factory=factory,
    )

    async def run() -> None:
        # 1. Wypadek: worker wyczerpuje próby restartu → DEAD.
        dead = manager._make_worker(info)
        manager._workers[info.session_id] = dead
        with pytest.raises(WorkerDeadError):
            await asyncio.wait_for(dead.ensure_ready(timeout=5.0), timeout=10.0)
        assert dead.state is WorkerState.DEAD

        # 2. Kolejne użycie workera na potrzeby joba nie dziedziczy martwego wpisu.
        fresh = await manager._worker_for_job(info)
        assert fresh is not dead
        assert manager._workers[info.session_id] is fresh

        # 3. Martwy worker został zatrzymany (bez osieroconego procesu i mostu).
        assert dead.state is WorkerState.STOPPED
        assert dead.bridge is None

        # 4. Podmiana nie spawnuje procesu — robi to worker przy pierwszej turze.
        result = await fresh.run_prompt("r1", "hello")
        assert result.get("status") == "completed"

        # 5. Kolejne joby używają tego samego zdrowego workera (jedno zastąpienie).
        again = await manager._worker_for_job(info)
        assert again is fresh
        assert (await again.run_prompt("r2", "hello again")).get("status") == "completed"

        # Porządek: żadne z testów domenowych nie zostawia żywego procesu fake `one`
        # w pulpie — inne testy FONE liczą procesy po `/proc/*/cmdline`.
        await fresh.stop()
        await dead.stop()

    with _spawn_counter(counter_file):
        asyncio.run(run())

    assert _spawn_count(counter_file) == 1


# ── Test 2: martwy wpis niereagujący na nic — ścieżka domenowa bez spawnu ─


def test_healthy_worker_is_reused_without_replacement(tmp_path: Path) -> None:
    """Worker w stanie READY/STOPPED NIE jest podmieniany (brak niepotrzebnych spawnów)."""
    counter_file = tmp_path / "spawns.txt"
    counter = _counter_script(tmp_path)
    registry = SessionRegistry(tmp_path)
    info = registry.create("zdrowa-sesja")
    one_home = tmp_path / "one-home"

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=one_home,
        worker_factory=lambda session_info: _healthy_worker(
            session_info, counter, tmp_path / "session.jsonl", one_home
        ),
    )

    async def run() -> None:
        first = await manager._worker_for_job(info)
        assert (await first.run_prompt("r1", "hello")).get("status") == "completed"
        assert first.state is WorkerState.READY

        # STOPPED (po eksmisji) też nie jest podmieniany — resume z session_path.
        await first.stop()
        assert first.state is WorkerState.STOPPED
        assert await manager._worker_for_job(info) is first
        assert (await first.run_prompt("r2", "hello again")).get("status") == "completed"
        await first.stop()

    with _spawn_counter(counter_file):
        asyncio.run(run())

    assert _spawn_count(counter_file) == 2


# ── Test 3: ścieżka HTTP ─────────────────────────────────────────────────


@contextmanager
def _client(tmp_path: Path) -> Iterator[tuple[TestClient, JobManager, SessionRegistry, Path]]:
    """Aplikacja testowa: sesje + joby na fake `one` zliczającym spawny."""
    counter_file = tmp_path / "spawns.txt"
    counter = _counter_script(tmp_path)
    registry = SessionRegistry(tmp_path)
    one_home = tmp_path / "one-home"

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=one_home,
        worker_factory=lambda info: _healthy_worker(
            info, counter, info.cwd / "session.jsonl", one_home
        ),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_jobs_router(manager))
    app.include_router(
        build_session_control_router(
            registry,
            get_worker=manager.get_worker,
            get_or_create_worker=manager.get_or_create_worker,
        )
    )

    with _spawn_counter(counter_file):
        with TestClient(app) as client:
            yield client, manager, registry, counter_file


def _wait(client: TestClient, job_id: str) -> dict:
    for _ in range(200):
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.05)
    raise AssertionError("job nie zakończył się")


def test_job_succeeds_after_dead_worker_replacement(tmp_path: Path) -> None:
    """Sesja z martwym workerem w pulpie: prompt kończy się succeeded, nie upstream_error."""
    with _client(tmp_path) as (client, manager, registry, counter_file):
        session_id = client.post("/v1/sessions", json={"name": "powrot"}).json()["session_id"]

        # Otrucie pulpitu: martwy worker (realny DEAD, bez spawnu licznika).
        info = registry.get(session_id)
        dead_worker = _dead_worker(session_id, info.cwd, tmp_path / "one-home")
        with pytest.raises(WorkerDeadError):
            asyncio.run(dead_worker.ensure_ready(timeout=5.0))
        assert dead_worker.state is WorkerState.DEAD
        manager._workers[session_id] = dead_worker

        # Historia przed podmianą: martwy worker nie obsługuje sesji.
        history_before = client.get(f"/v1/sessions/{session_id}/messages")

        job_id = client.post(
            f"/v1/sessions/{session_id}/prompts",
            json={"message": "jedno zdanie"},
        ).json()["job_id"]
        data = _wait(client, job_id)

        assert data["status"] == "succeeded", data
        assert data.get("error_code") is None, data
        assert data.get("result_text")
        assert _spawn_count(counter_file) == 1
        assert manager._workers[session_id] is not dead_worker

        # Drugi prompt: ten sam zdrowy worker, brak drugiej podmiany.
        second = client.post(
            f"/v1/sessions/{session_id}/prompts",
            json={"message": "następne zdanie"},
        ).json()["job_id"]
        assert _wait(client, second)["status"] == "succeeded"
        assert _spawn_count(counter_file) == 1

        # Historia sesji działa po podmianie (przed nią worker był martwy → 409).
        assert history_before.status_code == 409, history_before.json()
        history = client.get(f"/v1/sessions/{session_id}/messages")
        assert history.status_code == 200, history.json()
        assert history.json()["messages"]


def test_unknown_session_still_404(tmp_path: Path) -> None:
    """Sanity: podmiana workera nie maskuje 404 dla nieznanej sesji."""
    with _client(tmp_path) as (client, _manager, _registry, _counter):
        resp = client.post("/v1/sessions/deadbeefdeadbeefdeadbeefdeadbeef/prompts", json={"message": "x"})
        assert resp.status_code == 404


# ── Diagnostyka martwego workera: kod błędu i przyczyna (issue #58) ───────

#: Proces, który loguje przyczynę na stderr i pada — czyli crash-loop bez szansy
#: na ping liveness. Dokładnie ksztalt awarii z issue #58 (`KeyError: 'id'`).
CRASH_SCRIPT = (
    "import sys, time\n"
    "print(\"Traceback (most recent call last):\", file=sys.stderr, flush=True)\n"
    "print(\"KeyError: 'id'\", file=sys.stderr, flush=True)\n"
    "time.sleep(0.05)\n"
    "sys.exit(1)\n"
)


def _crash_script(tmp_path: Path) -> Path:
    path = tmp_path / "crashing_one.py"
    path.write_text(CRASH_SCRIPT, encoding="utf-8")
    return path


@contextmanager
def _crash_client(tmp_path: Path) -> Iterator[tuple[TestClient, JobManager, SessionRegistry]]:
    """Aplikacja testowa, w której worker sesji realnie wpada w crash-loop."""
    crash = _crash_script(tmp_path)
    registry = SessionRegistry(tmp_path)
    one_home = tmp_path / "one-home"

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            one_home,
            resume_session_path=info.session_path,
            rpc_command=[sys.executable, str(crash)],
            accept_timeout=0.4,
            command_timeout=1.0,
            max_restarts=1,
            restart_base_delay=0.02,
            restart_max_delay=0.05,
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=one_home,
        worker_factory=factory,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_jobs_router(manager))
    app.include_router(
        build_session_control_router(
            registry,
            get_worker=manager.get_worker,
            get_or_create_worker=manager.get_or_create_worker,
        )
    )

    with TestClient(app) as client:
        yield client, manager, registry


def test_dead_worker_job_reports_worker_unavailable_with_cause(tmp_path: Path) -> None:
    """Job po crash-loopie: `worker_unavailable` + prawdziwa przyczyna w komunikacie.

    Wcześnie: `upstream_error` + `Worker dead after N attempts` — przyczyna tylko
    w logu `DEBUG`. Teraz operator widzi `KeyError: 'id'` w API (issue #58).
    """
    with _crash_client(tmp_path) as (client, manager, _registry):
        session_id = client.post("/v1/sessions", json={"name": "crash"}).json()["session_id"]

        job_id = client.post(
            f"/v1/sessions/{session_id}/prompts",
            json={"message": "cokolwiek"},
        ).json()["job_id"]
        data = _wait(client, job_id)

        assert data["status"] == "failed", data
        assert data["error"]["code"] == CODE_WORKER_UNAVAILABLE, data
        message = data["error"]["message"]
        assert "Worker dead after" in message, message
        assert "KeyError: 'id'" in message, message

        # Awaria agenta nie udaje awarii providera.
        assert manager.model_health()["reachable"] is None

        # Sterowanie sesją na martwym workerze: ten sam kod, nie generyczny 409.
        steer = client.post(f"/v1/sessions/{session_id}/steer", json={"message": "x"})
        assert steer.status_code == 409, steer.json()
        assert steer.json()["error"]["code"] == CODE_WORKER_UNAVAILABLE, steer.json()


def test_worker_dead_error_carries_the_process_cause(tmp_path: Path) -> None:
    """`WorkerDeadError` niesie przyczynę zgonu: exit code, ogon stderr, primary_cause."""
    crash = _crash_script(tmp_path)
    registry = SessionRegistry(tmp_path)
    info = registry.create("przyczyna")
    worker = SessionWorker(
        info.session_id,
        info.cwd,
        tmp_path / "one-home",
        rpc_command=[sys.executable, str(crash)],
        accept_timeout=0.4,
        command_timeout=1.0,
        max_restarts=1,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )

    with pytest.raises(WorkerDeadError) as exc_info:
        asyncio.run(worker.ensure_ready(timeout=10.0))

    error = exc_info.value
    assert error.cause is not None, "worker nie zapisał powodu zgonu procesu"
    assert error.stderr_tail(), error
    assert error.primary_cause() == "KeyError: 'id'", list(error.stderr_tail())
    assert "KeyError: 'id'" in str(_dead_worker_message(error)), str(error)
