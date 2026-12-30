"""Handshake protokołu RPC ONE (`get_protocol_info`) po stronie FONE (T043).

Sprawdza trzy rzeczy naraz:
  * kształt ramki `get_protocol_info` przez realny subprocess (`fake_one.py`) —
    dokładnie tak, jak konsumuje ją `fone/rpc_bridge.py`,
  * ocenę werdyktu (`ok` / `mismatch` / `unsupported`) w `fone/protocol_handshake.py`,
  * **brak blokady workera**: niedopasowanie protokołu ani build ONE bez
    handshake'u nie zmienia stanu workera, nie zatrzymuje joba i nie rusza
    bramy wersji (`fone/version_gate.py`, ADR-M03 pozostaje nietknięta).

Bez sieci i bez providerów.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import re
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import fone.main as main_module
from fone.models import RpcCommand, RpcResponse, parse_rpc_line
from fone.protocol_handshake import (
    FONE_REQUIRED_COMMANDS,
    FONE_SUPPORTED_PROTOCOL_VERSION,
    HANDSHAKE_METRIC_NAMES,
    HANDSHAKE_STATES,
    STATE_DISABLED,
    STATE_MISMATCH,
    STATE_NOT_QUERIED,
    STATE_OK,
    STATE_UNSUPPORTED,
    evaluate_protocol_info,
    last_protocol_handshake,
    protocol_handshake_metric_lines,
    protocol_handshake_status,
    record_protocol_handshake,
    reset_protocol_handshake,
)
from fone.rpc_bridge import OneRPCBridge, ProcessDiedError
from fone.version_gate import reset_version_gate
from fone.worker import SessionWorker, WorkerState

_FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"
_FONE_ROOT = Path(__file__).resolve().parents[1]

#: Marker niezgodności kontraktu — ten sam język co w testach T040.
_DRIFT = "protokół dryfował — zobacz services/fone/docs/RPC_USAGE.md (T005/T043) i ADR-001"


def _cmd(scenario: str, *extra: str) -> list[str]:
    return [sys.executable, str(_FAKE_ONE), "--scenario", scenario, *extra]


async def _bridge(rpc_command: list[str], tmp_path: Path) -> OneRPCBridge:
    bridge = OneRPCBridge(
        command_timeout=10.0,
        accept_timeout=5.0,
        text_fetch_timeout=5.0,
        rpc_command=rpc_command,
        cwd=tmp_path,
        env={"ONE_CODING_AGENT_DIR": str(tmp_path / "one-home")},
        log_tag="handshake",
    )
    await bridge.start()
    return bridge


def _handshake_frame(rpc_command: list[str], tmp_path: Path) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        bridge = await _bridge(rpc_command, tmp_path)
        try:
            return await bridge.send_command(
                RpcCommand(id="h1", type="get_protocol_info")
            )
        finally:
            await bridge.stop()

    return asyncio.run(run())


# ── Kontrakt ramki (realny subprocess) ────────────────────────────────────


def test_get_protocol_info_frame_shape(tmp_path: Path) -> None:
    """`get_protocol_info` = ramka `response` z korelacją `id` i obiektem `data`."""
    frame = _handshake_frame(_cmd("happy"), tmp_path)
    assert frame.get("id") == "h1", f"{_DRIFT}: handshake nie skorelował id: {frame}"
    assert frame.get("type") == "response", f"{_DRIFT}: nieoczekiwany typ ramki: {frame}"
    assert frame.get("command") == "get_protocol_info", f"{_DRIFT}: złe command: {frame}"
    assert frame.get("success") is True, f"{_DRIFT}: handshake odrzucony: {frame}"
    data = frame["data"]
    for key in (
        "protocolVersion",
        "minProtocolVersion",
        "maxProtocolVersion",
        "oneVersion",
        "capabilities",
    ):
        assert key in data, f"{_DRIFT}: brak pola {key!r} w data: {sorted(data)}"
    assert isinstance(data["protocolVersion"], int), f"{_DRIFT}: protocolVersion nie int"
    assert isinstance(data["capabilities"], list), f"{_DRIFT}: capabilities nie lista"
    assert data["minProtocolVersion"] <= data["protocolVersion"] <= data["maxProtocolVersion"]
    assert re.match(r"^\d+\.\d+\.\d+$", data["oneVersion"]), (
        f"{_DRIFT}: oneVersion nie jest x.y.z: {data['oneVersion']!r}"
    )
    # Ramka musi się dać sparsować modelem mostu (extra="allow" nie maskuje braków).
    parsed = parse_rpc_line(json.dumps(frame))
    assert isinstance(parsed, RpcResponse)


def test_get_protocol_info_advertises_the_fone_command_catalog(tmp_path: Path) -> None:
    """Komendy, które FONE realnie wysyła, muszą być zadeklarowane przez stronę ONE."""
    data = _handshake_frame(_cmd("happy"), tmp_path)["data"]
    advertised = set(data["capabilities"])
    missing = FONE_REQUIRED_COMMANDS - advertised
    assert not missing, (
        f"{_DRIFT}: one nie deklaruje komend używanych przez FONE: {sorted(missing)}"
    )
    assert "get_protocol_info" in advertised, (
        f"{_DRIFT}: handshake nie deklaruje samego siebie"
    )
    assert data["protocolVersion"] == FONE_SUPPORTED_PROTOCOL_VERSION, (
        f"{_DRIFT}: fone mówi protocol {FONE_SUPPORTED_PROTOCOL_VERSION}, "
        f"one zgłasza {data['protocolVersion']}"
    )


def test_protocol_info_does_not_disturb_the_turn_flow(tmp_path: Path) -> None:
    """Handshake w środku tury nie psuje bariery `wait_for_idle` ani korelacji."""

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            handshake = await bridge.send_command(
                RpcCommand(id="h1", type="get_protocol_info")
            )
            result = await bridge.run_prompt("req-1", "odpowiedz jednym slowem: ok")
            return handshake, result
        finally:
            await bridge.stop()

    handshake, result = asyncio.run(run())
    assert handshake["success"] is True
    assert result["status"] == "completed", f"{_DRIFT}: tura zepsuta przez handshake: {result}"
    assert result["result_text"] == "ok"


# ── Ocena werdyktu ────────────────────────────────────────────────────────


def _ok_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "protocolVersion": 1,
        "minProtocolVersion": 1,
        "maxProtocolVersion": 1,
        "oneVersion": "0.1.178",
        "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}),
    }
    data.update(overrides)
    return {"id": "h1", "type": "response", "command": "get_protocol_info", "success": True, "data": data}


@pytest.fixture(autouse=True)
def _clean_handshake_state() -> Any:
    """Werdykt i liczniki są procesowe — testy nie mogą po sobie dziedziczyć stanu."""
    reset_protocol_handshake()
    yield
    reset_protocol_handshake()


def test_evaluate_accepts_matching_handshake() -> None:
    verdict = evaluate_protocol_info(_ok_payload())
    assert verdict.state == STATE_OK
    assert verdict.error is None
    assert verdict.one_protocol_version == 1
    assert verdict.capability_count == len(FONE_REQUIRED_COMMANDS) + 1
    assert verdict.missing_commands == ()
    assert verdict.one_version == "0.1.178"


def test_evaluate_reports_protocol_range_mismatch() -> None:
    verdict = evaluate_protocol_info(_ok_payload(protocolVersion=2, minProtocolVersion=2, maxProtocolVersion=3))
    assert verdict.state == STATE_MISMATCH
    assert "protocol" in (verdict.error or "")
    assert verdict.one_protocol_version == 2
    # DTO nie może zawierać surowych ramek ani pełnej listy capabilities.
    payload = verdict.as_dict()
    assert payload["state"] == STATE_MISMATCH
    assert "capabilities" not in payload
    assert payload["foneProtocolVersion"] == FONE_SUPPORTED_PROTOCOL_VERSION
    assert payload["graphAvailable"] is None


def test_evaluate_reports_missing_required_commands() -> None:
    capabilities = sorted((FONE_REQUIRED_COMMANDS - {"steer"}) | {"get_protocol_info"})
    verdict = evaluate_protocol_info(_ok_payload(capabilities=capabilities))
    assert verdict.state == STATE_MISMATCH
    assert verdict.missing_commands == ("steer",)
    assert "steer" in (verdict.error or "")


def test_evaluate_reports_handshake_not_self_advertised() -> None:
    verdict = evaluate_protocol_info(_ok_payload(capabilities=sorted(FONE_REQUIRED_COMMANDS)))
    assert verdict.state == STATE_MISMATCH
    assert "get_protocol_info" in verdict.missing_commands


def test_evaluate_treats_rejected_command_as_unsupported() -> None:
    """Dokładnie tak starszy `one` odpowiada na nieznaną komendę (T043: nie blokuje)."""
    verdict = evaluate_protocol_info(
        {"id": "h1", "type": "response", "command": "get_protocol_info", "success": False,
         "error": "Unknown command: get_protocol_info"}
    )
    assert verdict.state == STATE_UNSUPPORTED
    assert "Unknown command" in (verdict.error or "")


@pytest.mark.parametrize(
    "payload",
    [
        {"success": True},
        {"success": True, "data": None},
        {"success": True, "data": ["not", "an", "object"]},
        {"success": True, "data": {"capabilities": []}},
        {"success": True, "data": {"protocolVersion": "1", "capabilities": ["prompt"]}},
        {"success": True, "data": {"protocolVersion": True, "capabilities": ["prompt"]}},
        "not-a-dict",
        None,
    ],
)
def test_evaluate_is_total_and_never_raises(payload: Any) -> None:
    """Każdy zdeformowany wynik jest werdyktem, nigdy wyjątkiem."""
    verdict = evaluate_protocol_info(payload)
    assert verdict.state in {STATE_OK, STATE_MISMATCH, STATE_UNSUPPORTED}
    assert verdict.state != STATE_OK


def test_verdict_is_memorized_for_status_and_metrics() -> None:
    assert last_protocol_handshake().state == STATE_NOT_QUERIED
    assert protocol_handshake_status()["state"] == STATE_NOT_QUERIED
    assert protocol_handshake_metric_lines()
    assert "fone_one_protocol_version" not in "\n".join(protocol_handshake_metric_lines()), (
        "wersja `one` nie może być meldowana, gdy handshake nie biegł"
    )
    assert "fone_protocol_handshake_age_seconds" not in "\n".join(protocol_handshake_metric_lines())

    record_protocol_handshake(_ok_payload())
    status = protocol_handshake_status()
    assert status["state"] == STATE_OK
    assert status["oneProtocolVersion"] == 1
    assert status["oneVersion"] == "0.1.178"
    assert status["missingCommands"] == []
    assert status["graphAvailable"] is False
    assert status["error"] is None

    lines = protocol_handshake_metric_lines()
    text = "\n".join(lines)
    assert f'fone_one_protocol_state{{state="{STATE_OK}"}} 1' in text
    assert 'fone_protocol_handshake_info{fone_protocol_version="1"} 1' in text
    assert 'fone_protocol_handshake_total{state="ok"} 1' in text
    assert "fone_one_protocol_version 1" in text


def test_metrics_are_valid_prometheus_lines() -> None:
    """/metrics nie może zwrócić linii, której Prometheus nie przyjmie."""
    for state in (STATE_OK, STATE_MISMATCH, STATE_UNSUPPORTED):
        record_protocol_handshake(
            {
                "success": state != STATE_OK,
                "error": "x" if state != STATE_OK else None,
                **(_ok_payload() if state == STATE_OK else {}),
            }
        )
    lines = protocol_handshake_metric_lines()
    sample_re = re.compile(
        r'^[a-z_]+(:[a-z_]+)?(\{[a-z_]+="[^"\\]*"\})? -?[0-9.]+$'
    )
    for line in lines:
        if line.startswith("#"):
            assert line.startswith("# HELP ") or line.startswith("# TYPE "), line
            continue
        assert sample_re.match(line), f"niepoprawna linia metryki: {line!r}"
    assert len(lines) == len({line for line in lines if not line.startswith("#")}) + sum(
        1 for line in lines if line.startswith("#")
    ), "duplikat próbki w /metrics"


def test_repeated_mismatch_logs_are_capped(caplog: pytest.LogCaptureFixture) -> None:
    """Restart workera z tym samym niedopasowaniem nie może zalać loga."""
    with caplog.at_level(logging.WARNING, logger="fone.protocol_handshake"):
        for _ in range(10):
            record_protocol_handshake(_ok_payload(protocolVersion=9, minProtocolVersion=9, maxProtocolVersion=9))
    warnings = [
        record for record in caplog.records
        if "protocol handshake mismatch" in record.getMessage()
    ]
    assert warnings, "niedopasowanie musi być zalogowane"
    assert len(warnings) <= 3, f"log niedopasowania nie jest limitowany: {len(warnings)}"
    assert all("NOT blocked" in record.getMessage() for record in warnings)


def test_mismatch_log_is_redacted(caplog: pytest.LogCaptureFixture) -> None:
    """Treść z procesu trafia do loga zredagowana (jak reszta diagnostyki FONE)."""
    with caplog.at_level(logging.WARNING, logger="fone.protocol_handshake"):
        record_protocol_handshake(
            {"success": True, "data": {"protocolVersion": 7, "capabilities": ["api_key=supersecret"]}}
        )
    message = "\n".join(record.getMessage() for record in caplog.records)
    assert "supersecret" not in message, f"sekret w logu handshake'u: {message}"
    assert STATE_MISMATCH in protocol_handshake_status()["state"]


# ── Worker: raportuje, nie blokuje ────────────────────────────────────────


def _worker(tmp_path: Path, *extra: str) -> SessionWorker:
    return SessionWorker(
        "handshake-session",
        tmp_path / "workspace",
        tmp_path / "one-home",
        rpc_command=_cmd("happy", *extra),
        command_timeout=10.0,
        accept_timeout=5.0,
        text_fetch_timeout=5.0,
        max_restarts=1,
    )


def test_worker_handshake_ok_and_ready(tmp_path: Path) -> None:
    """Happy path: worker READY, werdykt `ok`, reszta zachowania bez zmian."""

    async def run() -> tuple[WorkerState, dict[str, Any], str]:
        worker = _worker(tmp_path)
        try:
            await worker.start()
            result = await worker.run_prompt("job-1", "odpowiedz jednym slowem: ok")
            return worker.state, protocol_handshake_status(), result["status"]
        finally:
            await worker.stop()

    state, status, job_status = asyncio.run(run())
    assert state == WorkerState.READY
    assert status["state"] == STATE_OK
    assert status["oneProtocolVersion"] == FONE_SUPPORTED_PROTOCOL_VERSION
    assert job_status == "completed", "job workera nie może się zmienić przez handshake"


def test_worker_survives_protocol_version_mismatch(tmp_path: Path) -> None:
    """Niedopasowanie `protocolVersion` NIE blokuje workera ani joba (T043)."""

    async def run() -> tuple[WorkerState, dict[str, Any], str]:
        worker = _worker(tmp_path, "--protocol-version", "2", "--protocol-max-version", "3")
        try:
            await worker.start()
            result = await worker.run_prompt("job-2", "odpowiedz jednym slowem: ok")
            return worker.state, protocol_handshake_status(), result["status"]
        finally:
            await worker.stop()

    state, status, job_status = asyncio.run(run())
    assert state == WorkerState.READY, "niedopasowanie protokołu nie może zatrzymać workera"
    assert status["state"] == STATE_MISMATCH
    assert status["oneProtocolVersion"] == 2
    assert status["minProtocolVersion"] == 2
    assert job_status == "completed"


def test_worker_survives_one_without_handshake(tmp_path: Path) -> None:
    """Build ONE sprzed T043: werdykt `unsupported`, worker działa jak wcześniej."""

    async def run() -> tuple[WorkerState, dict[str, Any], str]:
        worker = _worker(tmp_path, "--no-protocol-info")
        try:
            await worker.start()
            result = await worker.run_prompt("job-3", "odpowiedz jednym slowem: ok")
            return worker.state, protocol_handshake_status(), result["status"]
        finally:
            await worker.stop()

    state, status, job_status = asyncio.run(run())
    assert state == WorkerState.READY
    assert status["state"] == STATE_UNSUPPORTED
    assert "Unknown command" in (status["error"] or "")
    assert job_status == "completed"


def test_worker_survives_missing_capabilities(tmp_path: Path) -> None:
    """Brak `steer` w capabilities jest zgłoszony, ale nie wywala startu sesji."""

    async def run() -> tuple[WorkerState, dict[str, Any]]:
        worker = _worker(tmp_path, "--protocol-capabilities", "prompt,wait_for_idle,get_state,abort")
        try:
            await worker.start()
            return worker.state, protocol_handshake_status()
        finally:
            await worker.stop()

    state, status = asyncio.run(run())
    assert state == WorkerState.READY
    assert status["state"] == STATE_MISMATCH
    assert "steer" in status["missingCommands"]


def test_worker_handshake_without_usable_answer_does_not_break_startup(tmp_path: Path) -> None:
    """Odpowiedź bez wartości (`success=false`, timeout, brak `data`) nie zmienia stanu workera."""

    async def run() -> tuple[WorkerState, dict[str, Any], str]:
        worker = _worker(tmp_path, "--fail-command", "get_protocol_info")
        try:
            await worker.start()
            result = await worker.run_prompt("job-4", "odpowiedz jednym slowem: ok")
            return worker.state, protocol_handshake_status(), result["status"]
        finally:
            await worker.stop()

    state, status, job_status = asyncio.run(run())
    assert state == WorkerState.READY, "brak użytecznej odpowiedzi nie może unieruchomić workera"
    assert status["state"] == STATE_UNSUPPORTED
    assert job_status == "completed"


def test_worker_handshake_timeout_is_swallowed(tmp_path: Path) -> None:
    """Timeout komendy handshake jest werdyktem `unsupported`, nie wyjątkiem startu."""

    class _TimeoutBridge:
        """Najazd na most: ping działa, handshake przekracza limit czasowy."""

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def send_command(self, command: RpcCommand, *args: Any, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(command.type)
            if command.type == "get_protocol_info":
                raise TimeoutError("synthetic handshake timeout")
            return {"id": command.id, "type": "response", "command": command.type, "success": True,
                    "data": {"sessionId": "s-1", "sessionFile": None, "messageCount": 0}}

        async def stop(self) -> None:
            """Most nie jest tu realny — worker i tak wywołuje stop() przy cleanup."""

    async def run() -> tuple[WorkerState, dict[str, Any], list[str]]:
        worker = _worker(tmp_path)
        bridge = _TimeoutBridge()
        worker._bridge = bridge  # type: ignore[assignment]
        state_before = worker.state
        await worker._query_protocol_info()
        status = protocol_handshake_status()
        calls = list(bridge.calls)
        # Werdykt nie zmienił stanu workera — query jest best-effort.
        assert worker.state == state_before, "handshake nie może zmieniać stanu workera"
        await worker.stop()
        return WorkerState.READY, status, calls

    state, status, calls = asyncio.run(run())
    assert state == WorkerState.READY
    assert calls == ["get_protocol_info"]
    assert status["state"] == STATE_UNSUPPORTED
    assert "TimeoutError" in (status["error"] or "")


def test_handshake_does_not_change_worker_command_sequence(tmp_path: Path) -> None:
    """Handshake nie wolno wchodzić w kolejkę korelacji ani zmienić pingów."""
    seen: list[str] = []

    async def run() -> None:
        worker = _worker(tmp_path)
        original = OneRPCBridge.send_command

        async def spy(self: OneRPCBridge, command: RpcCommand, *args: Any, **kwargs: Any) -> dict[str, Any]:
            seen.append(command.type)
            return await original(self, command, *args, **kwargs)

        OneRPCBridge.send_command = spy  # type: ignore[method-assign]
        try:
            await worker.start()
        finally:
            await worker.stop()
            OneRPCBridge.send_command = original  # type: ignore[method-assign]

    asyncio.run(run())
    # Liveness ping jest PRZED handshake'em, a sam handshake jest ostatni.
    assert seen[:1] == ["get_state"], f"kolejność startu zmieniona: {seen}"
    assert seen[-1] == "get_protocol_info", f"handshake nie jest addytywnym ogonem: {seen}"
    assert "prompt" not in seen


# ── Review T043: deadline, wyłączenie i śmierć procesu ────────────────────


class _StubBridge:
    """Most-podstawka: ping odpowiada, handshake robi dokładnie to, każe test."""

    def __init__(self, *, behavior: str = "ok") -> None:
        self.calls: list[str] = []
        self.behavior = behavior
        #: `send_command` naprawdę rejestruje future'a pod id komendy — test
        #: sprawdza, czy deadline handshake'u go sprząta.
        self._pending: dict[str, Any] = {}

    async def send_command(self, command: RpcCommand, *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(command.type)
        if command.type == "get_protocol_info":
            self._pending[command.id] = object()
            if self.behavior == "hang":
                await asyncio.sleep(30)
            if self.behavior == "dead":
                raise ProcessDiedError(3)
            if self.behavior == "timeout":
                raise TimeoutError("synthetic handshake timeout")
        if command.type == "get_protocol_info":
            return _ok_payload()
        return {
            "id": command.id,
            "type": "response",
            "command": command.type,
            "success": True,
            "data": {"sessionId": "s-1", "sessionFile": None, "messageCount": 0},
        }

    async def stop(self) -> None:
        """Most nie jest tu realny — worker i tak wywołuje stop() przy cleanup."""


def test_handshake_deadline_bounds_a_hung_handshake(tmp_path: Path) -> None:
    """Zawieszony handshake nie może czekać 30 s ani osierocić future'a (C2/M2).

    `send_command` limituje tylko odpowiedź, a zapis do stdin dzieje się przed
    tym limitem — stąd deadline całego handshake'u w `worker`.
    """

    async def run() -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        worker = _worker(tmp_path)
        worker._protocol_timeout = 0.3
        bridge = _StubBridge(behavior="hang")
        worker._bridge = bridge  # type: ignore[assignment]
        state_before = worker.state
        started = time.monotonic()
        await worker._query_protocol_info_guarded()
        elapsed = time.monotonic() - started
        assert elapsed < 5.0, f"handshake nie miał deadline'u: {elapsed:.2f}s"
        assert not bridge._pending, f"future po timeoutie został osierocony: {sorted(bridge._pending)}"
        assert worker.state == state_before, "handshake nie może zmieniać stanu workera"
        await worker.stop()
        return protocol_handshake_status(), list(bridge.calls), {}

    status, calls, _ = asyncio.run(run())
    assert calls == ["get_protocol_info"]
    assert status["state"] == STATE_UNSUPPORTED
    assert "deadline" in (status["error"] or "")


def test_handshake_timeout_leaves_no_pending_future_after_send_command(tmp_path: Path) -> None:
    """Timeout zwrócony przez most też jest sprzątany z kolejki korelacji."""

    async def run() -> dict[str, Any]:
        worker = _worker(tmp_path)
        bridge = _StubBridge(behavior="timeout")
        worker._bridge = bridge  # type: ignore[assignment]
        await worker._query_protocol_info_guarded()
        assert not bridge._pending, f"osierocony future: {sorted(bridge._pending)}"
        await worker.stop()
        return protocol_handshake_status()

    status = asyncio.run(run())
    assert status["state"] == STATE_UNSUPPORTED
    assert "TimeoutError" in (status["error"] or "")


def test_handshake_rejects_process_death_so_cleanup_runs(tmp_path: Path) -> None:
    """Śmierć procesu w czasie handshake'u NIE może oznaczyć READY (M1).

    `start()` i nadzorca muszą pójść ścieżką cleanupu (CRASHED + `bridge.stop()`),
    bo most jest już martwy; werdykt `unsupported` i tak zostaje zameldowany.
    """

    async def run() -> tuple[bool, dict[str, Any]]:
        worker = _worker(tmp_path)
        bridge = _StubBridge(behavior="dead")
        worker._bridge = bridge  # type: ignore[assignment]
        try:
            await worker._query_protocol_info_guarded()
        except ProcessDiedError:
            await worker.stop()
            return True, protocol_handshake_status()
        await worker.stop()
        return False, protocol_handshake_status()

    raised, status = asyncio.run(run())
    assert raised, "ProcessDiedError z handshake'u musi być propagowany do cleanupu"
    assert status["state"] == STATE_UNSUPPORTED
    assert "ProcessDiedError" in (status["error"] or "")


def test_start_crashes_when_the_handshake_reports_process_death(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cały `start()`: śmierć procesu przy handshake'u → CRASHED + cleanup, nie READY.

    `_spawn_and_ping` jest podstawione tak, żeby most był żywy po pingu (stan po
    realnym spawnie), a handshake zgłosił zgon procesu. To kontrakt cleanupu, nie
    ocena werdyktu: worker nie może udostępnić mostu, który właśnie umarł.
    """

    async def run() -> tuple[WorkerState, bool]:
        worker = _worker(tmp_path)
        bridge = _StubBridge(behavior="dead")
        stopped = False

        async def fake_spawn() -> None:
            worker._bridge = bridge  # type: ignore[assignment]
            # Tak robi prawdziwy `_spawn_and_ping`: ping liveness, potem handshake.
            await worker._query_protocol_info_guarded()

        original_stop = bridge.stop

        async def spy_stop() -> None:
            nonlocal stopped
            stopped = True
            await original_stop()

        bridge.stop = spy_stop  # type: ignore[method-assign]
        monkeypatch.setattr(worker, "_spawn_and_ping", fake_spawn)
        try:
            await worker.start()
            return worker.state, stopped
        finally:
            await worker.stop()

    state, stopped = asyncio.run(run())
    assert state == WorkerState.CRASHED, f"handshake zgonu oznaczył stan {state}"
    assert stopped, "cleanup nie zatrzymał mostu, który zgłosił śmierć procesu"
    assert protocol_handshake_status()["state"] == STATE_UNSUPPORTED


def test_disabled_handshake_queries_nothing_and_reports_disabled(tmp_path: Path) -> None:
    """`protocol_handshake=false` = zero RPC i werdykt `disabled` (C1)."""

    async def run() -> tuple[dict[str, Any], list[str]]:
        worker = _worker(tmp_path)
        worker._protocol_handshake = False
        bridge = _StubBridge()
        worker._bridge = bridge  # type: ignore[assignment]
        await worker._query_protocol_info_guarded()
        calls = list(bridge.calls)
        await worker.stop()
        return protocol_handshake_status(), calls

    status, calls = asyncio.run(run())
    assert calls == [], f"wyłączony handshake wykonał RPC: {calls}"
    assert status["state"] == STATE_DISABLED
    assert status["error"], "werdykt disabled musi być wyjaśniony"


def test_disabled_handshake_does_not_touch_the_worker_or_endpoints(tmp_path: Path) -> None:
    """Konfiguracja wyłączająca handshake nie zmienia pracy workera ani /status."""

    async def run() -> WorkerState:
        worker = _worker(tmp_path)
        worker._protocol_handshake = False
        try:
            await worker.start()
            result = await worker.run_prompt("job-disabled", "odpowiedz jednym slowem: ok")
            assert result["status"] == "completed"
            return worker.state
        finally:
            await worker.stop()

    state = asyncio.run(run())
    assert state == WorkerState.READY
    body = TestClient(main_module.app).get("/status").json()
    assert body["protocol"]["state"] == STATE_DISABLED


def test_config_knobs_exist_and_are_validated() -> None:
    """`FONE_PROTOCOL_HANDSHAKE` i `FONE_PROTOCOL_TIMEOUT` są realne (M4).

    Dokumentacja (`docs/RPC_USAGE.md`) opisuje je jako istniejące zmienne —
    konfiguracja musi je przyjąć, zrejectować wartości spoza zakresu i przekazać
    je workerowi.
    """
    from fone.config import ConfigError, TimeoutConfig

    default = TimeoutConfig.from_env(env={})
    assert default.protocol_handshake is True
    assert default.protocol_timeout == 10.0

    off = TimeoutConfig.from_env(env={"FONE_PROTOCOL_HANDSHAKE": "false", "FONE_PROTOCOL_TIMEOUT": "2.5"})
    assert off.protocol_handshake is False
    assert off.protocol_timeout == 2.5

    with pytest.raises(ConfigError, match="FONE_PROTOCOL_TIMEOUT"):
        TimeoutConfig.from_env(env={"FONE_PROTOCOL_TIMEOUT": "600"})
    with pytest.raises(ConfigError, match="FONE_PROTOCOL_TIMEOUT"):
        TimeoutConfig.from_env(env={"FONE_PROTOCOL_TIMEOUT": "0"})
    with pytest.raises(ConfigError, match="FONE_PROTOCOL_HANDSHAKE"):
        TimeoutConfig.from_env(env={"FONE_PROTOCOL_HANDSHAKE": "moze"})


def test_job_manager_passes_the_handshake_knobs_to_workers(tmp_path: Path) -> None:
    """Konfiguracja nie może ginąć między `main.py` a `SessionWorker`."""
    from fone.jobs import InMemoryJobStore, JobManager
    from fone.sessions import SessionRegistry

    seen: dict[str, Any] = {}

    manager = JobManager(
        SessionRegistry(data_dir=tmp_path),
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        protocol_handshake=False,
        protocol_timeout=3.5,
    )
    seen["handshake"] = manager._protocol_handshake
    seen["timeout"] = manager._protocol_timeout
    assert seen == {"handshake": False, "timeout": 3.5}

    worker = SessionWorker(
        "s",
        tmp_path / "ws",
        tmp_path / "home",
        protocol_handshake=False,
        protocol_timeout=3.5,
    )
    assert worker._protocol_handshake is False
    assert worker._protocol_timeout == 3.5


# ── Raportowanie HTTP (addytywne) ─────────────────────────────────────────


def test_status_reports_protocol_field_without_rpc(tmp_path: Path) -> None:
    """/status melduje werdykt bez wywoływania RPC i bez zmian pól legacy."""
    record_protocol_handshake(_ok_payload())
    client = TestClient(main_module.app)
    response = client.get("/status")
    assert response.status_code == 200
    body = response.json()
    for legacy_key in ("running", "pid", "active_sessions", "queue_size", "active_tasks", "max_concurrent"):
        assert legacy_key in body, f"pole legacy /status zniknęło: {legacy_key}"
    assert body["protocol"]["state"] == STATE_OK
    assert body["protocol"]["foneProtocolVersion"] == FONE_SUPPORTED_PROTOCOL_VERSION


def test_metrics_expose_protocol_state(tmp_path: Path) -> None:
    """`/metrics` (poza OpenAPI) raportuje stan handshake'u — bez RPC przy scrapie."""
    record_protocol_handshake(_ok_payload(protocolVersion=5, minProtocolVersion=5, maxProtocolVersion=5))
    text = main_module._extra_metrics()
    joined = "\n".join(text)
    assert f'fone_one_protocol_state{{state="{STATE_MISMATCH}"}} 1' in joined
    assert "fone_one_protocol_version 5" in joined
    assert 'fone_protocol_handshake_total{state="mismatch"} 1' in joined
    # Wersja serwisu nadal mówi o fone, nie o one (T051 nietknięte).
    assert "fone_build_info" in joined


def test_openapi_status_schema_gains_only_an_optional_field() -> None:
    """Contract OpenAPI: `/status` nie zmienia wymagań — `protocol` jest opcjonalny."""
    schema = main_module.app.openapi()
    response_ref = schema["paths"]["/status"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    name = response_ref.get("$ref", "")
    model = schema["components"]["schemas"][name.rsplit("/", 1)[-1]]
    required = set(model.get("required", []))
    assert "protocol" not in required, "pole handshake'u nie może być wymagane (addytywność)"
    assert "properties" in model and "protocol" in model["properties"]
    protocol_prop = model["properties"]["protocol"]
    # Typowane DTO (review T043): `ProtocolStatus | null` zamiast surowego obiektu.
    refs = [item.get("$ref", "") for item in protocol_prop.get("anyOf", [])]
    assert any(item.endswith("/ProtocolStatus") for item in refs), (
        f"pole protocol nie wskazuje na typowany model: {protocol_prop}"
    )
    assert any(item.get("type") == "null" for item in protocol_prop.get("anyOf", [])), (
        "handshake, który nigdy nie biegł, musi być wyrażalny w OpenAPI"
    )
    assert "ProtocolStatus" in schema["components"]["schemas"], "brak definicji DTO handshake'u"
    assert "protocol" not in set(model.get("required", []))


# ── Spójność monorepo ONE ↔ FONE ──────────────────────────────────────────


def _one_rpc_mode_source() -> str | None:
    """Źródło `one/modes/rpc_mode.py` w monorepo albo ``None`` w obrazie Docker."""
    for candidate in (_FONE_ROOT, *_FONE_ROOT.parents):
        source = candidate / "one" / "modes" / "rpc_mode.py"
        if source.is_file():
            return source.read_text(encoding="utf-8")
    return None


def _dispatch_recognizer() -> Any | None:
    """Wspólny rozpoznawacz dyspozycji (`tests/support/rpc_dispatch.py`) albo ``None``.

    FONE ma własny venv i nie importuje korzenia, więc moduł jest ładowany po
    ścieżce. To jedyna definicja reguły rozpoznawania — FONE i ONE nie mogą mieć
    dwóch kopii regexów, które rozjadą się bez świadomej decyzji (review T043).
    """
    for candidate in (_FONE_ROOT, *_FONE_ROOT.parents):
        helper = candidate / "tests" / "support" / "rpc_dispatch.py"
        if helper.is_file():
            spec = importlib.util.spec_from_file_location("fone_test_rpc_dispatch", helper)
            assert spec and spec.loader
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    return None


def test_fone_supported_protocol_version_matches_one_source() -> None:
    """Podniesienie `protocolVersion` w ONE bez decyzji po stronie FONE to FAIL."""
    source = _one_rpc_mode_source()
    if source is None:
        pytest.skip("brak źródła ONE (korzeń monorepo) — sprawdzane w tests/test_rpc_mode.py")
    match = re.search(r"^PROTOCOL_VERSION\s*=\s*(\d+)\s*$", source, flags=re.MULTILINE)
    assert match, "one/modes/rpc_mode.py nie deklaruje PROTOCOL_VERSION jako integer"
    one_version = int(match.group(1))
    assert one_version == FONE_SUPPORTED_PROTOCOL_VERSION, (
        f"{_DRIFT}: one mówi protocol {one_version}, fone mówi {FONE_SUPPORTED_PROTOCOL_VERSION}; "
        "zsynchronizuj fone/protocol_handshake.py z one/modes/rpc_mode.py po świadomej decyzji"
    )


def test_fone_required_commands_are_advertised_by_one_source() -> None:
    """Katalog FONE (T005) musi być podzbiorem capabilities zgłaszanych przez ONE."""
    source = _one_rpc_mode_source()
    if source is None:
        pytest.skip("brak źródła ONE (korzeń monorepo) — sprawdzane w tests/test_rpc_mode.py")
    recognizer = _dispatch_recognizer()
    if recognizer is None:
        pytest.skip("brak tests/support/rpc_dispatch.py — wspólny rozpoznawacz jest w korzeniu")
    # Sanity: rozpoznawacz działa na realnym źródle i widzi sam handshake.
    recognized = recognizer.recognized_rpc_commands(source)
    recognizer.assert_recognizer_is_not_empty(recognized)
    assert recognizer.unknown_command_rejection(source), (
        f"{_DRIFT}: ONE nie odrzuca już nieznanych komend — T043 nie ma na czym stać"
    )
    assert "get_protocol_info" in recognized, (
        f"{_DRIFT}: ONE nie dispatchuje get_protocol_info — T043 nie jest zaimplementowany"
    )
    missing = FONE_REQUIRED_COMMANDS - recognized
    assert not missing, f"{_DRIFT}: FONE wysyła komendy, których ONE nie rozpoznaje: {sorted(missing)}"


def test_version_gate_is_untouched_by_the_handshake(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-M03/T042: handshake nie zastępuje bramy wersji i nie zmienia jej werdyktu."""
    reset_version_gate()
    monkeypatch.setenv("FONE_ONE_VERSION", "0.1.999")
    status = main_module._startup_metrics()
    joined = "\n".join(status)
    assert 'fone_one_version_gate_state{state="unchecked"} 1' in joined
    # Metryki handshake'u istnieją obok bramy, nie zamiast niej.
    assert "fone_one_protocol_state" in "\n".join(main_module._extra_metrics())
    reset_version_gate()


# ── Spójność dokumentacji (review T043, S1) ───────────────────────────────

_RPC_USAGE = _FONE_ROOT / "docs" / "RPC_USAGE.md"
_FONE_CHANGELOG = _FONE_ROOT / "CHANGELOG.md"


def _section(path: Path, heading: str) -> str:
    """Wyizoluj sekcję Markdown do następnego nagłówka tego samego lub wyższego poziomu.

    Brak pliku to `skip`, nie porażka: obraz testowy (`Dockerfile.test` plus
    `.dockerignore`) celowo nie zawiera `services/fone/docs/**` ani CHANGELOGa, więc
    spójność dokumentacji sprawdza się w repo (`scripts/test.sh fone` / `fone-rpc`).
    """
    if not path.is_file():
        pytest.skip(
            f"brak {path.relative_to(_FONE_ROOT)} w tym kontekście (obraz testowy) "
            "— spójność dokumentacji sprawdzana w repo"
        )
    text = path.read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(heading)}.*?(?=^#{{1,2}} |\Z)", text, flags=re.MULTILINE | re.DOTALL)
    assert match, f"brak sekcji {heading!r} w {path}"
    return match.group(0)


def test_documented_handshake_states_match_the_module() -> None:
    """Dokumentacja nie może meldować stanów, których moduł nie wystawia (i odwrotnie)."""
    section = _section(_RPC_USAGE, "## Handshake protokołu")
    documented = {state for state in HANDSHAKE_STATES if f"`{state}`" in section}
    missing = sorted(set(HANDSHAKE_STATES) - documented)
    assert not missing, (
        f"{_DRIFT}: docs/RPC_USAGE.md nie opisuje stanów {missing} "
        "używanych w /status.protocol i w etykietach metryk"
    )
    assert "`unknown`" not in section, (
        "docs/RPC_USAGE.md nadal opisuje stan `unknown` — został zastąpiony przez "
        "`not_queried` (nigdy nie odpytano) i `disabled` (odpytywanie wyłączone)"
    )


def test_documented_metric_names_match_the_module() -> None:
    """Lista próbek w dokumencie = lista z `HANDSHAKE_METRIC_NAMES`, co do nazwy."""
    section = _section(_RPC_USAGE, "## Handshake protokołu")
    documented = set(re.findall(r"\bfone_[a-z0-9_]+\b", section))
    missing = sorted(set(HANDSHAKE_METRIC_NAMES) - documented)
    assert not missing, (
        f"{_DRIFT}: docs/RPC_USAGE.md nie wymienia próbek {missing}, które "
        "fone/protocol_handshake.py realnie wystawia w /metrics"
    )
    invented = sorted(documented - set(HANDSHAKE_METRIC_NAMES))
    assert not invented, (
        f"{_DRIFT}: docs/RPC_USAGE.md opisuje próbki {invented}, których moduł nie "
        "wystawia — dokumentacja nie może opisywać metryk, których nie ma"
    )


def test_documented_metric_names_are_actually_rendered_by_metrics() -> None:
    """Render `/metrics` musi zawierać każdą nazwę z dokumentacji (kontrfeck S1)."""
    record_protocol_handshake(_ok_payload())
    rendered = "\n".join(main_module._extra_metrics())
    for name in HANDSHAKE_METRIC_NAMES:
        assert re.search(rf"^{name}[{{ ]", rendered, flags=re.MULTILINE), (
            f"{_DRIFT}: /metrics nie wystawia {name!r} opisanego w docs/RPC_USAGE.md"
        )


def test_changelog_documents_the_handshake_states_and_metrics() -> None:
    """Wpis `Unreleased` musi wymieniać realne stany i próbki (nie ich wizję)."""
    section = _section(_FONE_CHANGELOG, "## [Unreleased]")
    missing_states = sorted(state for state in HANDSHAKE_STATES if f"`{state}`" not in section)
    assert not missing_states, f"CHANGELOG FONE nie wymienia stanów handshake'u: {missing_states}"
    missing_metrics = sorted(name for name in HANDSHAKE_METRIC_NAMES if name not in section)
    assert not missing_metrics, f"CHANGELOG FONE nie wymienia próbek /metrics: {missing_metrics}"
    invented = sorted(
        set(re.findall(r"\bfone_[a-z0-9_]+\b", section))
        - set(HANDSHAKE_METRIC_NAMES)
        - {
            # Metryki spoza handshake'u, uczciwie opisane w tym samym wpisie.
            "fone_build_info",
            "fone_one_version_gate_state",
            "fone_rpc_unparseable_total",
            # Issue #58: metryki pulpa workerów sesji opisane w wpisach `Fixed`.
            "fone_worker_dead",
            "fone_worker_restarts_total",
            # Issue #71: liczniki rate-limitu (w tym nowy zakres `auth`) opisane
            # w wpisie `Fixed`. Nie są metrykami handshake'u — są realnie
            # renderowane przez `RateLimiter.metrics_text()` do `/metrics`.
            "fone_rate_limit_allowed_total",
            "fone_rate_limit_rejected_total",
            "fone_rate_limit_tracked_buckets",
        }
    )
    assert not invented, f"CHANGELOG FONE opisuje próbki, których nie ma: {invented}"
