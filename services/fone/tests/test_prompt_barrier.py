"""Tests for run_prompt barrier pattern with a fake subprocess."""
from __future__ import annotations

import asyncio
import json

import pytest

from fone.rpc_bridge import OneRPCBridge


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
    """stdout który yielduje po każdej zwróconej linii,
    pozwalając `run_prompt` na stworzenie nowych futures w _pending
    zanim zostanie zroute'owana kolejna ramka."""

    def __init__(self, proc: FakeProcess) -> None:
        self._proc = proc
        self._lines_returned = 0

    async def readline(self) -> bytes:
        if self._proc._response_queue:
            result = self._proc._response_queue.pop(0)
            self._lines_returned += 1
            # Po każdej linii — yield, żeby run_prompt mógł stworzyć
            # nowe futures w _pending przed kolejnym routingiem.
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


class TestHappyPath:
    """Scenario A: acceptance → events → barrier → get_last_assistant_text."""

    def test_completion_with_result_text(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-hp", "type": "response", "command": "prompt",
             "success": True, "data": {"result": "ok"}},
            {"type": "agent_start", "requestId": "req-hp", "turnId": "turn-1"},
            {"type": "message_update",
             "assistantMessageEvent": {"type": "text_delta", "delta": "Hello world"}},
            {"type": "turn_end", "ok": True, "requestId": "req-hp"},
            {"id": "req-hp:barrier", "type": "response", "command": "wait_for_idle",
             "success": True},
            {"id": "req-hp:text", "type": "response",
             "command": "get_last_assistant_text", "success": True,
             "data": {"text": "Hello world"}},
        ]

        async def run() -> dict:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                result = await asyncio.wait_for(
                    bridge.run_prompt("req-hp", "Say hello"),
                    timeout=3.0,
                )
                return result
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        result = asyncio.run(run())

        assert result["status"] == "completed"
        assert result["result_text"] == "Hello world"
        assert result["event_count"] > 0
        assert result["error"] is None
        # Cleanup verification — WYCIEK 1 naprawa
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0


class TestPromptError:
    """Scenario B: prompt_error after acceptance."""

    def test_failed_status_preserves_error(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-pe", "type": "response", "command": "prompt",
             "success": True},
            {"type": "prompt_error", "requestId": "req-pe",
             "error": "Invalid prompt format"},
        ]

        async def run() -> dict:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                result = await bridge.run_prompt("req-pe", "bad")
                return result
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        result = asyncio.run(run())

        assert result["status"] == "failed"
        assert result["error"] == "Invalid prompt format"
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0


class TestBarrierTimeout:
    """Scenario C: barrier timeout → abort sent."""

    def test_timeout_raises_and_cleans_up(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.15, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-tb", "type": "response", "command": "prompt",
             "success": True},
        ]

        async def run() -> None:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                await asyncio.wait_for(bridge.run_prompt("req-tb", "slow"), timeout=2.0)
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        with pytest.raises(TimeoutError) as exc_info:
            asyncio.run(run())
        assert "completion" in str(exc_info.value).lower()

        abort_sent = any("abort" in s for s in fake._sent)
        assert abort_sent is True

        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0


class TestRejection:
    """Scenario D: acceptance success=false."""

    def test_rejected_returns_rejected_status(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-rj", "type": "response", "command": "prompt",
             "success": False, "error": "Prompt rejected by policy"},
        ]

        async def run() -> dict:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                result = await bridge.run_prompt("req-rj", "blocked")
                return result
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        result = asyncio.run(run())

        assert result["status"] == "rejected"
        assert result["error"] == "Prompt rejected by policy"
        assert result["result_text"] is None
        assert result["id"] == "req-rj"


class TestTextFallback:
    """Scenario E: barrier success, ale brak odpowiedzi get_last_assistant_text —
    fallback na delta z eventów (WYCIEK 2 naprawa)."""

    def test_result_text_fallback_from_deltas(self) -> None:
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.5, accept_timeout=0.3, text_fetch_timeout=0.2)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-ft", "type": "response", "command": "prompt",
             "success": True},
            {"type": "agent_start", "requestId": "req-ft", "turnId": "turn-1"},
            {"type": "message_update",
             "assistantMessageEvent": {"type": "text_delta", "delta": "Hello world"}},
            {"type": "turn_end", "ok": True, "requestId": "req-ft"},
            {"id": "req-ft:barrier", "type": "response", "command": "wait_for_idle",
             "success": True},
            # CELOWO brak odpowiedzi na get_last_assistant_text → timeout
        ]

        async def run() -> dict:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                result = await asyncio.wait_for(
                    bridge.run_prompt("req-ft", "Say hello"),
                    timeout=3.0,
                )
                return result
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        result = asyncio.run(run())

        assert result["status"] == "completed"
        # Fallback z delt (timeout na get_last_assistant_text)
        assert result["result_text"] == "Hello world"
        assert result["event_count"] > 0
        assert result["error"] is None
        # Cleanup verification — WYCIEK 2 naprawa
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0


class TestPromptErrorRace:
    """Scenario F: prompt_error przed rejestracją bariery — wyścig (NAPRAWA 1)."""

    def test_prompt_error_before_barrier_registration(self) -> None:
        """prompt_error dociera zanim run_prompt zdąży stworzyć barrier_future.

        Wypuszczamy: akceptację → agent_start → prompt_error.
        NIE wypuszczamy odpowiedzi bariery.
        completion_future był zarejestrowany wcześnie (NAPRAWA 1), więc
        prompt_error go rozwiązuje → result["status"] == "failed".
        """
        fake = FakeProcess()
        bridge = OneRPCBridge(command_timeout=0.2, accept_timeout=0.2)
        bridge._process = fake
        bridge._running = True

        responses = [
            {"id": "req-race", "type": "response", "command": "prompt",
             "success": True},
            {"type": "agent_start", "requestId": "req-race", "turnId": "turn-1"},
            {"type": "prompt_error", "requestId": "req-race",
             "error": "exploded"},
        ]

        async def run() -> dict:
            reader = asyncio.create_task(_simulate_reader(bridge))
            for frame in responses:
                fake.push_response(frame)
            try:
                result = await asyncio.wait_for(
                    bridge.run_prompt("req-race", "bomb"),
                    timeout=3.0,
                )
                return result
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        result = asyncio.run(run())

        assert result["status"] == "failed"
        assert result["error"] == "exploded"
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0
