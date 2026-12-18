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
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import fone.main as main_module
from fone.models import RpcCommand, RpcResponse, parse_rpc_line
from fone.protocol_handshake import (
    FONE_REQUIRED_COMMANDS,
    FONE_SUPPORTED_PROTOCOL_VERSION,
    STATE_MISMATCH,
    STATE_OK,
    STATE_UNKNOWN,
    STATE_UNSUPPORTED,
    evaluate_protocol_info,
    last_protocol_handshake,
    protocol_handshake_metric_lines,
    protocol_handshake_status,
    record_protocol_handshake,
    reset_protocol_handshake,
)
from fone.rpc_bridge import OneRPCBridge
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
    assert last_protocol_handshake().state == STATE_UNKNOWN
    assert protocol_handshake_status()["state"] == STATE_UNKNOWN

    record_protocol_handshake(_ok_payload())
    status = protocol_handshake_status()
    assert status["state"] == STATE_OK
    assert status["oneProtocolVersion"] == 1
    assert status["oneVersion"] == "0.1.178"
    assert status["missingCommands"] == []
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
    assert model["properties"]["protocol"]["type"] == "object"


# ── Spójność monorepo ONE ↔ FONE ──────────────────────────────────────────


def _one_rpc_mode_source() -> str | None:
    """Źródło `one/modes/rpc_mode.py` w monorepo albo ``None`` w obrazie Docker."""
    for candidate in (_FONE_ROOT, *_FONE_ROOT.parents):
        source = candidate / "one" / "modes" / "rpc_mode.py"
        if source.is_file():
            return source.read_text(encoding="utf-8")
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
    recognized = set(re.findall(r'ctype\s*==\s*"([A-Za-z0-9_]+)"', source))
    for group in re.findall(r'ctype\s+in\s*\{([^}]*)\}', source):
        recognized.update(re.findall(r'"([A-Za-z0-9_]+)"', group))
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
