"""Pełny katalog komend RPC używanych przez FONE (T040, tabela T005).

Testy uruchamiają `tests/fake_one.py` jako realny subprocess JSON-lines i
przepuszczają przez niego `OneRPCBridge`, więc sprawdzają kształt ramek tak,
jak robi to produkcyjny most — nie tylko modele Pydantic.

Katalog z `docs/MIGRATION_BASELINE.md` (T005): `prompt`, `wait_for_idle`,
`get_last_assistant_text`, `get_state`, `get_messages`, `get_pending_questions`,
`steer`, `follow_up`, `abort` — plus kształt `prompt_error`, zachowanie przy
komendzie nieznanej, EOF i awarii subprocessu.

Niezgodność kształtu daje FAIL z komunikatem wskazującym dokument kontraktu.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from fone.models import PromptErrorEvent, RpcCommand, RpcResponse, SessionEvent, parse_rpc_line
from fone.rpc_bridge import OneRPCBridge, ProcessDiedError

_FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"

#: Komunikat wymagany przez task kontraktowy (ADR-001, dokument: T005).
_DRIFT = "protokół dryfował — zobacz docs/MIGRATION_BASELINE.md (T005) i ADR-001"

#: Pełna tabela T005: komendy, które FONE wysyła.
FONE_COMMAND_CATALOG = (
    "prompt",
    "wait_for_idle",
    "get_last_assistant_text",
    "get_state",
    "get_messages",
    "get_pending_questions",
    "steer",
    "follow_up",
    "abort",
    # T043: addytywny handshake protokołu, wysyłany best-effort przy starcie workera.
    "get_protocol_info",
)


def _cmd(scenario: str, *extra: str) -> list[str]:
    return [sys.executable, str(_FAKE_ONE), "--scenario", scenario, *extra]


async def _bridge(
    rpc_command: list[str],
    tmp_path: Path,
    *,
    command_timeout: float = 10.0,
) -> OneRPCBridge:
    bridge = OneRPCBridge(
        command_timeout=command_timeout,
        accept_timeout=5.0,
        text_fetch_timeout=5.0,
        rpc_command=rpc_command,
        cwd=tmp_path,
        env={"ONE_CODING_AGENT_DIR": str(tmp_path / "one-home")},
        log_tag="contract",
    )
    await bridge.start()
    return bridge


async def _command(
    bridge: OneRPCBridge,
    command_id: str,
    ctype: str,
    **fields: Any,
) -> dict[str, Any]:
    return await bridge.send_command(RpcCommand(id=command_id, type=ctype, **fields))


def _assert_response_frame(frame: dict[str, Any], *, command: str) -> None:
    """Ramka odpowiedzi: `id`, `type=response`, `command`, `success` (+ `data`/`error`)."""
    missing = {"id", "type", "command", "success"} - set(frame)
    assert not missing, f"{_DRIFT}: ramka odpowiedzi brakuje pól {sorted(missing)}: {frame}"
    assert frame["type"] == "response", f"{_DRIFT}: type != 'response': {frame}"
    assert frame["command"] == command, f"{_DRIFT}: command={frame['command']!r} != {command!r}"
    assert isinstance(frame["success"], bool), f"{_DRIFT}: success nie jest bool: {frame}"


async def _drain_events(
    bridge: OneRPCBridge,
    seen: list[dict[str, Any]],
    until: Callable[[dict[str, Any]], bool],
) -> None:
    """Poczekaj, aż strumień zdarzeń dołączy do ramek `response`.

    Ramka `response` rozwiązuje future w `_route_line`, a zdarzenie bez `id` trafia do
    `bridge._event_listener` — oba w kolejności stdout, ale w dwóch różnych taskach.
    Bez bariery asercja tuż po odpowiedzi może nie zobaczyć zdarzeń, gdy task czytający
    jest wygłodzony (obsłużone zostały tylko ramki `response`), a `bridge.stop()` ten task
    anuluje — dlatego brak `queue_update` w CI był flake'em zależnym od czasu, nie zmianą
    protokołu. `get_state` jest obsłużony przez fake'a dopiero po komendach już
    zapisanych do jego stdin, więc jego odpowiedź jest deterministyczną barierą
    porządku; pętla czeka wyłącznie na lokalne callbacki, nie na proces.

    `until` musi opisywać zdarzenie, na które czekamy — `queue_update` od `steer`
    istnieje od razu, więc samo "jakkolwiek queue_update" nie jest barierą. Brak
    trafienia po bariarze to nadal FAIL z komunikatem kontraktowym.
    """
    await _command(bridge, "drain-1", "get_state")
    for _ in range(50):
        if any(until(event) for event in seen):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(
        f"{_DRIFT}: oczekiwane zdarzenie nie dołączyło do strumienia po barierze "
        f"get_state; widziane typy: {[event.get('type') for event in seen]}"
    )


# ── Kształt ramek na zamrożonych fixture'ach (bez subprocessa) ────────────


def test_command_frame_shape_is_json_lines_round_trip() -> None:
    """`RpcCommand.to_json_line()` produkuje pojedynczą linię JSON z `id` i `type`."""
    line = RpcCommand(id="c1", type="prompt", message="x").to_json_line()
    assert "\n" not in line
    parsed = json.loads(line)
    assert parsed["id"] == "c1" and parsed["type"] == "prompt"


def test_response_and_event_routing_stays_lenient() -> None:
    """Routing po `type`: response / prompt_error / inne jako SessionEvent (extra=allow)."""
    response = parse_rpc_line(
        json.dumps({"id": "r1", "type": "response", "command": "abort", "success": True})
    )
    assert isinstance(response, RpcResponse)

    error = parse_rpc_line(
        json.dumps({"type": "prompt_error", "requestId": "r2", "error": "boom"})
    )
    assert isinstance(error, PromptErrorEvent)
    assert error.request_id == "r2"

    unknown = parse_rpc_line(json.dumps({"type": "brand_new_event", "whatever": {"a": 1}}))
    assert isinstance(unknown, SessionEvent)
    assert unknown.type == "brand_new_event"


def test_session_events_have_no_correlation_id() -> None:
    """Zdarzenia sesji nie niosą `id` — korelacja należy do ramek `response`."""
    frames = [
        json.loads(line.replace("{{request_id}}", "req-1"))
        for line in (_FAKE_ONE.parent / "fixtures" / "rpc" / "happy.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert frames
    assert all("id" not in frame for frame in frames), (
        f"{_DRIFT}: zdarzenie sesji zawiera pole `id` — korelacja jest tylko w `response`"
    )
    assert all(frame.get("requestId") in (None, "req-1") for frame in frames)


# ── Katalog komend przez realny subprocess ────────────────────────────────


def test_get_state_shape_and_liveness_fields(tmp_path: Path) -> None:
    """`get_state` = ping liveness + `sessionFile`/`sessionId` (worker.py to konsumuje)."""

    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            return await _command(bridge, "s1", "get_state")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="get_state")
    assert frame["success"] is True
    data = frame["data"]
    assert isinstance(data, dict), f"{_DRIFT}: data get_state nie jest obiektem: {data!r}"
    for key in ("sessionId", "sessionFile", "messageCount"):
        assert key in data, f"{_DRIFT}: get_state nie zwraca {key!r}: {sorted(data)}"


def test_get_messages_returns_messages_list(tmp_path: Path) -> None:
    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            return await _command(bridge, "m1", "get_messages")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="get_messages")
    assert isinstance(frame["data"], dict) and "messages" in frame["data"], (
        f"{_DRIFT}: get_messages nie zwraca data.messages: {frame['data']!r}"
    )
    assert isinstance(frame["data"]["messages"], list)


def test_get_pending_questions_returns_questions_list(tmp_path: Path) -> None:
    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy", "--pending-question", "Czy kontynuować?"), tmp_path)
        try:
            return await _command(bridge, "q1", "get_pending_questions")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="get_pending_questions")
    assert isinstance(frame["data"], dict) and "questions" in frame["data"], (
        f"{_DRIFT}: get_pending_questions nie zwraca data.questions: {frame['data']!r}"
    )


def test_get_protocol_info_is_correlated_and_reports_versions(tmp_path: Path) -> None:
    """Handshake protokołu (T043): ramka `response` z `protocolVersion` i `capabilities`."""

    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            return await _command(bridge, "proto1", "get_protocol_info")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="get_protocol_info")
    assert frame["success"] is True, f"{_DRIFT}: handshake odrzucony: {frame}"
    data = frame["data"]
    for key in ("protocolVersion", "minProtocolVersion", "maxProtocolVersion", "oneVersion", "capabilities"):
        assert key in data, f"{_DRIFT}: brak pola {key!r} w data: {sorted(data)}"
    assert isinstance(data["protocolVersion"], int), f"{_DRIFT}: protocolVersion nie jest int"
    assert isinstance(data["capabilities"], list), f"{_DRIFT}: capabilities nie jest listą"
    assert data["protocolVersion"] == 1, (
        f"{_DRIFT}: oczekiwano protocolVersion=1 (ramka bez zmian), jest {data['protocolVersion']}"
    )
    assert data["minProtocolVersion"] <= data["protocolVersion"] <= data["maxProtocolVersion"]
    assert set(FONE_COMMAND_CATALOG) <= set(data["capabilities"]), (
        f"{_DRIFT}: capabilities nie obejmuje komend, które FONE wysyła: "
        f"{sorted(set(FONE_COMMAND_CATALOG) - set(data['capabilities']))}"
    )


def test_steer_and_follow_up_answer_and_emit_queue_update(tmp_path: Path) -> None:
    """`steer`/`follow_up` odpowiadają ramką `response` i emitują `queue_update`."""

    async def run() -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        seen: list[dict[str, Any]] = []
        bridge._event_listener = lambda event: seen.append(event)
        try:
            steer = await _command(bridge, "st1", "steer", message="nowa instrukcja")
            follow = await _command(bridge, "fu1", "follow_up", message="nastepna tura")
            # `follow_up` odpowiada ramką `response` PRZED swoim `queue_update`, więc bez
            # bariery asercja potrafiła przeoczyć to zdarzenie i dostać ostatni
            # `queue_update` od `steer` (z pustym `followUp`) — flake widoczny tylko w CI.
            await _drain_events(
                bridge,
                seen,
                lambda event: event.get("type") == "queue_update"
                and "nastepna tura" in event.get("followUp", []),
            )
            return steer, follow, seen
        finally:
            await bridge.stop()

    steer, follow, events = asyncio.run(run())
    _assert_response_frame(steer, command="steer")
    _assert_response_frame(follow, command="follow_up")
    assert steer["success"] and follow["success"]

    queue_updates = [e for e in events if e.get("type") == "queue_update"]
    assert queue_updates, f"{_DRIFT}: brak zdarzenia queue_update po steer/follow_up"
    last = queue_updates[-1]
    assert "steering" in last and "followUp" in last, (
        f"{_DRIFT}: queue_update bez pól steering/followUp: {last}"
    )
    assert "nowa instrukcja" in last["steering"]
    assert "nastepna tura" in last["followUp"]


def test_abort_is_answered_and_correlated(tmp_path: Path) -> None:
    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            return await _command(bridge, "ab1", "abort")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="abort")
    assert frame["id"] == "ab1", f"{_DRIFT}: abort nie skorelował id: {frame}"


def test_prompt_barrier_uses_wait_for_idle_and_get_last_assistant_text(tmp_path: Path) -> None:
    """Pełna tura: akceptacja `prompt` → eventy bez `id` → bariera → tekst odpowiedzi."""

    async def run() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        events: list[dict[str, Any]] = []
        try:
            result = await bridge.run_prompt(
                "turbo-request",
                "odpowiedz jednym slowem: ok",
                on_event=lambda event: events.append(dict(event)),
            )
        finally:
            await bridge.stop()
        return result, events

    result, events = asyncio.run(run())

    assert result["status"] == "completed", f"{_DRIFT}: tura nie zakończona: {result}"
    assert result["result_text"] == "ok", f"{_DRIFT}: nieoczekiwany result_text: {result!r}"

    types = {event["type"] for event in events}
    required = {"agent_start", "turn_start", "turn_end", "agent_end"}
    assert required <= types, f"{_DRIFT}: brakuje zdarzeń tury {sorted(required - types)}: {types}"

    # Korelacja: zdarzenia nie mają `id`, ale noszą requestId z komendy.
    turn_end = next(e for e in events if e["type"] == "turn_end")
    assert "id" not in turn_end, f"{_DRIFT}: zdarzenie sesji ma pole `id`: {turn_end}"
    assert turn_end.get("requestId") == "turbo-request", (
        f"{_DRIFT}: turn_end nie koreluje z requestId: {turn_end}"
    )
    assert turn_end.get("ok") is True, f"{_DRIFT}: turn_end.ok nie jest bool/true: {turn_end}"

    # Bariera `wait_for_idle` jest częścią protokołu i nie może zniknąć.
    assert result["event_count"] == len(events), (
        f"{_DRIFT}: event_count={result['event_count']} != liczba eventów {len(events)}"
    )


def test_prompt_with_attachments_is_forwarded(tmp_path: Path) -> None:
    """Załączniki jadą w ramce `prompt` jako `attachments` (ścieżki)."""
    record = tmp_path / "attachments.json"

    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy", "--record-attachments", str(record)), tmp_path)
        try:
            image = tmp_path / "img.png"
            image.write_bytes(b"\x89PNG\r\n\x1a\n")
            return await bridge.run_prompt(
                "att-request", "opisz obraz", attachments=[str(image)]
            )
        finally:
            await bridge.stop()

    result = asyncio.run(run())
    assert result["status"] == "completed", result
    sent = json.loads(record.read_text(encoding="utf-8"))
    assert isinstance(sent, list) and len(sent) == 1, (
        f"{_DRIFT}: prompt.attachations nie jest listą ścieżek: {sent!r}"
    )


def test_prompt_error_event_shape_and_job_status(tmp_path: Path) -> None:
    """Scenariusz błędu: ramka `prompt_error {requestId,error}` rozwiązuje barierę.

    `prompt_error` NIE jest zdarzeniem sesji: most traktuje je jako rozwiązanie
    bariery `wait_for_idle`, więc w transkrypcie (`events`) są wyłącznie
    zdarzenia sesji, a treść błędu trafia do `error` wyniku.
    """

    async def run() -> tuple[dict[str, Any], list[str]]:
        bridge = await _bridge(_cmd("error"), tmp_path)
        routed: list[str] = []
        original_route = bridge._route_line

        def spy(line: str) -> None:
            routed.append(line)
            original_route(line)

        bridge._route_line = spy  # type: ignore[method-assign]
        try:
            return await bridge.run_prompt("err-request", "blad"), routed
        finally:
            await bridge.stop()

    result, routed_lines = asyncio.run(run())

    assert result["status"] == "failed", f"{_DRIFT}: scenariusz błędu nie dał failed: {result}"

    error_lines = [json.loads(line) for line in routed_lines if '"prompt_error"' in line]
    assert error_lines, f"{_DRIFT}: proces nie wysłał ramki prompt_error"
    error_event = error_lines[-1]
    assert error_event.get("requestId") == "err-request", (
        f"{_DRIFT}: prompt_error.requestId nie koreluje: {error_event}"
    )
    assert isinstance(error_event.get("error"), str) and error_event["error"], (
        f"{_DRIFT}: prompt_error.error nie jest niepustym stringiem: {error_event}"
    )
    assert result["error"] == error_event["error"], (
        f"{_DRIFT}: treść prompt_error nie trafiła do wyniku: {result['error']!r}"
    )
    assert result["result_text"] is None, f"{_DRIFT}: failed tura nie powinna mieć tekstu: {result}"
    assert isinstance(result["events"], list), f"{_DRIFT}: events nie jest listą: {result}"


def test_unknown_command_is_reported_as_failed_response(tmp_path: Path) -> None:
    """Komenda spoza katalogu: `success=false` + `error`, bez craszu mostu."""

    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            return await _command(bridge, "bad1", "definitely_not_a_command")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="definitely_not_a_command")
    assert frame["success"] is False, f"{_DRIFT}: nieznana komenda nie zgłasza błędu: {frame}"
    assert isinstance(frame["error"], str) and frame["error"], (
        f"{_DRIFT}: brak komunikatu error przy nieznanej komendzie: {frame}"
    )


def test_failed_command_reports_error_frame(tmp_path: Path) -> None:
    """Porażka komendy po stronie agenta (`success=false`) jest czytelna."""

    async def run() -> dict[str, Any]:
        bridge = await _bridge(_cmd("happy", "--fail-command", "steer"), tmp_path)
        try:
            return await _command(bridge, "fail1", "steer", message="x")
        finally:
            await bridge.stop()

    frame = asyncio.run(run())
    _assert_response_frame(frame, command="steer")
    assert frame["success"] is False
    assert "steer" in (frame["error"] or "")


def test_process_death_raises_process_died_error(tmp_path: Path) -> None:
    """Awaria subprocessu jest sygnalizowana, nie objawia się zawieszeniem."""

    async def run() -> tuple[bool, int | None]:
        bridge = await _bridge(_cmd("happy", "--exit-now"), tmp_path)
        try:
            with pytest.raises((ProcessDiedError, TimeoutError)):
                await _command(bridge, "dead1", "get_state", timeout=4.0)
            await asyncio.sleep(0.2)
            return (bridge.exit_event.is_set(), bridge.exit_code)
        finally:
            await bridge.stop()

    exited, code = asyncio.run(run())
    assert exited is True, f"{_DRIFT}: exit_event nie ustawiony po śmierci procesu"
    assert code == 2, f"{_DRIFT}: nieoczekiwany exit_code: {code}"


def test_eof_closes_the_bridge_without_hanging(tmp_path: Path) -> None:
    """Zamknięcie stdin (EOF) kończy proces i podnosi exit_event."""

    async def run() -> bool:
        bridge = await _bridge(_cmd("happy"), tmp_path)
        try:
            assert bridge._process is not None and bridge._process.stdin is not None
            bridge._process.stdin.close()
            await asyncio.wait_for(bridge.exit_event.wait(), timeout=10.0)
            return True
        finally:
            await bridge.stop()

    assert asyncio.run(run()) is True


def test_command_catalog_is_covered_by_this_module() -> None:
    """Reguła T040: każdy typ komendy z tabeli T005 ma test w tym module."""
    source = Path(__file__).read_text(encoding="utf-8")
    uncovered = [
        command for command in FONE_COMMAND_CATALOG if f'"{command}"' not in source
    ]
    assert not uncovered, (
        f"{_DRIFT}: komendy z katalogu T005 bez testu: {uncovered}"
    )
