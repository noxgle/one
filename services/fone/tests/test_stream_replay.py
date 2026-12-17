"""Tests for the stream replay generator (send_command_stream).

Uses the FakeProcess pattern from tests/test_prompt_barrier.py
(duplicated inline to keep this file self-contained).
"""
from __future__ import annotations

import asyncio
import json

from fone.rpc_bridge import OneRPCBridge


# ── Inline copy of FakeProcess from test_prompt_barrier.py ──────────────────


class FakeProcess:
    """Fałszywy proces — odpowiedzi doklejane synchronicznie do kolejki."""

    def __init__(self) -> None:
        self._response_queue: list[bytes] = []
        self._sent: list[str] = []
        self.returncode = None
        self.stdin = _FakeStdin(self)
        self.stdout = _FakeStdout(self)
        self.stderr = _FakeStdout(self)

    def push_response(self, frame: dict) -> None:
        self._response_queue.append((json.dumps(frame) + "\n").encode())

    def push_eof(self) -> None:
        self._response_queue.append(b"")


class _FakeStdin:
    def __init__(self, proc: FakeProcess) -> None:
        self._proc = proc

    def write(self, data: bytes) -> None:
        text = data.decode("utf-8").strip()
        self._proc._sent.append(text)

    async def drain(self) -> None:
        pass


class _FakeStdout:
    """stdout który yielduje po każdej zwróconej linii."""

    def __init__(self, proc: FakeProcess) -> None:
        self._proc = proc
        self._lines_returned = 0

    async def readline(self) -> bytes:
        if self._proc._response_queue:
            result = self._proc._response_queue.pop(0)
            self._lines_returned += 1
            await asyncio.sleep(0)
            return result
        await asyncio.sleep(0.1)
        return b""


async def _simulate_reader(bridge: OneRPCBridge) -> None:
    """Symuluj działanie tła _read_stdout."""
    if not bridge._process or not bridge._process.stdout:
        return
    try:
        while True:
            line_raw = await bridge._process.stdout.readline()
            if not line_raw:
                break
            line = line_raw.decode("utf-8").strip()
            if line:
                bridge._route_line(line)
    except asyncio.CancelledError:
        pass


# ── Tests ──────────────────────────────────────────────────────────────────


class TestStreamReplay:
    """send_command_stream — buforowany replay przez SSE."""

    def test_replay_contains_sse_data_and_complete(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-s1", "type": "response", "command": "prompt",
             "success": True, "data": {"result": "ok"}},
            {"type": "agent_start", "requestId": "req-s1", "turnId": "turn-1"},
            {"type": "message_update",
             "assistantMessageEvent": {"type": "text_delta", "delta": "Hello"}},
            {"type": "turn_end", "ok": True, "requestId": "req-s1"},
            {"id": "req-s1:barrier", "type": "response", "command": "wait_for_idle",
             "success": True},
            {"id": "req-s1:text", "type": "response",
             "command": "get_last_assistant_text", "success": True,
             "data": {"text": "Hello"}},
        ]

        async def collect_chunks() -> list[str]:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                from fone.rpc_bridge import RpcCommand
                cmd = RpcCommand(id="req-s1", type="prompt", message="say hello")
                chunks: list[str] = []
                async for chunk in bridge.send_command_stream(cmd):
                    chunks.append(chunk)
                return chunks
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        chunks = asyncio.run(collect_chunks())
        assembled = "".join(chunks)

        # At least one chunk starts with "data: "
        data_chunks = [c for c in chunks if c.startswith("data: ")]
        assert len(data_chunks) >= 1, "Expected at least one SSE data chunk"

        # Last event line contains "event: complete"
        assert "event: complete" in assembled, "Missing 'event: complete' in SSE stream"

        # Cleanup check
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0

    def test_error_event_on_rejected_acceptance(self) -> None:
        """When prompt acceptance is rejected, send_command_stream should emit
        an 'event: error' SSE chunk."""
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-rj", "type": "response", "command": "prompt",
             "success": False, "error": "Policy violation"},
        ]

        async def collect_chunks() -> list[str]:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                from fone.rpc_bridge import RpcCommand
                cmd = RpcCommand(id="req-rj", type="prompt", message="blocked")
                chunks: list[str] = []
                async for chunk in bridge.send_command_stream(cmd):
                    chunks.append(chunk)
                return chunks
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        chunks = asyncio.run(collect_chunks())
        assembled = "".join(chunks)

        # Should contain an error event
        assert "event: error" in assembled, (
            "Expected 'event: error' in SSE stream when prompt is rejected"
        )
