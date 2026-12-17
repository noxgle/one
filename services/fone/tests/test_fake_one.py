"""Tests for the fake `one --mode rpc` subprocess."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

from fone.models import SessionEvent, parse_rpc_line

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "rpc"
FAKE_ONE = Path(__file__).resolve().parent / "fake_one.py"


class TestFakeOneDirect:
    """Direct subprocess test — feed commands, read stdout, parse with parse_rpc_line."""

    def test_happy_scenario(self) -> None:
        cmds_path = FIXTURES_DIR / "happy_path_cmds.jsonl"

        proc = subprocess.Popen(
            [sys.executable, str(FAKE_ONE), "--scenario", "happy"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        # Feed commands
        cmds = cmds_path.read_text().splitlines()
        proc.stdin.write("\n".join(cmds) + "\n")
        proc.stdin.close()

        # Read stdout until we have the text response
        output_lines: list[str] = []
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            output_lines.append(line)

        proc.wait(timeout=10)
        assert proc.returncode == 0

        # Parse all frames
        frames = [parse_rpc_line(l) for l in output_lines]

        # Frame 0: prompt acceptance
        assert len(frames) >= 1
        first = frames[0]
        assert isinstance(first, dict) or hasattr(first, "command")
        # The first frame should be an RpcResponse with command="prompt"
        # Since parse_rpc_line returns objects, check via dict
        first_json = json.loads(output_lines[0])
        assert first_json["type"] == "response"
        assert first_json["command"] == "prompt"
        assert first_json["success"] is True

        # At least 3 SessionEvents (agent_start, message_start, message_end, etc.)
        session_events = [
            l for l in output_lines
            if json.loads(l).get("type") not in ("response",)
        ]
        assert len(session_events) >= 3

        # find wait_for_idle response
        barrier_frame = None
        text_frame = None
        for line in output_lines:
            d = json.loads(line)
            if d.get("command") == "wait_for_idle":
                barrier_frame = d
            if d.get("command") == "get_last_assistant_text":
                text_frame = d

        assert barrier_frame is not None
        assert barrier_frame["success"] is True
        assert barrier_frame["command"] == "wait_for_idle"

        assert text_frame is not None
        assert text_frame["data"]["text"] == "ok"

    def test_tool_scenario(self) -> None:
        cmds_path = FIXTURES_DIR / "tool_call_cmds.jsonl"

        proc = subprocess.Popen(
            [sys.executable, str(FAKE_ONE), "--scenario", "tool"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        cmds = cmds_path.read_text().splitlines()
        proc.stdin.write("\n".join(cmds) + "\n")
        proc.stdin.close()

        output_lines: list[str] = []
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if line:
                output_lines.append(line)

        proc.wait(timeout=10)
        assert proc.returncode == 0

        # Find text response
        text_frame = None
        for line in output_lines:
            d = json.loads(line)
            if d.get("command") == "get_last_assistant_text":
                text_frame = d

        assert text_frame is not None
        assert text_frame["data"]["text"] == "Plik zawiera: hello"

    def test_error_scenario(self) -> None:
        cmds_path = FIXTURES_DIR / "prompt_error_cmds.jsonl"

        proc = subprocess.Popen(
            [sys.executable, str(FAKE_ONE), "--scenario", "error"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        cmds = cmds_path.read_text().splitlines()
        proc.stdin.write("\n".join(cmds) + "\n")
        proc.stdin.close()

        output_lines: list[str] = []
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            line = line.strip()
            if line:
                output_lines.append(line)

        proc.wait(timeout=10)
        assert proc.returncode == 0

        # Should contain prompt_error
        error_found = False
        for line in output_lines:
            d = json.loads(line)
            if d.get("type") == "prompt_error":
                error_found = True
                assert "Model call failed: connection refused" in d.get("error", "")

        assert error_found is True


class TestFakeOneE2E:
    """End-to-end test through OneRPCBridge with rpc_command override."""

    def test_bridge_e2e_happy(self) -> None:
        """Use OneRPCBridge with fake_one.py as the 'one' subprocess."""
        from fone.rpc_bridge import OneRPCBridge

        fake_one_path = Path(__file__).resolve().parent / "fake_one.py"
        abs_path = str(fake_one_path.resolve())

        _bridge_ref: OneRPCBridge | None = None

        async def run() -> dict:
            nonlocal _bridge_ref
            _bridge_ref = bridge = OneRPCBridge(
                command_timeout=5.0,
                accept_timeout=5.0,
                text_fetch_timeout=5.0,
                rpc_command=[sys.executable, abs_path, "--scenario", "happy"],
            )
            bridge.text_fetch_timeout = 5.0
            await bridge.start()

            try:
                result = await bridge.run_prompt("e2e-1", "Say hello")
            finally:
                await bridge.stop()

            return result

        result = asyncio.run(run())
        bridge = _bridge_ref  # type: ignore[assignment]

        assert result["status"] == "completed"
        assert result["result_text"] == "ok"
        assert result["event_count"] > 0
        assert result["error"] is None
        # Cleanup verification
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0

    def test_bridge_e2e_error(self) -> None:
        """Use OneRPCBridge with fake_one.py --scenario error."""
        from fone.rpc_bridge import OneRPCBridge

        fake_one_path = Path(__file__).resolve().parent / "fake_one.py"
        abs_path = str(fake_one_path.resolve())

        _bridge_ref: OneRPCBridge | None = None

        async def run() -> dict:
            nonlocal _bridge_ref
            _bridge_ref = bridge = OneRPCBridge(
                command_timeout=5.0,
                accept_timeout=5.0,
                text_fetch_timeout=5.0,
                rpc_command=[sys.executable, abs_path, "--scenario", "error"],
            )
            await bridge.start()

            try:
                result = await bridge.run_prompt("e2e-err-1", "Say hello")
            finally:
                await bridge.stop()

            return result

        result = asyncio.run(run())
        bridge = _bridge_ref  # type: ignore[assignment]

        assert result["status"] == "failed"
        assert "Model call failed" in result.get("error", "")
        # Po stop() mapy muszą być puste
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0
