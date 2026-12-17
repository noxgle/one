"""Tests for _route_line reader routing in OneRPCBridge (no process)."""
from __future__ import annotations

import asyncio
import json

import pytest

from fone.models import RpcResponse, PromptErrorEvent, SessionEvent
from fone.rpc_bridge import OneRPCBridge


@pytest.fixture
def bridge() -> OneRPCBridge:
    """Nowa instancja bez procesu — _running=False."""
    return OneRPCBridge(command_timeout=1.0)


# ── RpcResponse routing ──

class TestRpcResponseRouting:
    """RpcResponse → future w _pending rozwiązywana, nieznane id → unmatched."""

    def test_future_resolved_by_id(self, bridge: OneRPCBridge) -> None:
        loop = asyncio.new_event_loop()
        fut = loop.create_future()
        bridge._pending["abc-123"] = fut

        line = json.dumps({
            "id": "abc-123", "type": "response", "command": "prompt",
            "success": True, "data": {"ok": True},
        })
        bridge._route_line(line)

        assert fut.done()  # future jest resolved
        result = fut.result()
        assert isinstance(result, RpcResponse)
        assert result.command == "prompt"
        assert result.success is True

    def test_future_not_found_id(self, bridge: OneRPCBridge) -> None:
        """Nieznane id → unmatched_responses rośnie, brak wyjątku."""
        bridge._route_line(
            json.dumps({"id": "no-such-id", "type": "response", "command": "prompt",
                        "success": True})
        )
        assert bridge.unmatched_responses == 1

    def test_null_id_response(self, bridge: OneRPCBridge) -> None:
        """id=null → unmatched_responses rośnie."""
        bridge._route_line(
            json.dumps({"id": None, "type": "response", "command": "abort",
                        "success": True})
        )
        assert bridge.unmatched_responses == 1

    def test_unmatched_does_not_raise(self, bridge: OneRPCBridge) -> None:
        """1000 nieznanych odpowiedzi → żaden wyjątek."""
        for i in range(1000):
            bridge._route_line(
                json.dumps({"id": f"ghost-{i}", "type": "response", "command": "x",
                            "success": True})
            )
        assert bridge.unmatched_responses == 1000


# ── PromptErrorEvent routing ──

class TestPromptErrorRouting:
    """PromptErrorEvent → rozwiązuje future w _prompt_waiters."""

    def test_prompt_error_resolves_waiter(self, bridge: OneRPCBridge) -> None:
        loop = asyncio.new_event_loop()
        waiter = loop.create_future()
        bridge._prompt_waiters["req-999"] = waiter

        bridge._route_line(
            json.dumps({"type": "prompt_error", "requestId": "req-999",
                        "error": "Bad prompt"})
        )

        assert waiter.done()  # resolved
        result = waiter.result()
        assert isinstance(result, PromptErrorEvent)
        assert result.error == "Bad prompt"

    def test_prompt_error_no_request_id(self, bridge: OneRPCBridge) -> None:
        """Brak requestId → log, ale żaden wyjątek."""
        bridge._route_line(
            json.dumps({"type": "prompt_error", "error": "Generic"})
        )

    def test_prompt_error_unknown_waiter(self, bridge: OneRPCBridge) -> None:
        """requestId bez odpowiadającego waitera → brak wyjątku."""
        bridge._route_line(
            json.dumps({"type": "prompt_error", "requestId": "ghost",
                        "error": "no waiter"})
        )


# ── SessionEvent routing ──

class TestSessionEventRouting:
    """SessionEvent → trafia do _events + licznik per typ."""

    def test_event_appended_to_events(self, bridge: OneRPCBridge) -> None:
        bridge._route_line(
            json.dumps({"type": "agent_start", "turnId": "turn-1",
                        "requestId": "abc"})
        )
        assert len(bridge._events) == 1
        assert bridge._events[0].type == "agent_start"
        assert bridge._events[0].turn_id == "turn-1"

    def test_event_counters_incremented(self, bridge: OneRPCBridge) -> None:
        bridge._route_line(
            json.dumps({"type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "Hi"}})
        )
        bridge._route_line(
            json.dumps({"type": "message_update",
                        "assistantMessageEvent": {"type": "text_delta", "delta": "!"}})
        )
        assert bridge.event_counters["message_update"] == 2

    def test_event_with_extra_fields(self, bridge: OneRPCBridge) -> None:
        bridge._route_line(
            json.dumps({"type": "tool_call_start", "tool": "finish",
                        "toolCallId": "t-1", "args": {"ok": True}})
        )
        evt = bridge._events[0]
        assert evt.tool == "finish"
        assert evt.toolCallId == "t-1"


# ── Unparseable lines ──

class TestUnparseableLines:
    """Nieprawidłowy JSON → unparseable_count rośnie, brak wyjątku."""

    def test_1000_garbage_lines(self, bridge: OneRPCBridge) -> None:
        for i in range(1000):
            bridge._route_line(f"NOT JSON {i}!!!")
        assert bridge.unparseable_count == 1000

    def test_partial_json(self, bridge: OneRPCBridge) -> None:
        bridge._route_line('{"type": "broken')
        assert bridge.unparseable_count == 1

    def test_empty_string(self, bridge: OneRPCBridge) -> None:
        bridge._route_line("")
        assert bridge.unparseable_count == 1


# ── Reader loop integration ──

class TestReadStdoutLoop:
    """Symulacja pętli czytnika z fałszywym procesem."""

    def test_reader_loop_processes_garbage_and_valid_events(self) -> None:
        """Symulacja pętli czytnika z fałszywym procesem."""
        class _FakeStdout:
            def __init__(self) -> None:
                self._lines = (
                    [f"GARBAGE LINE {i}" for i in range(1000)]
                    + [json.dumps({"type": "agent_start", "turnId": "t1", "requestId": "r1"})]
                    + [b""]  # EOF
                )
                self._idx = 0

            async def readline(self) -> bytes:
                if self._idx < len(self._lines):
                    line = self._lines[self._idx]
                    self._idx += 1
                    return line if isinstance(line, bytes) else line.encode() + b"\n"
                await asyncio.sleep(0.01)
                return b""

        class FakeProcess:
            stdout = _FakeStdout()
            stderr = None

        bridge = OneRPCBridge(command_timeout=1.0)
        bridge._process = FakeProcess()
        bridge._running = True

        loop = asyncio.new_event_loop()
        loop.run_until_complete(bridge._read_stdout())

        assert bridge.unparseable_count == 1000
        assert len(bridge._events) == 1
        assert bridge._events[0].type == "agent_start"
