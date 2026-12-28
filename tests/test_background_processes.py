"""Managed background processes and the shell process-group contract (Issue #100).

These tests run real processes: the contract being verified is that ONE owns
the process groups it starts - on timeout, on cancellation, and at the session
boundary - and never touches a process group it did not start.  Nothing here
asserts ambient host state; every PID is one the test itself started.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from one.core import background_processes
from one.core.background_processes import (
    STATUS_EXITED,
    STATUS_RUNNING,
    STATUS_TERMINATED,
    BackgroundProcessRegistry,
    process_log_dir,
)
from one.tools.bash import bash_tool

_SLEEP_SEC = 30

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="process-group semantics are POSIX; Windows is best-effort"
)


# --------------------------------------------------------------------- helpers


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _wait_dead(*pids: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not any(_alive(pid) for pid in pids):
            return True
        await asyncio.sleep(0.05)
    return False


async def _read_pids(path: Path, expected: int = 1, timeout: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            pids = [int(part) for part in path.read_text(encoding="utf-8").split()]
            if len(pids) >= expected:
                return pids
        await asyncio.sleep(0.05)
    raise AssertionError(f"background command never reported its child PIDs in {path}")


def _group_pids(pgid: int) -> list[int]:
    """PIDs inside one process group, read from the process table."""
    proc = subprocess.run(
        ["ps", "-o", "pid=", "-g", str(pgid)],
        capture_output=True,
        text=True,
        check=False,
    )
    return [int(part) for part in proc.stdout.split()]


def _registry(tmp_path: Path) -> BackgroundProcessRegistry:
    """A registry with a short startup probe; each test terminates it explicitly."""
    return BackgroundProcessRegistry(log_dir=str(tmp_path / "processes"), startup_probe_sec=0.1)


async def _release(registry: BackgroundProcessRegistry) -> None:
    await registry.terminate_all(reason="test teardown")


# ------------------------------------------------- foreground group termination


@pytest.mark.asyncio
async def test_foreground_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    """A backgrounded child inside a foreground command dies with its group."""
    pids_file = tmp_path / "pids.txt"
    result = await bash_tool(
        str(tmp_path),
        f"sleep {_SLEEP_SEC} & echo $! > {pids_file}; sleep {_SLEEP_SEC}",
        timeout=1,
    )
    assert result["ok"] is False
    assert result["timedOut"] is True
    assert result["exitCode"] not in (None, 0)

    child_pid = (await _read_pids(pids_file))[0]
    assert _alive(child_pid) or await _wait_dead(child_pid)
    assert await _wait_dead(child_pid), "the shell's background child survived the timeout"


@pytest.mark.asyncio
async def test_foreground_cancellation_kills_the_whole_process_group(tmp_path: Path) -> None:
    """Abort/cancel path must not leave the started group running."""
    pids_file = tmp_path / "pids.txt"
    task = asyncio.create_task(
        bash_tool(
            str(tmp_path),
            f"sleep {_SLEEP_SEC} & echo $! > {pids_file}; sleep {_SLEEP_SEC}",
        )
    )
    child_pid = (await _read_pids(pids_file))[0]
    task.cancel()
    result = await task

    assert result["cancelled"] is True
    assert result["errorType"] == "CancelledError"
    assert await _wait_dead(child_pid), "the shell's background child survived the cancellation"


@pytest.mark.asyncio
async def test_bare_ampersand_timeout_points_at_the_tracked_path(tmp_path: Path) -> None:
    """The failure the old prompt invited now explains the managed alternative."""
    result = await bash_tool(str(tmp_path), f"sleep {_SLEEP_SEC} & echo started", timeout=1)
    assert result["timedOut"] is True
    assert "backgrounded a child" in result["output"]
    assert "background" in result["output"]
    # A plain foreground timeout keeps its original message.
    plain = await bash_tool(str(tmp_path), f"sleep {_SLEEP_SEC}", timeout=1)
    assert plain["output"].endswith("Command timed out")


# ----------------------------------------------------- tracked background starts


@pytest.mark.asyncio
async def test_background_launch_returns_pid_log_and_startup_status(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    started = time.monotonic()
    result = await bash_tool(
        str(tmp_path),
        f"echo ready; sleep {_SLEEP_SEC}",
        background=True,
        process_registry=registry,
    )
    elapsed = time.monotonic() - started

    try:
        assert result["ok"] is True
        assert result["background"] is True
        assert result["status"] == STATUS_RUNNING
        assert result["alive"] is True
        assert elapsed < 5, "a tracked launch must not wait for the command to finish"

        pid = result["pid"]
        assert pid == result["details"]["pid"]
        assert result["pgid"] == pid, "a tracked launch leads its own process group"
        assert Path(result["logPath"]).is_file()
        assert "ready" in Path(result["logPath"]).read_text(encoding="utf-8")
        assert _alive(pid)

        text = result["content"][0]["text"]
        assert f"PID {pid}" in text and result["logPath"] in text
        assert "session boundary" in text

        snapshots = registry.status(result["processId"])
        assert snapshots[0]["processId"] == result["processId"]
        assert snapshots[0]["status"] == STATUS_RUNNING

        stopped = await registry.terminate(result["processId"])
        assert stopped["status"] == STATUS_TERMINATED
        assert await _wait_dead(pid)
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_background_launch_reports_an_immediate_failure(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    try:
        result = await bash_tool(
            str(tmp_path),
            "echo startup failure >&2; exit 7",
            background=True,
            process_registry=registry,
        )
        assert result["ok"] is False
        assert result["status"] == STATUS_EXITED
        assert result["errorType"] == "BackgroundExitedImmediately"
        assert "startup failure" in result["output"]
        assert "startup failure" in result["content"][0]["text"]
        assert await _wait_dead(result["pid"])
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_background_launch_writes_output_to_the_reported_log(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    try:
        result = await bash_tool(
            str(tmp_path),
            "echo first; echo second >&2; sleep 0.5",
            background=True,
            process_registry=registry,
        )
        assert result["ok"] is True
        assert result["status"] == STATUS_RUNNING
        log_path = Path(result["logPath"])
        assert await _wait_dead(result["pid"])
        logged = log_path.read_text(encoding="utf-8")
        assert "first" in logged and "second" in logged, "stdout and stderr share the tracked log"
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_background_launch_without_a_registry_is_refused(tmp_path: Path) -> None:
    """No silent detach: the runtime refuses to start what it cannot track."""
    result = await bash_tool(str(tmp_path), f"sleep {_SLEEP_SEC}", background=True)
    assert result["ok"] is False
    assert result["background"] is False
    assert result["errorType"] == "BackgroundRegistryUnavailable"
    assert "cannot track" in result["error"]
    assert "pid" not in result


@pytest.mark.asyncio
async def test_registry_limit_is_enforced_instead_of_dropping_a_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = _registry(tmp_path)
    monkeypatch.setattr(background_processes, "MAX_TRACKED_PROCESSES", 1)
    try:
        first = await registry.start(f"sleep {_SLEEP_SEC}", str(tmp_path))
        assert first["ok"] is True

        second = await registry.start(f"sleep {_SLEEP_SEC}", str(tmp_path))
        assert second["ok"] is False
        assert second["errorType"] == "BackgroundLimitExceeded"
        assert "Stop one" in second["error"]
        assert registry.tracked_count == 1
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_registry_refuses_an_empty_command(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    try:
        result = await registry.start("   ", str(tmp_path))
        assert result["ok"] is False
        assert result["errorType"] == "BackgroundCommandMissing"
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_closed_registry_refuses_new_launches(tmp_path: Path) -> None:
    reg = BackgroundProcessRegistry(log_dir=str(tmp_path / "processes"), startup_probe_sec=0.0)
    await reg.terminate_all()
    result = await reg.start("echo too late", str(tmp_path))
    assert result["ok"] is False
    assert result["errorType"] == "BackgroundRegistryClosed"


# ------------------------------------------------------------- termination policy


@pytest.mark.asyncio
async def test_terminate_stops_every_process_in_the_tracked_group(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    pids_file = tmp_path / "children.txt"
    try:
        launched = await registry.start(
            f"sleep {_SLEEP_SEC} & echo $! > {pids_file}; sleep {_SLEEP_SEC}", str(tmp_path)
        )
        assert launched["status"] == STATUS_RUNNING
        child_pid = (await _read_pids(pids_file))[0]
        group_pids = _group_pids(launched["pgid"])
        assert launched["pid"] in group_pids and child_pid in group_pids

        stopped = await registry.terminate(launched["processId"])
        assert stopped["ok"] is True
        assert stopped["status"] == STATUS_TERMINATED
        assert await _wait_dead(launched["pid"], child_pid), "a child in the group survived termination"
        assert not _group_pids(launched["pgid"])
        assert registry.status(launched["processId"])[0]["terminatedByRuntime"] is True
    finally:
        await _release(registry)


@pytest.mark.asyncio
async def test_termination_leaves_unrelated_process_groups_running(tmp_path: Path) -> None:
    """Cleanup targets only what this registry started (Issue #100 criterion)."""
    registry = _registry(tmp_path)
    bystander = subprocess.Popen(
        ["sleep", str(_SLEEP_SEC)],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        tracked = await registry.start(f"sleep {_SLEEP_SEC}", str(tmp_path))
        assert tracked["pgid"] != bystander.pid

        summary = await registry.terminate_all(reason="test")
        assert [item["pid"] for item in summary["terminated"]] == [tracked["pid"]]
        assert await _wait_dead(tracked["pid"])
        assert _alive(bystander.pid), "runtime cleanup must not kill a process it did not start"
    finally:
        await _release(registry)
        try:
            os.killpg(bystander.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        bystander.wait()


@pytest.mark.asyncio
async def test_terminate_all_is_idempotent_and_reports_already_exited(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    launched = await registry.start("echo done", str(tmp_path))
    assert launched["status"] == STATUS_EXITED
    first = await registry.terminate_all()
    assert [item["processId"] for item in first["alreadyExited"]] == [launched["processId"]]
    assert first["terminated"] == []
    second = await registry.terminate_all()
    assert second["terminated"] == [] and second["alreadyExited"] == [] and second["ok"] is True


@pytest.mark.asyncio
async def test_unknown_process_id_is_reported_not_silently_ignored(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    try:
        result = await registry.terminate("bp-nope")
        assert result["ok"] is False
        assert result["errorType"] == "BackgroundProcessNotFound"
        assert registry.status("bp-nope") == []
    finally:
        await _release(registry)


def test_log_dir_keeps_transient_and_persistent_sessions_separate(tmp_path: Path) -> None:
    transient = process_log_dir(None, str(tmp_path / "blobs"), "s1")
    persistent = process_log_dir(str(tmp_path / "agent"), "", "s1")
    assert transient == str(tmp_path / "blobs" / "processes")
    assert persistent == str(tmp_path / "agent" / "processes" / "s1")


# ------------------------------------------------------ the session boundary owns it


class _Loader:
    """Minimal resource_loader stub with an agent_dir, like the real loader."""

    def __init__(self, agent_dir: str) -> None:
        self.agent_dir = agent_dir

    def get_system_prompt(self, selected_tools=None) -> str:
        return "test"


def _mk_agent(tmp_path: Path) -> Any:
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    return AgentSession(session, settings, registry, _Loader(str(tmp_path / "agent")), model, "medium")


@pytest.mark.asyncio
async def test_no_log_directory_until_a_background_process_is_started(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path)
    try:
        assert agent._background_processes is None
        assert not Path(agent._storage_dir, "processes").exists()
    finally:
        await agent.dispose()


@pytest.mark.asyncio
async def test_bash_dispatch_starts_a_tracked_process_and_owns_it(tmp_path: Path) -> None:
    """The advertised argument reaches the tool through the real dispatch path."""
    agent = _mk_agent(tmp_path)
    pid: int | None = None
    try:
        result = await agent._execute_tool_by_name(
            "bash",
            {"command": f"echo up; sleep {_SLEEP_SEC}", "background": True},
            timeout_sec=5,
        )
        assert result["ok"] is True
        assert result.get("background") is True, result
        assert result["status"] == STATUS_RUNNING
        pid = result["pid"]
        assert _alive(pid)
        assert agent._background_processes is not None
        assert agent._background_processes.tracked_count == 1
        assert str(result["logPath"]).startswith(agent._background_processes.log_dir)

        await agent.dispose()
        assert await _wait_dead(pid), "dispose must terminate the process group it started"
        pid = None
    finally:
        if pid is not None and _alive(pid):
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass


@pytest.mark.asyncio
async def test_session_dispose_terminates_tracked_processes(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path)
    registry = agent._background_process_registry()
    launched = await registry.start(f"sleep {_SLEEP_SEC}", str(tmp_path))
    assert launched["status"] == STATUS_RUNNING

    await agent.dispose()
    assert await _wait_dead(launched["pid"])
    assert registry.closed is True


@pytest.mark.asyncio
async def test_readonly_preset_never_reaches_the_background_launch(tmp_path: Path) -> None:
    """Capability policy still gates the shell tool, including background launches."""
    from one.core.tool_policy import ToolPolicy

    agent = _mk_agent(tmp_path)
    agent._tool_policy = ToolPolicy(frozenset())
    try:
        with pytest.raises(Exception) as exc:
            await agent._execute_tool_by_name(
                "bash", {"command": "sleep 1", "background": True}, timeout_sec=5
            )
        assert "bash" in str(exc.value) or "policy" in str(exc.value).lower()
        assert agent._background_processes is None
    finally:
        await agent.dispose()


@pytest.mark.asyncio
async def test_foreground_dispatch_stays_foreground(tmp_path: Path) -> None:
    """A bash call without the flag keeps the existing wait-and-capture contract."""
    agent = _mk_agent(tmp_path)
    try:
        result = await agent._execute_tool_by_name("bash", {"command": "echo foreground"}, timeout_sec=5)
        assert result["ok"] is True
        assert "foreground" in result["output"]
        assert "background" not in result
        assert agent._background_processes is None
    finally:
        await agent.dispose()


# ------------------------------------------------------------ prompt parity rules


def _policy_lines() -> tuple[str, ...]:
    from one.resources import resource_loader

    return resource_loader._MANAGED_PROCESS_POLICY_LINES


def test_neither_shared_prompt_keeps_the_blanket_prohibition() -> None:
    from one.resources.resource_loader import _BASE_PROMPT, _PRESET_TOOL_PROTOCOL

    for text in (_BASE_PROMPT, _PRESET_TOOL_PROTOCOL):
        assert "No background daemons" not in text
        assert "no background daemons" not in text
        assert "background daemons" not in text
        assert "infinite loops" not in text


def test_default_prompt_and_preset_protocol_share_the_identical_policy() -> None:
    from one.resources.resource_loader import (
        _BASE_PROMPT,
        _MANAGED_PROCESS_POLICY,
        _PRESET_TOOL_PROTOCOL,
        _apply_prompt_placeholders,
    )

    default_prompt = _apply_prompt_placeholders(_BASE_PROMPT, "- bash {}", 30)
    preset_prompt = _apply_prompt_placeholders(_PRESET_TOOL_PROTOCOL, "- bash {}", 30)

    for line in _policy_lines():
        assert line in default_prompt
        assert line in preset_prompt, "preset roles must not inherit a contradictory prohibition"
    assert _MANAGED_PROCESS_POLICY in default_prompt and _MANAGED_PROCESS_POLICY in preset_prompt
    assert "__MANAGED_PROCESS_POLICY__" not in default_prompt
    assert "__MANAGED_PROCESS_POLICY__" not in preset_prompt


def test_policy_keeps_the_prohibitions_that_remain() -> None:
    joined = "\n".join(_policy_lines())
    assert "Do not start detached background processes unnecessarily." in joined
    assert "unbounded" in joined or "unnecessarily" in joined
    assert "deadline" in joined
    assert "session boundary" in joined
    assert "background launch" in joined


@pytest.mark.asyncio
async def test_built_default_prompt_carries_the_policy(tmp_path: Path) -> None:
    from one.resources.resource_loader import DefaultResourceLoader

    loader = DefaultResourceLoader(
        cwd=str(tmp_path),
        agent_dir=str(tmp_path / "agent"),
        settings_manager=None,
        no_skills=True,
    )
    await loader.reload()
    prompt = loader.get_system_prompt(["read", "bash", "grep", "finish"])

    assert "RESOURCE CONTROL" in prompt
    for line in _policy_lines():
        assert line in prompt
    assert "- bash {command, timeout?, background?, progress_summary?}" in prompt


@pytest.mark.asyncio
async def test_built_preset_role_prompt_carries_the_policy(tmp_path: Path) -> None:
    from one.resources.resource_loader import DefaultResourceLoader

    loader = DefaultResourceLoader(
        cwd=str(tmp_path),
        agent_dir=str(tmp_path / "agent"),
        settings_manager=None,
        no_skills=True,
    )
    await loader.reload()
    prompt = loader.get_system_prompt(["read", "bash", "finish"], base_role="You are a test role.")

    assert "You are a test role." in prompt
    for line in _policy_lines():
        assert line in prompt


def test_advertised_bash_schema_matches_the_dispatched_arguments() -> None:
    from one.resources.resource_loader import TOOL_ARG_SCHEMAS
    from one.tools.index import all_tools

    schema = all_tools["bash"].schema
    assert "background" in schema["properties"]
    assert schema["properties"]["background"]["type"] == "boolean"
    assert schema["required"] == ["command"]
    assert schema["additionalProperties"] is False
    assert "background?" in TOOL_ARG_SCHEMAS["bash"]
    assert all_tools["bash"].execution_policy == "serial", "a launch is not an independent read"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_kill_group_helper_never_signals_a_bare_zero_group() -> None:
    from one.core.background_processes import _signal_group

    _signal_group(0, signal.SIGKILL)  # must return without signalling anything
    _signal_group(-1, signal.SIGKILL)


# ----------------------------------------------------------------- documentation parity


def test_docs_document_the_tracked_launch_and_the_ownership_rule() -> None:
    docs = Path(__file__).resolve().parents[1] / "website/src/content/docs/library/tool-execution.md"
    if not docs.exists():  # the docs portal is absent in the packaged test image
        pytest.skip("documentation portal is not present in this checkout")
    text = docs.read_text(encoding="utf-8")
    assert "## Tracked background processes" in text
    assert "start_new_session=True" in text
    for key in ("processId", "pid", "pgid", "logPath"):
        assert f"`{key}`" in text, f"the docs must report {key}"

    from one.core import background_processes as tracked

    # numbers the docs quote are the runtime's numbers
    assert f"at most {tracked.MAX_TRACKED_PROCESSES} tracked groups" in text
    assert f"({tracked.DEFAULT_TERM_GRACE_SEC:g} s)" in text

    # the docs describe the policy the shared prompts actually carry, and neither
    # side may keep promising the retired blanket prohibition
    joined = "\n".join(_policy_lines())
    assert "unnecessarily" in joined and "deadline" in joined
    assert "unnecessarily" in text and "deadline" in text
    assert "no background daemons" not in text.lower()
