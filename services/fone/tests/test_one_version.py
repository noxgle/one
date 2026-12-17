"""Testy bramy wersji procesu `one` (T042, ADR-M03).

Trzy warstwy:
  * parsowanie oczekiwanej wersji i probe ``<one> --version``,
  * decyzja ``SessionWorker.start()`` — brak spawnu przy niezgodnej wersji,
  * zgłoszenie stanu w /ready (``process_pool: false`` + czytelny powód).

Bez sieci i bez wywołań providerów. Podstawiony CLI jest realistyczny:
ten sam executable obsługuje i ``--version``, i protokół JSON-lines RPC.
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import fone.main as main_module
from fone.version_gate import (
    DEFAULT_RPC_COMMAND,
    DISABLED_VERDICT,
    ENV_ONE_VERSION,
    OneVersionError,
    extract_version,
    get_version_gate,
    last_version_failure,
    parse_expected_version,
    probe_one_version,
    reset_version_gate,
    version_command_for,
    version_gate_status,
)
from fone.worker import SessionWorker, WorkerState

_FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"
_PY_FAKE_CMD = [sys.executable, str(_FAKE_ONE), "--scenario", "happy"]


def _load_fake_one_module():
    """Załaduj `tests/fake_one.py` jako moduł (to skrypt CLI, nie pakiet `fone`)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("fone_fake_one_cli", _FAKE_ONE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

#: Executable zastępujący CLI `one`: `--version` + pełny protokół fake RPC.
_ONE_SHIM = """#!/usr/bin/env python3
import runpy, sys
COUNT = {count_path!r}
if COUNT:
    import pathlib
    p = pathlib.Path(COUNT)
    p.write_text(str(int(p.read_text()) + 1))
if "--version" in sys.argv:
    sys.stdout.write({version!r})
    sys.exit({version_code})
sys.argv[0] = {fake!r}
runpy.run_path({fake!r}, run_name="__main__")
"""


@pytest.fixture(autouse=True)
def _clean_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Izolacja bramy: pusty env i brak memoizowanych werdyktów w każdym teście."""
    monkeypatch.delenv(ENV_ONE_VERSION, raising=False)
    reset_version_gate()
    yield
    reset_version_gate()


def _write_one_shim(
    tmp_path: Path,
    version: str,
    *,
    version_code: int = 0,
    count_path: Path | None = None,
    name: str = "one",
) -> Path:
    """Zapisz executable `one` z podstawioną wersją i protokołem fake RPC."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / name
    shim.write_text(
        _ONE_SHIM.format(
            version=f"one-agent {version}\n",
            version_code=version_code,
            count_path=str(count_path) if count_path else "",
            fake=str(_FAKE_ONE),
        ),
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim


# ── Warstwa 1: parsowanie i probe ────────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("0.1.178", "0.1.178"),
        (" 0.1.178 ", "0.1.178"),
    ],
)
def test_expected_version_empty_disables_gate(raw: str | None, expected: str | None) -> None:
    assert parse_expected_version(raw) == expected


@pytest.mark.parametrize("raw", ["0.1", "1", "0.1.178.4", "latest", ">=0.1.178", "0.1.x"])
def test_malformed_expected_version_is_rejected(raw: str) -> None:
    """Literówka w konfiguracji nie może dać milczącej, nieskutecznej bramy."""
    with pytest.raises(OneVersionError) as exc:
        parse_expected_version(raw)
    assert "not a full x.y.z version" in str(exc.value)
    assert raw in str(exc.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("one-agent 0.1.178", "0.1.178"),
        ("one 0.1.178 (python 3.12)", "0.1.178"),
        ("version: 1.0.2", "1.0.2"),
        ("no version here", None),
        ("", None),
        (None, None),
    ],
)
def test_extract_version_from_cli_text(text: str | None, expected: str | None) -> None:
    assert extract_version(text) == expected


def test_version_command_uses_the_spawn_executable() -> None:
    """Probe pyta ten sam binary co spawn — nie inny, przypadkowy `one` z PATH."""
    assert version_command_for(None) == ["one", "--version"]
    assert version_command_for(["one", "--mode", "rpc"]) == ["one", "--version"]
    assert version_command_for(["/usr/local/bin/one", "--mode", "rpc"]) == [
        "/usr/local/bin/one",
        "--version",
    ]
    assert version_command_for(["/app/tests/fake_one.py", "--scenario", "happy"]) == [
        "/app/tests/fake_one.py",
        "--version",
    ]
    # Spawn przez interpreter Pythona: `python --version` to wersja Pythona, nie
    # agenta — probe musi pytać ten sam interpreter + ten sam skrypt.
    assert version_command_for(["python", "/app/tests/fake_one.py", "--scenario", "happy"]) == [
        "python",
        "/app/tests/fake_one.py",
        "--version",
    ]
    assert version_command_for([sys.executable, str(_FAKE_ONE), "--scenario", "happy"]) == [
        sys.executable,
        str(_FAKE_ONE),
        "--version",
    ]
    # Interpreter bez skryptu (.py) pozostaje zwykłym probe executables.
    assert version_command_for(["python3", "-m", "fone"]) == ["python3", "--version"]
    # Pusta komenda / pusty executable => domyślny binary z PATH.
    assert version_command_for([]) == ["one", "--version"]
    assert version_command_for([""]) == ["one", "--version"]
    assert version_command_for(None) == ["one", "--version"]
    assert DEFAULT_RPC_COMMAND[:1] == ("one",)


def test_probe_reads_version_from_substituted_cli(tmp_path: Path) -> None:
    shim = _write_one_shim(tmp_path, "0.1.178")
    assert probe_one_version([str(shim), "--version"], timeout=10.0) == "0.1.178"


def test_probe_returns_none_when_cli_is_missing(tmp_path: Path) -> None:
    assert probe_one_version([str(tmp_path / "absent-one"), "--version"], timeout=10.0) is None


def test_probe_survives_failing_cli(tmp_path: Path) -> None:
    """Niezgodny exit code CLI nie podnosi wyjątku — oceny dokonuje gate."""
    shim = _write_one_shim(tmp_path, "0.1.178", version_code=7)
    assert probe_one_version([str(shim), "--version"], timeout=10.0) == "0.1.178"


def test_probe_extracts_only_the_version_not_the_raw_cli_output(tmp_path: Path) -> None:
    """Output obcego CLI nie trafia do logów ani odpowiedzi API w całości."""
    shim = _write_one_shim(tmp_path, "0.1.178 api_key=supersecret")
    assert probe_one_version([str(shim), "--version"], timeout=10.0) == "0.1.178"


def test_probe_uses_rpc_command_and_never_launches_rpc(tmp_path: Path) -> None:
    """Probe nie odpala trybu RPC: nie czeka na stdin, kończy się od razu."""
    shim = _write_one_shim(tmp_path, "0.1.178")
    gate = get_version_gate([str(shim), "--mode", "rpc"])
    assert gate.version_command == [str(shim), "--version"]
    assert probe_one_version(gate.version_command, timeout=10.0) == "0.1.178"


# ── Warstwa 2: gate jako obiekt współdzielony ────────────────────────────


def test_gate_is_disabled_when_env_is_empty() -> None:
    """Brama wyłączona: zero subprocessów, zachowanie identyczne jak przed migracją."""
    gate = get_version_gate(_PY_FAKE_CMD)
    assert gate.expected is None
    verdict = gate.verify()
    assert verdict is DISABLED_VERDICT
    assert verdict.ok and not verdict.enabled
    assert gate.blocked_verdict() is None
    assert last_version_failure() is None


def test_gate_accepts_matching_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    shim = _write_one_shim(tmp_path, "0.1.178")
    gate = get_version_gate([str(shim), "--mode", "rpc"])
    verdict = gate.verify()
    assert verdict.ok
    assert verdict.expected == "0.1.178"
    assert verdict.actual == "0.1.178"
    assert gate.blocked_verdict() is None


def test_gate_rejects_mismatched_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.200")
    shim = _write_one_shim(tmp_path, "0.1.162")
    gate = get_version_gate([str(shim), "--mode", "rpc"])

    with pytest.raises(OneVersionError) as exc:
        gate.verify()

    message = str(exc.value)
    assert "one version mismatch" in message
    assert "0.1.162" in message and "0.1.200" in message
    assert "FONE_ONE_VERSION" in message

    # Ten sam werdykt jest dostępny bez ponownego probe (dla /ready i workera).
    blocked = gate.blocked_verdict()
    assert blocked is not None
    assert not blocked.ok
    assert blocked.actual == "0.1.162"
    assert last_version_failure() is blocked


def test_gate_rejects_missing_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    gate = get_version_gate([str(tmp_path / "absent" / "one"), "--mode", "rpc"])
    with pytest.raises(OneVersionError) as exc:
        gate.verify()
    assert "is unavailable" in str(exc.value)
    assert "install one-agent" in str(exc.value)


def test_gate_probes_once_for_many_workers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Wielu workerów = jeden probe. Shim liczy wywołania `--version` w pliku."""
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    counter = tmp_path / "version-calls"
    counter.write_text("0", encoding="utf-8")
    shim = _write_one_shim(tmp_path, "0.1.178", count_path=counter)

    for _ in range(4):
        gate = get_version_gate([str(shim), "--mode", "rpc"])
        gate.verify()
        assert gate.blocked_verdict() is None

    assert counter.read_text(encoding="utf-8") == "1"


def test_gate_status_never_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """/status nie może uruchamiać subprocessa: raportuje tylko stan zapamiętany."""
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    shim = _write_one_shim(tmp_path, "0.1.178", count_path=None)

    status = version_gate_status([str(shim), "--mode", "rpc"])
    assert status == {
        "enabled": True,
        "expected": "0.1.178",
        "actual": None,
        "ok": True,
        "checked": False,
        "error": None,
    }


def test_gate_status_reports_failure_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.200")
    shim = _write_one_shim(tmp_path, "0.1.162 api_key=supersecret")
    gate = get_version_gate([str(shim), "--mode", "rpc"])
    with pytest.raises(OneVersionError):
        gate.verify()

    status = version_gate_status([str(shim), "--mode", "rpc"])
    assert status["ok"] is False
    assert status["checked"] is True
    assert "supersecret" not in json.dumps(status)
    assert "0.1.162" in status["error"]


def test_malformed_gate_config_is_reported_clearly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Niepełny numer wersji nie daje TypeError ani tracebacku."""
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1")
    with pytest.raises(OneVersionError) as exc:
        get_version_gate(_PY_FAKE_CMD)
    assert "not a full x.y.z version" in str(exc.value)


# ── Warstwa 3: SessionWorker ─────────────────────────────────────────────


def _worker(tmp_path: Path, rpc_command: list[str]) -> SessionWorker:
    return SessionWorker(
        session_id="gate-1",
        cwd=tmp_path / "ws",
        one_home_dir=tmp_path / "home",
        rpc_command=rpc_command,
        max_restarts=2,
        restart_base_delay=0.02,
        restart_max_delay=0.05,
    )


def test_worker_start_is_unchanged_when_gate_is_disabled(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Brama wyłączona (domyślne FONE_ONE_VERSION=""): regresja zero."""

    async def run() -> dict:
        worker = _worker(tmp_path, _PY_FAKE_CMD)
        await worker.start()
        assert worker.state is WorkerState.READY
        result = await worker.run_prompt("gate-req", "Hello")
        await worker.stop()
        return result

    with caplog.at_level("INFO"):
        result = asyncio.run(run())

    assert result["status"] == "completed"
    assert result["result_text"] == "ok"
    assert "version gate" not in caplog.text


def test_worker_starts_normally_with_matching_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Zgodna wersja: pełny happy path, zero komunikatów o bramie."""
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    shim = _write_one_shim(tmp_path, "0.1.178")

    async def run() -> dict:
        worker = _worker(tmp_path, [str(shim), "--scenario", "happy"])
        await worker.start()
        assert worker.state is WorkerState.READY
        result = await worker.run_prompt("gate-req", "Hello")
        await worker.stop()
        return result

    with caplog.at_level("INFO"):
        result = asyncio.run(run())

    assert result["status"] == "completed"
    assert "version gate" not in caplog.text


def test_worker_does_not_spawn_on_version_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Niezgodna wersja: brak procesu, brak restartów, jeden czytelny log."""
    monkeypatch.setenv(ENV_ONE_VERSION, "9.9.9")
    shim = _write_one_shim(tmp_path, "0.1.162")
    rpc_command = [str(shim), "--scenario", "happy"]

    worker = _worker(tmp_path, rpc_command)
    with caplog.at_level("INFO"):
        asyncio.run(worker.start())

    assert worker.state is WorkerState.STOPPED
    assert worker.pid is None
    assert worker.bridge is None
    assert worker.restart_count == 0
    assert worker.total_restarts == 0
    # Nadzorca nie został utworzony: bez bridge'a jego pętla nie ma sensu.
    assert worker._supervise_task is None
    # Brak efektów ubocznych startu (katalogi workspace/one-home).
    assert not (tmp_path / "ws").exists()

    gate_lines = [rec.message for rec in caplog.records if "version gate" in rec.message]
    assert len(gate_lines) == 1
    assert "one version mismatch" in gate_lines[0]
    assert "0.1.162" in gate_lines[0] and "9.9.9" in gate_lines[0]
    assert "Traceback" not in caplog.text


def test_worker_does_not_spawn_when_one_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    worker = _worker(tmp_path, [str(tmp_path / "absent" / "one"), "--mode", "rpc"])

    with caplog.at_level("INFO"):
        asyncio.run(worker.start())

    assert worker.state is WorkerState.STOPPED
    assert worker.bridge is None
    assert "is unavailable" in caplog.text
    assert "Traceback" not in caplog.text


def test_blocked_gate_is_not_retried_on_repeated_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Drugi start nie spawnuje procesu i nie mnoży probe wersji."""
    monkeypatch.setenv(ENV_ONE_VERSION, "9.9.9")
    counter = tmp_path / "version-calls"
    counter.write_text("0", encoding="utf-8")
    shim = _write_one_shim(tmp_path, "0.1.162", count_path=counter)
    worker = _worker(tmp_path, [str(shim), "--scenario", "happy"])

    async def run() -> None:
        await worker.start()
        await worker.start()

    with caplog.at_level("INFO"):
        asyncio.run(run())

    # Jeden probe na proces FONE mimo dwóch prób startu i dwóch sesji.
    assert counter.read_text(encoding="utf-8") == "1"
    gate_lines = [rec.message for rec in caplog.records if "version gate" in rec.message]
    assert len(gate_lines) == 2  # po jednym logu na próbę startu
    assert worker.state is WorkerState.STOPPED


def test_gate_blocks_workers_of_other_sessions_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten sam executable spawnu => ten sam werdykt dla wielu sesji."""
    monkeypatch.setenv(ENV_ONE_VERSION, "9.9.9")
    shim = _write_one_shim(tmp_path, "0.1.162")
    rpc_command = [str(shim), "--scenario", "happy"]

    async def run() -> list:
        w1 = _worker(tmp_path / "a", rpc_command)
        w2 = _worker(tmp_path / "b", rpc_command)
        await w1.start()
        await w2.start()
        return [w1.state, w2.state, w1._supervise_task, w2._supervise_task]

    state1, state2, task1, task2 = asyncio.run(run())
    assert state1 is WorkerState.STOPPED
    assert state2 is WorkerState.STOPPED
    assert task1 is None and task2 is None


# ── Warstwa 4: /ready ────────────────────────────────────────────────────


def _fake_bridge(running: bool) -> SimpleNamespace:
    return SimpleNamespace(bridge=SimpleNamespace(_running=running))


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.delenv("FONE_API_KEYS", raising=False)
    monkeypatch.setattr(main_module.store, "ping", lambda: None)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(False))
    monkeypatch.setattr(main_module.job_manager, "model_health", lambda: {"reachable": None})
    return TestClient(main_module.app, raise_server_exceptions=False)


def test_ready_reports_gate_failure_as_process_pool_false(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "9.9.9")
    shim = _write_one_shim(tmp_path, "0.1.162")
    with pytest.raises(OneVersionError):
        get_version_gate([str(shim), "--mode", "rpc"]).verify()

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["process_pool"] is False
    reason = " ".join(body["reasons"])
    assert "one version gate" in reason
    assert "Traceback" not in reason
    # Kształt publicznego responseu /ready nie zmienił się.
    assert set(body) == {"ready", "checks", "reasons", "version"}


def test_ready_reasons_do_not_leak_secrets(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_ONE_VERSION, "9.9.9")
    shim = _write_one_shim(tmp_path, "0.1.162 api_key=supersecret")
    with pytest.raises(OneVersionError):
        get_version_gate([str(shim), "--mode", "rpc"]).verify()

    body = client.get("/ready").json()

    assert "supersecret" not in json.dumps(body)


def test_ready_keeps_generic_reason_without_gate_failure(client: TestClient) -> None:
    """Bez bramy / bez probe: powód identyczny jak przed zmianą."""
    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["reasons"] == ["process_pool: one process is not running"]


# ── Warstwa 5: układ obrazu Docker (fake `one` spawnowany przez interpreter) ──


def test_fake_one_answers_version_probe() -> None:
    """Fake CLI musi odpowiadać na probe bramy — bez tego worker nie startuje."""
    fake_module = _load_fake_one_module()
    version = fake_module.fake_one_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), version
    proc = subprocess.run(
        [sys.executable, str(_FAKE_ONE), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert extract_version(proc.stdout) == version


def test_worker_starts_under_gate_with_python_launcher_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Układ obrazu: `FONE_ONE_VERSION` z ENV obrazu + spawn `python fake_one.py`.

    W kontenerze testowym `fone:integration-test` ENV obrazu ustawia bramę na
    wersję `one-agent` zainstalowaną w obrazie, a testy spawnują fake przez
    interpreter. Brama musi wtedy porównać wersję zgłaszaną przez fake, a nie
    wersję interpretera — inaczej żaden worker nie wystartuje.
    """
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    monkeypatch.setenv("FAKE_ONE_VERSION", "0.1.178")
    reset_version_gate()

    async def run() -> dict:
        worker = _worker(tmp_path, _PY_FAKE_CMD)
        await worker.start()
        assert worker.state is WorkerState.READY
        result = await worker.run_prompt("launcher-req", "Hello")
        await worker.stop()
        return result

    with caplog.at_level("INFO"):
        result = asyncio.run(run())

    assert result["status"] == "completed"
    assert "version gate" not in caplog.text


def test_python_launcher_gate_still_blocks_a_wrong_fake_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brama nie jest obce bypassem: fake z inną wersją nadal blokuje start."""
    monkeypatch.setenv(ENV_ONE_VERSION, "0.1.178")
    monkeypatch.setenv("FAKE_ONE_VERSION", "0.1.162")
    reset_version_gate()

    with pytest.raises(OneVersionError) as exc:
        get_version_gate(_PY_FAKE_CMD).verify()

    assert "one version mismatch" in str(exc.value)
    assert "0.1.162" in str(exc.value) and "0.1.178" in str(exc.value)
