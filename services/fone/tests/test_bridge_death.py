"""Tests for process death detection in OneRPCBridge (F2b — transport, etap 1)."""
from __future__ import annotations

import asyncio
import sys

import pytest

from fone.models import RpcCommand
from fone.rpc_bridge import (
    STDERR_TAIL_CHARS,
    STDERR_TAIL_LINES,
    OneRPCBridge,
    ProcessDiedError,
)

# ── Helper inline scripts ──

def _idle_exits(code: int) -> str:
    """Krótki skrypt: czyta stdin, exituje z podanym kodem."""
    return (
        f"import sys, time; "
        f"time.sleep(0.1); "
        f"sys.exit({code})"
    )


def _read_then_exit(code: int) -> str:
    """Czyta jeden wiersz ze stdin, potem exituje."""
    return (
        f"import sys, time; "
        f"sys.stdin.readline(); "
        f"time.sleep(0.05); "
        f"sys.exit({code})"
    )


def _read_cmd_then_exit() -> str:
    """Czyta komendę JSON ze stdin, odpowiada, potem exituje."""
    return (
        "import sys, json, time\n"
        "line = sys.stdin.readline()\n"
        "cmd = json.loads(line)\n"
        'print(json.dumps({"id": cmd["id"], "type": "response", "command": "prompt", "success": True}), flush=True)\n'
        "time.sleep(0.3)\n"
        "raise SystemExit(4)"
    )


def _long_running() -> str:
    """Skrypt długo żyjący, żeby test mógł go ubić."""
    return (
        "import time\n"
        "while True:\n"
        "    time.sleep(0.05)"
    )


# ── test_exit_event_and_code_on_idle_death ──

def test_exit_event_and_code_on_idle_death() -> None:
    """Proces exituje od razu — bridge widzi exit_code i ustawia exit_event."""
    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _idle_exits(7)],
    )

    async def run() -> None:
        await bridge.start()
        await asyncio.wait_for(bridge.exit_event.wait(), timeout=3.0)

    asyncio.run(run())

    assert bridge.exit_code == 7
    assert bridge._running is False
    assert bridge.exit_event.is_set()


# ── test_send_command_process_died ──

def test_send_command_process_died() -> None:
    """Proces exituje po wysłaniu komendy — send_command rzuca ProcessDiedError."""
    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _read_then_exit(5)],
    )

    async def run() -> None:
        await bridge.start()
        await asyncio.sleep(0.02)
        with pytest.raises(ProcessDiedError) as exc_info:
            await bridge.send_command(RpcCommand(id="c1", type="get_state"))
        assert exc_info.value.exit_code == 5
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0

    asyncio.run(run())


# ── test_run_prompt_mid_flight_death ──

def test_run_prompt_mid_flight_death() -> None:
    """Proces exituje w trakcie run_prompt — future dostaje ProcessDiedError."""
    bridge = OneRPCBridge(
        command_timeout=0.5,
        accept_timeout=0.3,
        rpc_command=[sys.executable, "-c", _read_cmd_then_exit()],
    )

    async def run() -> None:
        await bridge.start()
        await asyncio.sleep(0.02)
        with pytest.raises(ProcessDiedError) as exc_info:
            await bridge.run_prompt("req-death", "hi")
        assert exc_info.value.exit_code == 4
        assert len(bridge._pending) == 0
        assert len(bridge._prompt_waiters) == 0

    asyncio.run(run())


# ── test_stop_sets_exit_event ──

def test_stop_sets_exit_event() -> None:
    """stop() ustawia exit_event i exit_code z ubitego procesu."""
    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _long_running()],
    )

    async def run() -> None:
        await bridge.start()
        # Zapisz referencję do prawdziwego procesu przed stop
        proc = bridge._process
        assert proc is not None
        assert proc.returncode is None

        await bridge.stop()

        assert bridge.exit_event.is_set()
        # Proces ma zreapowany returncode (ubity przez terminate/kill)
        assert proc.returncode is not None

    asyncio.run(run())


# ── test_log_tag_in_logs ──

def test_log_tag_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    """log_tag → wszystkie logi z bridge zawierają tag w formacie one[session=...]"""
    import logging
    caplog.set_level(logging.INFO, logger="fone.rpc_bridge")

    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _long_running()],
        log_tag="ses42",
    )

    async def run() -> None:
        await bridge.start()
        await asyncio.sleep(0.1)
        await bridge.stop()

    asyncio.run(run())

    # Przynajmniej jeden rekord logu powinien zawierać ses42
    found = any("ses42" in record.message for record in caplog.records)
    assert found is True, f"Brak 'ses42' w logach: {[r.message for r in caplog.records]}"


# ── stderr tail / death cause (issue #58) ──


def _stderr_then_exit(message: str, code: int) -> str:
    """Proces, który loguje powód na stderr i exituje — bez odpowiedzi na stdin."""
    return (
        "import sys, time\n"
        f"print({message!r}, file=sys.stderr, flush=True)\n"
        "time.sleep(0.05)\n"
        f"sys.exit({code})"
    )


async def _wait_for_death(bridge: OneRPCBridge) -> None:
    """Czekaj w tej samej pętli na śmierć procesu i na domknięcie czytnika stderr."""
    await asyncio.wait_for(bridge.exit_event.wait(), timeout=5.0)
    if bridge._stderr_task is not None:
        await asyncio.wait_for(bridge._stderr_task, timeout=5.0)


def test_stderr_tail_and_death_error_carry_the_process_cause() -> None:
    """stderr procesu trafia do ogona mosta i do `ProcessDiedError.primary_cause()`."""
    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _stderr_then_exit("KeyError: 'id'", 1)],
    )

    async def run() -> None:
        await bridge.start()
        await _wait_for_death(bridge)

    asyncio.run(run())

    assert list(bridge.stderr_tail) == ["KeyError: 'id'"], list(bridge.stderr_tail)
    assert bridge.death_error is not None
    assert bridge.death_error.exit_code == 1
    assert bridge.death_error.primary_cause() == "KeyError: 'id'"


def test_pending_futures_get_the_death_error_with_stderr_tail() -> None:
    """Future czekające na odpowiedź dostają `ProcessDiedError` z ogonem stderr."""
    bridge = OneRPCBridge(
        command_timeout=2.0,
        accept_timeout=2.0,
        rpc_command=[sys.executable, "-c", _stderr_then_exit("boom in one", 4)],
    )

    async def run() -> None:
        await bridge.start()
        with pytest.raises(ProcessDiedError) as exc_info:
            await bridge.send_command(RpcCommand(id="c-tail", type="get_state"))
        # Czytnik stderr pracuje równolegle: ogon jest widokiem bufora mosta.
        for _ in range(200):
            if exc_info.value.primary_cause():
                break
            await asyncio.sleep(0.01)
        assert exc_info.value.primary_cause() == "boom in one", list(exc_info.value.stderr_tail)
        assert exc_info.value is bridge.death_error

    asyncio.run(run())


def test_stderr_tail_is_redacted_capped_and_bounded() -> None:
    """Ogon jest zredagowany, obcięty do limitu znaków i do limitu linii."""
    many = "\n".join(["api_key=supersecretvalue12345", "line-a", "line-b"])
    long_line = "x" * 900
    bridge = OneRPCBridge(
        command_timeout=0.5,
        rpc_command=[sys.executable, "-c", _stderr_then_exit(f"{many}\n{long_line}", 3)],
    )

    async def run() -> None:
        await bridge.start()
        await asyncio.wait_for(bridge.exit_event.wait(), timeout=5.0)
        if bridge._stderr_task is not None:
            await asyncio.wait_for(bridge._stderr_task, timeout=5.0)

    asyncio.run(run())

    tail = list(bridge.stderr_tail)
    assert tail, "most nie zapisał żadnej linii stderr"
    assert all(len(line) <= STDERR_TAIL_CHARS for line in tail), [len(x) for x in tail]
    assert "supersecretvalue12345" not in "\n".join(tail), tail
    assert any("[REDACTED]" in line for line in tail), tail
    assert len(tail) <= STDERR_TAIL_LINES, len(tail)
    assert bridge.death_error is not None
    assert bridge.death_error.primary_cause(), tail
