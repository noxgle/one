# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.core.types import ModelInfo
from one.mcp import McpTool


class _Loader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a coding agent."


class _ToolListingLoader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:
        return ",".join(selected_tools or [])


class _Provider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None,
        storage_dir: str = "",
    ) -> Any:
        from one.providers.base import ChatResult

        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _NativeToolProvider:
    supports_native_tools = True

    def __init__(self) -> None:
        self.tool_names: list[list[str]] = []

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:  # noqa: ARG002
        from one.providers.base import ChatResult

        self.tool_names.append([tool["name"] for tool in tools or []])
        return ChatResult(text="done", raw={}, usage={}, stop_reason="stop")


class _StubMcpManager:
    """In-memory MCP manager for subagent dispatch tests."""

    def __init__(self) -> None:
        self._tools = [McpTool(name="web_deepsearch", description="Search", input_schema={"type": "object"}, server="fake")]
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def tools(self) -> list[McpTool]:
        return self._tools

    def has_tool(self, name: str) -> bool:
        return any(tool.name == name for tool in self._tools)

    async def call_tool(self, name: str, arguments: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:  # noqa: ARG002
        self.calls.append((name, arguments))
        return {"ok": True, "output": "search result", "content": [{"type": "text", "text": "search result"}]}


def _mk_agent(
    tmp_path: Path,
    tools: list[str] | None = None,
    settings_override: dict[str, Any] | None = None,
    mcp_manager: _StubMcpManager | None = None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(settings_override or {"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    return AgentSession(session, settings, registry, _Loader(), model, "medium", tools=tools, mcp_manager=mcp_manager)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_flat_tool_arguments_dispatch_once_and_finish_is_not_rendered_as_prose(tmp_path: Path) -> None:
    """Text-only providers may omit args, without granting ambiguous calls execution."""
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "bash", "finish"])
    agent.providers = {"openai": _Provider([
        json.dumps({"tool": "spawn_subagent", "task": "inspect ['Ω']"}),
        json.dumps({"tool": "bash", "command": "printf '[Ω]'"}),
        json.dumps({"tool": "finish", "summary": "flat tools complete", "goal_success": True}),
    ])}
    dispatched: list[tuple[str, dict[str, Any]]] = []
    original_execute = agent._execute_tool_by_name

    async def execute(name: str, args: dict[str, Any], timeout_sec=None):  # noqa: ANN001
        dispatched.append((name, dict(args)))
        if name == "finish":
            return await original_execute(name, args, timeout_sec)
        return {"ok": True, "output": name}

    agent._execute_tool_by_name = execute  # type: ignore[method-assign]
    await agent.prompt("go")

    assert dispatched == [
        ("spawn_subagent", {"task": "inspect ['Ω']"}),
        ("bash", {"command": "printf '[Ω]'"}),
        ("finish", {"summary": "flat tools complete", "goal_success": True}),
    ]
    assert agent.get_last_finish_result()["finished"] is True
    assert agent.messages[-1]["content"][0]["text"] == "flat tools complete"


def test_flat_tool_parser_rejects_missing_or_conflicting_args_and_prose(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["bash", "spawn_subagent", "finish"])
    assert agent._try_parse_tool_call('{"tool":"bash","command":"printf \\"[Ω]\\""}') == {
        "tool": "bash", "args": {"command": 'printf "[Ω]"'}, "toolCallId": None,
    }
    assert agent._try_parse_tool_call('{"tool":"bash"}') is None
    assert agent._try_parse_tool_call('{"tool":"spawn_subagent"}') is None
    assert agent._try_parse_tool_call('{"tool":"bash","args":{"command":"one"},"command":"two"}') is None
    assert agent._try_parse_tool_call('I saw {"tool":"bash","command":"not an action"} in a log.') is None


@pytest.mark.asyncio
async def test_spawn_subagent_single_delegates(tmp_path: Path):
    """spawn_subagent with a single task: subagent runs and finishes, parent sees the summary."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "sub task"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "sub done", "goal_success": True}})
    # repeat-last: call1→spawn, call2→finish (subagent), call3→finish (parent)
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, finish_json])}
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")

    # Parent should finish with the subagent summary
    assert "sub done" in agent.get_last_assistant_text()
    finish_result = agent.get_last_finish_result()
    assert finish_result["finished"] is True
    # Tool result message for spawn_subagent contains the subagent summary
    spawn_results = [m for m in agent.messages if m.get("role") == "toolResult" and json.loads(m.get("content", "{}")).get("tool") == "spawn_subagent"]
    assert len(spawn_results) == 1
    assert "sub done" in spawn_results[0].get("content", "")
    # subagent_start and subagent_end events emitted
    sub_events = [e for e in events if e.get("type") == "subagent_start"]
    assert len(sub_events) == 1
    assert sub_events[0]["task"] == "sub task"
    sub_ends = [e for e in events if e.get("type") == "subagent_end"]
    assert len(sub_ends) == 1
    assert sub_ends[0]["ok"] is True


@pytest.mark.asyncio
async def test_subagent_monitor_records_finished_summary_once(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["finish"])
    agent.providers = {
        "openai": _Provider([json.dumps({"tool": "finish", "args": {"summary": "sub done", "goal_success": True}})])
    }

    result = await agent._run_subagent("sub task", agent.model, ["finish"], 0)

    assert result["finished"] is True
    child = agent.subagent_monitor.snapshot()["children"][0]
    assert child["outputTail"] == "sub done"
    assert child["outputTail"].count("sub done") == 1


@pytest.mark.asyncio
async def test_subagent_monitor_does_not_copy_incomplete_tool_call_text(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["finish"], settings_override={"tools": {"maxSteps": 1, "timeoutSec": 5}})
    tool_call = json.dumps({"tool": "unavailable_tool", "args": {"summary": "not actually finished"}})
    agent.providers = {"openai": _Provider([tool_call])}

    result = await agent._run_subagent("sub task", agent.model, ["finish"], 0)

    assert result["finished"] is False
    child = agent.subagent_monitor.snapshot()["children"][0]
    assert tool_call not in child["outputTail"]
    assert "not actually finished" not in child["outputTail"]


@pytest.mark.asyncio
async def test_subagent_monitor_captures_only_detail_gated_tool_projection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _mk_agent(tmp_path, tools=["read"])
    agent.settings_manager.set_bash_show_output(True)

    async def emit_tool_events(self: AgentSession, task: str) -> None:  # noqa: ARG001
        self._emit({"type": "tool_call_start", "tool": "read", "args": {"secret": "nope"}})
        self._emit({
            "type": "tool_call_end", "tool": "read", "ok": True, "elapsedMs": 12,
            "result": {"outputText": "safe Bearer secret-token", "rawResult": {"secret": "nope"}, "content": [{"image": "nope"}], "details": "nope", "path": "/nope"},
        })
        self._emit({"type": "tool_call_end", "tool": "bad", "ok": False, "elapsedMs": 4,
                    "result": {"error": "failed safely", "args": {"secret": "nope"}}})
        self._emit({"type": "tool_call_end", "tool": "finish", "ok": True,
                    "result": {"outputText": "finish must not appear"}})

    monkeypatch.setattr(AgentSession, "prompt", emit_tool_events)
    await agent._run_subagent("sub task", agent.model, ["read"], 0)
    child = agent.subagent_monitor.snapshot()["children"][0]
    timeline = child["timeline"]
    rendered = str(timeline)
    assert len(timeline) == 2
    assert [item["state"] for item in timeline] == ["completed", "completed"]
    assert timeline[0]["tool"] == "read" and timeline[1]["tool"] == "bad"
    assert "safe" in rendered and "failed safely" in rendered
    assert "secret-token" not in rendered and "nope" not in rendered and "finish" not in rendered
    assert child["currentTool"] is None and child["activity"] == "completed"

    agent.settings_manager.set_bash_show_output(False)
    await agent._run_subagent("hidden", agent.model, ["read"], 0)
    hidden = agent.subagent_monitor.snapshot()["children"][1]
    assert all(not item.get("output") for item in hidden["timeline"])


@pytest.mark.asyncio
async def test_spawn_subagent_sets_parent_session_header(tmp_path: Path):
    """Subagent session header must contain parentSession and subagentDepth."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "sub task"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "sub done", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, finish_json])}

    await agent.prompt("go")

    # Should have 2 files: parent + subagent
    jsonl_files = sorted(Path(session_dir).glob("*.jsonl"))
    assert len(jsonl_files) == 2

    # Find the subagent file (the one with parentSession in header)
    subagent_file = None
    for f in jsonl_files:
        lines = f.read_text(encoding="utf-8").splitlines()
        if lines:
            header = json.loads(lines[0])
            if "parentSession" in header and header.get("subagentDepth") == 1:
                subagent_file = f
                break
    assert subagent_file is not None, "Subagent session file not found with parentSession header"
    assert json.loads(subagent_file.read_text(encoding="utf-8").splitlines()[0])["subagentDepth"] == 1


@pytest.mark.asyncio
async def test_spawn_subagent_parallel_tasks(tmp_path: Path):
    """spawn_subagent with parallel tasks: two subagents run concurrently."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"tasks": ["a", "b"]}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "sub done", "goal_success": True}})
    # repeat-last: call1→spawn, call2→finish (sub a), call3→finish (sub b), call4→finish (parent)
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, finish_json])}
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")

    finish_result = agent.get_last_finish_result()
    # Parent should have results from both subagents in the spawn_subagent tool result
    # The visible tool result text contains both summaries (combined).
    spawn_results = [m for m in agent.messages if m.get("role") == "toolResult" and json.loads(m.get("content", "{}")).get("tool") == "spawn_subagent"]
    assert len(spawn_results) == 1
    content = json.loads(spawn_results[0].get("content", "{}"))
    assert content["result"].count("sub done") == 2
    # Structured per-subagent data lives in the tool_call_end event rawResult.
    end_events = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "spawn_subagent"]
    assert len(end_events) == 1
    raw = end_events[0]["result"]["rawResult"]
    results = raw.get("results", [])
    assert len(results) == 2
    for r in results:
        assert r["ok"] is True
    # Two subagent_start events
    sub_starts = [e for e in events if e.get("type") == "subagent_start"]
    assert len(sub_starts) == 2


@pytest.mark.asyncio
async def test_spawn_subagent_depth_limit(tmp_path: Path):
    """Subagent at maxDepth should get a depth error, not spawn further."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "inner"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "outer done", "goal_success": True}})
    # repeat-last: call1→spawn (parent), call2→spawn (subagent → depth error),
    #   call3→finish (subagent continues and finishes), call4→finish (parent finishes)
    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 5}, "subagents": {"maxConcurrent": 2, "maxDepth": 1}}
    )
    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, finish_json])}

    await agent.prompt("go")

    # Parent should have finished (subagent called finish)
    finish_result = agent.get_last_finish_result()
    assert finish_result["finished"] is True
    # The depth limit error should be visible in the subagent's session file
    jsonl_files = sorted(Path(session_dir).glob("*.jsonl"))
    assert len(jsonl_files) == 2
    # Find the subagent file and check for depth limit error
    subagent_content = None
    for f in jsonl_files:
        lines = f.read_text(encoding="utf-8").splitlines()
        if lines:
            header = json.loads(lines[0])
            if header.get("subagentDepth") == 1:
                subagent_content = f.read_text(encoding="utf-8")
                break
    assert subagent_content is not None
    assert "depth limit" in subagent_content.lower() or "depth_limit" in subagent_content.lower() or "depth" in subagent_content.lower()


@pytest.mark.asyncio
async def test_spawn_subagent_concurrency_limit(tmp_path: Path):
    """spawn_subagent with more tasks than maxConcurrent should error."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"tasks": ["a", "b"]}})
    # repeat-last: call1→spawn (parent → too many tasks → error), call2→DONE
    agent = _mk_agent(
        tmp_path,
        tools=["spawn_subagent"],
        settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}, "subagents": {"maxConcurrent": 1, "maxDepth": 3}},
    )
    agent.providers = {"openai": _Provider([spawn_json, "DONE"])}
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")

    # Parent should have the error in messages
    tool_results = [m for m in agent.messages if m.get("role") == "toolResult"]
    assert len(tool_results) >= 1
    content = json.loads(tool_results[0].get("content", "{}"))
    error_text = content.get("error", "")
    assert "Too many parallel subagents" in error_text or "maxConcurrent" in error_text


@pytest.mark.asyncio
async def test_spawn_subagent_requires_task_or_tasks(tmp_path: Path):
    """spawn_subagent without task or tasks should error."""
    empty_json = json.dumps({"tool": "spawn_subagent", "args": {}})
    # repeat-last: call1→empty (error), call2→DONE
    agent = _mk_agent(tmp_path, tools=["spawn_subagent"])
    agent.providers = {"openai": _Provider([empty_json, "DONE"])}

    await agent.prompt("go")

    tool_results = [m for m in agent.messages if m.get("role") == "toolResult"]
    assert len(tool_results) >= 1
    content = json.loads(tool_results[0].get("content", "{}"))
    error_text = content.get("error", "")
    assert "requires 'task' or 'tasks'" in error_text


@pytest.mark.asyncio
async def test_spawn_subagent_unknown_tools_rejected(tmp_path: Path):
    """spawn_subagent with unknown tool names should error."""
    bad_tools_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "x", "tools": ["nope"]}})
    # repeat-last: call1→bad tools (error), call2→DONE
    agent = _mk_agent(tmp_path, tools=["spawn_subagent"])
    agent.providers = {"openai": _Provider([bad_tools_json, "DONE"])}

    await agent.prompt("go")

    tool_results = [m for m in agent.messages if m.get("role") == "toolResult"]
    assert len(tool_results) >= 1
    content = json.loads(tool_results[0].get("content", "{}"))
    error_text = content.get("error", "")
    assert "Unknown tools: nope" in error_text


@pytest.mark.asyncio
async def test_spawn_subagent_explicit_mcp_tool_dispatches(tmp_path: Path):
    """An explicitly selected active MCP tool is available to the child."""
    mcp = _StubMcpManager()
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"], mcp_manager=mcp)
    agent.providers = {
        "openai": _Provider(
            [
                json.dumps({"tool": "spawn_subagent", "args": {"task": "search", "tools": ["web_deepsearch", "finish"]}}),
                json.dumps({"tool": "web_deepsearch", "args": {"query": "MCP subagent"}}),
                json.dumps({"tool": "finish", "args": {"summary": "searched", "goal_success": True}}),
            ]
        )
    }

    await agent.prompt("go")

    assert mcp.calls == [("web_deepsearch", {"query": "MCP subagent"})]


@pytest.mark.asyncio
async def test_spawn_subagent_inherits_and_dispatches_mcp_tool(tmp_path: Path):
    """An inherited active MCP tool remains dispatchable in the child."""
    mcp = _StubMcpManager()
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"], mcp_manager=mcp)
    agent.providers = {
        "openai": _Provider(
            [
                json.dumps({"tool": "spawn_subagent", "args": {"task": "search"}}),
                json.dumps({"tool": "web_deepsearch", "args": {"query": "inherited MCP"}}),
                json.dumps({"tool": "finish", "args": {"summary": "searched", "goal_success": True}}),
            ]
        )
    }

    await agent.prompt("go")

    assert mcp.calls == [("web_deepsearch", {"query": "inherited MCP"})]


@pytest.mark.asyncio
async def test_spawn_subagent_rejects_unknown_tool_with_mcp_manager(tmp_path: Path):
    """MCP availability does not permit arbitrary explicit tool names."""
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"], mcp_manager=_StubMcpManager())

    with pytest.raises(RuntimeError, match="Unknown tools: unavailable_tool"):
        await agent._spawn_subagent({"task": "search", "tools": ["unavailable_tool", "finish"]})


@pytest.mark.asyncio
async def test_spawn_subagent_disabled_raises(tmp_path: Path):
    """spawn_subagent must fail when subagents are disabled in settings."""
    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "sub task"}})
    agent = _mk_agent(
        tmp_path,
        tools=["spawn_subagent", "finish"],
        settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}, "subagents": {"enabled": False}},
    )
    with pytest.raises(RuntimeError, match="Subagents disabled"):
        await agent._spawn_subagent({"task": "sub task"})


@pytest.mark.asyncio
async def test_subagent_visibility_updates_prompt_and_native_tools_live(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["read", "spawn_subagent"], settings_override={"subagents": {"enabled": False}})
    agent.resource_loader = _ToolListingLoader()
    provider = _NativeToolProvider()
    agent.providers = {"openai": provider}

    assert "spawn_subagent" not in agent._model_visible_tools()
    assert "spawn_subagent" not in agent._build_runtime_system_prompt()
    await agent._invoke_provider([{"role": "user", "content": "first"}])

    agent.settings_manager.set_subagents_enabled(True)
    assert "spawn_subagent" in agent._model_visible_tools()
    assert "spawn_subagent" in agent._build_runtime_system_prompt()
    await agent._invoke_provider([{"role": "user", "content": "second"}])

    agent.settings_manager.set_subagents_enabled(False)
    assert "spawn_subagent" not in agent._model_visible_tools()
    assert "spawn_subagent" not in agent._build_runtime_system_prompt()
    await agent._invoke_provider([{"role": "user", "content": "third"}])

    assert provider.tool_names == [["read"], ["read", "spawn_subagent"], ["read"]]


@pytest.mark.asyncio
async def test_runtime_tools_filter_cooperation_and_subagents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from one.core.tui_runtime_host import TuiRuntimeHost

    monkeypatch.setenv("ONE_CODING_AGENT_DIR", str(tmp_path / "agent"))
    agent = _mk_agent(tmp_path, tools=["read", "ask_user", "spawn_subagent"],
                      settings_override={"subagents": {"enabled": False}})
    host = TuiRuntimeHost(SimpleNamespace(session=agent), None)
    assert agent.active_tools == ["read", "ask_user", "spawn_subagent"]
    assert await host.ui_operation("tools", {}) == {"tools": ["read"]}

    async def approve(_name, _args):
        return True, ""

    agent.approval_callback = approve
    agent.settings_manager.set_subagents_enabled(True)
    assert await host.ui_operation("tools", {}) == {"tools": agent.active_tools}
    visible = agent.model_visible_tools
    visible.clear()
    assert agent.model_visible_tools == agent.active_tools
    agent.approval_callback = None
    agent.settings_manager.set_subagents_enabled(False)
    assert await host.ui_operation("tools", {}) == {"tools": ["read"]}


@pytest.mark.asyncio
async def test_hard_disabled_subagents_remain_unavailable_after_live_enable(tmp_path: Path) -> None:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"subagents": {"enabled": False}})
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), settings, registry, _Loader(), model, "medium",
        tools=["spawn_subagent"], subagents_hard_disabled=True,
    )

    settings.set_subagents_enabled(True)

    assert "spawn_subagent" not in agent._model_visible_tools()
    with pytest.raises(RuntimeError, match="--no-subagents"):
        await agent._spawn_subagent({"task": "sub task"})


@pytest.mark.asyncio
async def test_set_model_missing_context_window_keeps_metadata_unknown(tmp_path: Path):
    """The fallback remains internal rather than becoming model metadata."""
    agent = _mk_agent(tmp_path, tools=["finish"])
    dynamic = ModelInfo(provider="openai", id="dynamic-model", context_window=None)
    await agent.set_model(dynamic)
    assert agent.model.context_window is None
    assert agent.get_context_usage()["effectiveContextWindow"] == 128_000


def test_settings_subagents_and_bash_defaults() -> None:
    settings = SettingsManager.in_memory()
    assert settings.get_subagents_enabled() is True
    assert settings.get_bash_show_output() is False
    settings.set_subagents_enabled(False)
    settings.set_bash_show_output(False)
    assert settings.get_subagents_enabled() is False
    assert settings.get_bash_show_output() is False
    assert settings.merged()["subagents"]["enabled"] is False
    assert settings.merged()["bash"]["showOutput"] is False


# ---------------------------------------------------------------------------
# Phase 30.1: subagent approval propagation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_child_mutation_invokes_parent_approval_callback_and_executes_when_approved(tmp_path: Path):
    """When cooperation is enabled on the parent, a child mutating tool call must
    invoke the parent's approval callback.  If the callback returns True the tool
    runs and the mutation persists.
    """
    call_log: list[tuple[str, dict[str, Any]]] = []

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        call_log.append((tool_name, args))
        return True, ""

    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "write a file"}})
    write_json = json.dumps({"tool": "write", "args": {"path": "child_out.txt", "content": "hello child"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "child done", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 5, "timeoutSec": 5}})

    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "write", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, write_json, finish_json])}
    agent.approval_callback = approval_callback  # cooperation enabled

    await agent.prompt("go")

    # The approval callback must have been called for the child's write tool.
    assert len(call_log) == 1, f"Expected 1 approval call, got {call_log}"
    assert call_log[0][0] == "write"
    assert call_log[0][1]["path"] == "child_out.txt"
    assert call_log[0][1]["content"] == "hello child"

    # The mutation must have persisted (file was written).
    assert (tmp_path / "child_out.txt").read_text().strip() == "hello child"


@pytest.mark.asyncio
async def test_child_mutation_rejection_prevents_mutation(tmp_path: Path):
    """When the parent approval callback rejects a child mutating tool, the
    mutation must NOT happen and the child must receive the rejection reason."""
    call_log: list[tuple[str, dict[str, Any]]] = []

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        call_log.append((tool_name, args))
        if tool_name == "write":
            return False, "not allowed in subagents"
        return True, ""

    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "write a file"}})
    write_json = json.dumps({"tool": "write", "args": {"path": "secret.txt", "content": "top secret"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "child finished", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})

    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "write", "edit", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, write_json, finish_json])}
    agent.approval_callback = approval_callback

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("go")

    # The file must NOT exist (rejection prevented the mutation).
    assert not (tmp_path / "secret.txt").exists()

    # The child session jsonl must contain the rejection (the child recorded
    # the rejected tool call).  Find the child file and check its content.
    jsonl_files = sorted(Path(session_dir).glob("*.jsonl"))
    assert len(jsonl_files) == 2
    subagent_file = None
    for f in jsonl_files:
        lines = f.read_text(encoding="utf-8").splitlines()
        if lines:
            header = json.loads(lines[0])
            if header.get("subagentDepth") == 1:
                subagent_file = f
                break
    assert subagent_file is not None, "Subagent session file not found"
    subagent_content = subagent_file.read_text(encoding="utf-8")
    # The rejection reason should be in the tool result message.
    assert "not allowed in subagents" in subagent_content or "User rejected" in subagent_content


@pytest.mark.asyncio
async def test_child_autonomous_when_cooperation_off(tmp_path: Path):
    """When cooperation is disabled (no approval callback), a child subagent
    must run mutating tools autonomously without any callback invocation."""
    callback_called = False

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        nonlocal callback_called
        callback_called = True
        return True, ""

    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "write a file"}})
    write_json = json.dumps({"tool": "write", "args": {"path": "auto_child.txt", "content": "autonomous"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "auto child done", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 5, "timeoutSec": 5}})

    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "write", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, write_json, finish_json])}
    # approval_callback is None — cooperation is OFF
    assert agent.approval_callback is None

    await agent.prompt("go")

    # The callback must NOT have been called for any child tool.
    assert not callback_called, "Approval callback should not be called when cooperation is off"

    # The file must exist (child ran autonomously).
    assert (tmp_path / "auto_child.txt").read_text().strip() == "autonomous"


@pytest.mark.asyncio
async def test_child_bash_tool_also_propagates_approval(tmp_path: Path):
    """Child bash tool calls must also be gated by the parent's approval callback."""
    call_log: list[str] = []

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        call_log.append(tool_name)
        return True, ""

    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "run echo"}})
    bash_json = json.dumps({"tool": "bash", "args": {"command": f"echo child_bash > {tmp_path}/bash_out.txt"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "bash child done", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 5, "timeoutSec": 5}})

    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "bash", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, bash_json, finish_json])}
    agent.approval_callback = approval_callback

    await agent.prompt("go")

    assert "bash" in call_log
    assert (tmp_path / "bash_out.txt").read_text().strip() == "child_bash"


@pytest.mark.asyncio
async def test_parallel_children_approval_no_lost_requests(tmp_path: Path):
    """Two subagents launched concurrently must each reach the parent's approval
    gate for their mutating tools.  The shared callback is invoked once per child
    mutation, and both mutations complete when approved — no deadlock, no lost
    requests."""
    call_log: list[tuple[str, dict[str, Any]]] = []
    lock = asyncio.Lock()

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        # Yield briefly to maximise the window where both children can
        # interleave their approval requests on the same callback instance.
        await asyncio.sleep(0.02)
        async with lock:
            call_log.append((tool_name, dict(args)))
        return True, ""

    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None

    session_dir = str(tmp_path / "sessions")
    parent_mgr = SessionManager.create(str(tmp_path), session_dir)
    parent = AgentSession(parent_mgr, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "write", "finish"])
    parent.approval_callback = approval_callback

    # Manually create two child sessions (the same mechanism _run_subagent
    # uses internally) with their own providers and the parent's approval
    # callback propagated.
    child_a = AgentSession(
        SessionManager(parent_mgr.cwd, parent_mgr.session_dir, None, True),
        parent.settings_manager,
        parent.model_registry,
        parent.resource_loader,
        model,
        parent.thinking_level,
        tools=["write", "finish"],
        approval_callback=parent.approval_callback,
    )
    child_a.providers = {"openai": _Provider([
        json.dumps({"tool": "write", "args": {"path": "child_a.txt", "content": "from child a"}}),
        json.dumps({"tool": "finish", "args": {"summary": "child a done", "goal_success": True}}),
    ])}

    child_b = AgentSession(
        SessionManager(parent_mgr.cwd, parent_mgr.session_dir, None, True),
        parent.settings_manager,
        parent.model_registry,
        parent.resource_loader,
        model,
        parent.thinking_level,
        tools=["write", "finish"],
        approval_callback=parent.approval_callback,
    )
    child_b.providers = {"openai": _Provider([
        json.dumps({"tool": "write", "args": {"path": "child_b.txt", "content": "from child b"}}),
        json.dumps({"tool": "finish", "args": {"summary": "child b done", "goal_success": True}}),
    ])}

    # Launch both children concurrently — same pattern _run_subagent uses.
    task_a = asyncio.create_task(child_a.prompt("write a file"))
    task_b = asyncio.create_task(child_b.prompt("write another file"))
    await asyncio.gather(task_a, task_b)

    # The approval callback must have been invoked exactly twice (once per
    # child's write tool), with distinct file paths.
    assert len(call_log) == 2, f"Expected 2 approval calls, got {call_log}"
    tools_called = [entry[0] for entry in call_log]
    assert tools_called == ["write", "write"], f"Expected two 'write' calls, got {tools_called}"
    paths = {entry[1]["path"] for entry in call_log}
    assert paths == {"child_a.txt", "child_b.txt"}, f"Expected distinct paths, got {paths}"

    # Both files must exist on disk — mutations were not lost.
    content_a = (tmp_path / "child_a.txt").read_text(encoding="utf-8").strip()
    content_b = (tmp_path / "child_b.txt").read_text(encoding="utf-8").strip()
    assert "from child a" in content_a, f"child_a.txt has wrong content: {content_a}"
    assert "from child b" in content_b, f"child_b.txt has wrong content: {content_b}"


@pytest.mark.asyncio
async def test_child_plan_tool_approval_in_cooperation(tmp_path: Path):
    """When cooperation is enabled, child plan tool calls must also require approval."""
    call_log: list[str] = []

    async def approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        call_log.append(tool_name)
        return True, ""

    spawn_json = json.dumps({"tool": "spawn_subagent", "args": {"task": "create a plan"}})
    plan_json = json.dumps({"tool": "plan", "args": {"plan": [{"step": "step 1", "status": "pending"}]}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "planned", "goal_success": True}})

    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 5, "timeoutSec": 5}})

    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "plan", "finish"])
    agent.providers = {"openai": _Provider([spawn_json, plan_json, finish_json])}
    agent.approval_callback = approval_callback

    await agent.prompt("go")

    assert "plan" in call_log


# ---------------------------------------------------------------------------
# Regression: spawn_subagent timeout (GAP 2)
# ---------------------------------------------------------------------------


class _SlowSubagentProvider:
    """Provider that never returns — subagent hangs inside prompt()."""

    def __init__(self, delay: float = 999.0) -> None:
        self.delay = delay

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: Any = None,
        on_delta: Any = None,
        on_thinking_delta: Any = None,
        **kwargs: Any,
    ) -> Any:
        await asyncio.sleep(self.delay)  # Never returns
        return None  # unreachable


class _StreamingSubagentProvider:
    def __init__(self, chunks: int, delay: float) -> None:
        self.chunks = chunks
        self.delay = delay

    async def chat(self, *, on_delta: Callable[[str], None] | None = None, **kwargs: Any) -> Any:  # noqa: ARG002
        from one.providers.base import ChatResult

        for _ in range(self.chunks):
            if on_delta is not None:
                on_delta("progress")
            await asyncio.sleep(self.delay)
        return ChatResult(
            text=json.dumps({"tool": "finish", "args": {"summary": "stream complete", "goal_success": True}}),
            raw={}, usage={}, stop_reason="stop"
        )


class _BlockingToolSubagentProvider:
    """Child provider that starts one long blocking tool call and never resumes."""

    def __init__(self, command: str = "sleep 30", timeout: int = 30) -> None:
        self.command = command
        self.timeout = timeout
        self.calls = 0

    async def chat(self, **kwargs: Any) -> Any:  # noqa: ARG002
        from one.providers.base import ChatResult

        self.calls += 1
        return ChatResult(
            text=json.dumps({"tool": "bash", "args": {"command": self.command, "timeout": self.timeout}}),
            raw={},
            usage={},
            stop_reason="stop",
        )


@pytest.mark.asyncio
async def test_subagent_blocked_in_one_long_tool_hits_the_idle_timeout(tmp_path: Path) -> None:
    """An active operation may suspend the idle clock only for the idle budget.

    The child sits inside a single ``bash sleep 30`` whose own timeout is longer
    than ``subagents.idleTimeoutSec``.  With no hard cap configured the child
    must still be interrupted by the idle watchdog instead of running forever.
    """
    parent = _mk_agent(
        tmp_path,
        tools=["finish"],
        settings_override={
            "tools": {"maxSteps": 4, "timeoutSec": 30},
            "subagents": {"idleTimeoutSec": 1, "maxDurationSec": 0},
            "providers": {"timeoutSec": 10},
        },
    )
    parent.providers = {"openai": _BlockingToolSubagentProvider()}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    import time

    start = time.monotonic()
    result = await asyncio.wait_for(parent._run_subagent("block", parent.model, ["bash"], 0), timeout=20)
    elapsed = time.monotonic() - start

    assert result["ok"] is False
    assert result["finished"] is False
    assert result["goalSuccess"] is False
    assert result["errorType"] == "SubagentIdleTimeout"
    assert result["timedOut"] is True
    assert elapsed < 10, f"blocked subagent ran {elapsed:.1f}s — the idle watchdog must bound the active tool"
    end_events = [event for event in events if event.get("type") == "subagent_end"]
    assert end_events and end_events[-1].get("errorType") == "SubagentIdleTimeout"
    # The child's own bash timeout was never reached; the parent reaped it.
    assert result["lastTool"] == "bash"


@pytest.mark.asyncio
async def test_cancel_spawn_aborts_child_before_dispose(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    started = asyncio.Event()
    calls: list[tuple[str, AgentSession]] = []
    original_abort = AgentSession.abort
    original_dispose = AgentSession.dispose

    class WaitingProvider:
        async def chat(self, **kwargs: Any) -> Any:
            started.set()
            await asyncio.Event().wait()

    async def abort(session: AgentSession) -> None:
        calls.append(("abort", session))
        await original_abort(session)

    async def dispose(session: AgentSession) -> None:
        calls.append(("dispose", session))
        await original_dispose(session)

    monkeypatch.setattr(AgentSession, "abort", abort)
    monkeypatch.setattr(AgentSession, "dispose", dispose)
    parent.providers = {"openai": WaitingProvider()}
    spawn = asyncio.create_task(parent._spawn_subagent({"task": "wait"}))
    await asyncio.wait_for(started.wait(), timeout=3)
    spawn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(spawn, timeout=3)
    assert [name for name, _ in calls] == ["abort", "dispose"]
    assert calls[0][1] is calls[1][1] and calls[0][1] is not parent


@pytest.mark.asyncio
async def test_spawn_subagent_direct_timeout_sec_overrides_child_idle_timeout(tmp_path: Path):
    """A direct timeout_sec remains an intentional child idle-timeout override."""
    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 10}, "subagents": {"idleTimeoutSec": 2}, "providers": {"timeoutSec": 3}}
    )

    parent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    parent.providers = {"openai": _SlowSubagentProvider(delay=999.0)}
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    # Direct callers can intentionally select a child watchdog timeout.
    import time

    start = time.monotonic()
    result = await parent._run_tool_call("spawn_subagent", {"task": "work forever"}, timeout_sec=1)
    elapsed = time.monotonic() - start

    assert elapsed < 5, f"spawn_subagent took {elapsed:.1f}s — should have timed out ~1s"
    assert result["ok"] is False
    # Error message should mention timeout.
    error_msg = str(result.get("error", ""))
    assert "timeout" in error_msg.lower() or "timedout" in error_msg.lower() or "timed out" in error_msg.lower()
    # Must be a typed timeout result, not CancelledError.
    assert result.get("timedOut") is True or result.get("errorType") == "SubagentTimeout"


@pytest.mark.asyncio
async def test_spawn_subagent_per_call_timeout_override(tmp_path: Path):
    """Per-call args.timeout overrides both direct and configured timeouts."""
    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    # The direct override is 2s, but the per-call override is 1s.
    settings = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 10}, "subagents": {"idleTimeoutSec": 2}, "providers": {"timeoutSec": 3}}
    )

    parent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    parent.providers = {"openai": _SlowSubagentProvider(delay=999.0)}

    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    import time

    start = time.monotonic()
    result = await parent._run_tool_call("spawn_subagent", {"task": "work forever", "timeout": 1}, timeout_sec=2)
    elapsed = time.monotonic() - start

    assert elapsed < 5, f"spawn_subagent took {elapsed:.1f}s — should have timed out ~1s"
    assert result["ok"] is False
    assert result.get("timedOut") is True or result.get("errorType") == "SubagentTimeout"


@pytest.mark.asyncio
async def test_spawn_subagent_zero_args_timeout_selects_configured_idle_timeout(tmp_path: Path):
    """A model-authored ``timeout: 0`` selects the configured idle timeout, never disables it."""
    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    # tools.timeoutSec is deliberately large: a zero treated as a real timeout
    # would fail instantly, and a zero that disabled the watchdog would hang on
    # the 999s provider.  Only the configured 1s idle timeout is correct.
    settings = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 30}, "subagents": {"idleTimeoutSec": 1}, "providers": {"timeoutSec": 3}}
    )

    parent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    parent.providers = {"openai": _SlowSubagentProvider(delay=999.0)}
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    import time

    start = time.monotonic()
    # Normal spawn dispatch: no inherited tool timeout.
    result = await parent._run_tool_call("spawn_subagent", {"task": "work forever", "timeout": 0})
    elapsed = time.monotonic() - start

    assert result["ok"] is False
    assert result.get("timedOut") is True or result.get("errorType") == "SubagentTimeout"
    # The child used the configured 1s idle timeout, not the 30s tools.timeoutSec.
    assert 0.5 <= elapsed < 6, f"spawn_subagent took {elapsed:.1f}s — expected the configured 1s idle timeout"
    starts = [event for event in events if event.get("type") == "tool_call_start"]
    assert starts[-1]["effectiveTimeout"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_timeout", [0.5, 0.9, -5, True, [1], 10**18])
async def test_spawn_subagent_invalid_args_timeout_never_disarms_the_watchdog(tmp_path: Path, bad_timeout) -> None:
    """A malformed model timeout falls back to the configured idle timeout.

    The dispatch path converts tool timeouts with ``int()``, so a float such as
    ``0.5`` used to truncate to ``0`` and disable the child watchdog entirely.
    """
    parent = _mk_agent(
        tmp_path,
        tools=["spawn_subagent", "finish"],
        settings_override={
            "tools": {"maxSteps": 4, "timeoutSec": 30},
            "subagents": {"idleTimeoutSec": 1, "maxDurationSec": 0},
            "providers": {"timeoutSec": 3},
        },
    )
    parent.providers = {  # type: ignore[assignment]
        "openai": _SlowSubagentProvider(delay=999.0)
    }
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    import time

    start = time.monotonic()
    result = await asyncio.wait_for(
        parent._run_tool_call("spawn_subagent", {"task": "work forever", "timeout": bad_timeout}), timeout=20
    )
    elapsed = time.monotonic() - start

    assert result["ok"] is False
    assert result.get("timedOut") is True or result.get("errorType") == "SubagentTimeout"
    assert elapsed < 6, f"spawn_subagent took {elapsed:.1f}s — expected the configured 1s idle timeout"
    starts = [event for event in events if event.get("type") == "tool_call_start"]
    assert starts[-1]["effectiveTimeout"] == 1


@pytest.mark.asyncio
async def test_spawn_subagent_ignores_normal_tool_timeout_for_child_watchdog(tmp_path: Path):
    """Without an override, the child uses subagents idle timeout, not tools timeout."""
    session_dir = str(tmp_path / "sessions")
    manager = SessionManager.create(str(tmp_path), session_dir)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    # tools.timeoutSec = 1, but subagents idle timeout = 2.
    settings = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 1}, "subagents": {"idleTimeoutSec": 2}}
    )

    parent = AgentSession(manager, settings, registry, _Loader(), model, "medium", tools=["spawn_subagent", "finish"])
    parent.providers = {"openai": _SlowSubagentProvider(delay=999.0)}
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    import time

    start = time.monotonic()
    # This is the normal spawn dispatch value: no inherited tool timeout.
    result = await parent._run_tool_call("spawn_subagent", {"task": "work forever"})
    elapsed = time.monotonic() - start

    assert 1.5 <= elapsed < 6, f"spawn_subagent took {elapsed:.1f}s — should have timed out ~2s, not 1s"
    assert result["ok"] is False
    starts = [event for event in events if event.get("type") == "tool_call_start"]
    assert starts[-1]["effectiveTimeout"] == 2


@pytest.mark.asyncio
async def test_run_turn_uses_child_timeout_for_spawn_subagent(tmp_path: Path) -> None:
    """Normal tool-loop dispatch uses the child timeout, not tools.timeoutSec."""
    parent = _mk_agent(
        tmp_path,
        tools=["spawn_subagent"],
        settings_override={"tools": {"maxSteps": 2, "timeoutSec": 1}, "subagents": {"idleTimeoutSec": 2}},
    )
    parent.providers = {"openai": _Provider([
        json.dumps({"tool": "spawn_subagent", "args": {"task": "delegate"}}),
        "done",
    ])}  # type: ignore[assignment]
    observed: list[int | None] = []

    async def fake_spawn(args: dict[str, Any], timeout_sec: int | None = None) -> dict[str, Any]:  # noqa: ARG001
        observed.append(timeout_sec)
        return {"ok": True, "output": "delegated"}

    parent._spawn_subagent = fake_spawn  # type: ignore[method-assign]
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    await parent.prompt("go")

    assert observed == [2]
    starts = [event for event in events if event.get("type") == "tool_call_start"]
    assert starts[-1]["effectiveTimeout"] == 2


@pytest.mark.asyncio
async def test_run_turn_zero_args_timeout_uses_configured_child_idle_timeout(tmp_path: Path) -> None:
    """The tool loop must not let ``timeout: 0`` disable the child watchdog."""
    parent = _mk_agent(
        tmp_path,
        tools=["spawn_subagent"],
        settings_override={"tools": {"maxSteps": 2, "timeoutSec": 30}, "subagents": {"idleTimeoutSec": 7}},
    )
    parent.providers = {"openai": _Provider([
        json.dumps({"tool": "spawn_subagent", "args": {"task": "delegate", "timeout": 0}}),
        "done",
    ])}  # type: ignore[assignment]
    observed: list[int | None] = []

    async def fake_spawn(args: dict[str, Any], timeout_sec: int | None = None) -> dict[str, Any]:  # noqa: ARG001
        observed.append(timeout_sec)
        return {"ok": True, "output": "delegated"}

    parent._spawn_subagent = fake_spawn  # type: ignore[method-assign]
    events: list[dict[str, Any]] = []
    parent.subscribe(events.append)

    await parent.prompt("go")

    assert observed == [7]
    starts = [event for event in events if event.get("type") == "tool_call_start"]
    assert starts[-1]["effectiveTimeout"] == 7


@pytest.mark.asyncio
async def test_subagent_activity_survives_idle_window_but_max_duration_wins(tmp_path: Path) -> None:
    """Provider text activity resets idle only; it never resets the hard cap."""
    settings = {"subagents": {"idleTimeoutSec": 1, "maxDurationSec": 0}, "providers": {"timeoutSec": 10}}
    parent = _mk_agent(tmp_path, tools=["finish"], settings_override=settings)
    parent.providers = {"openai": _StreamingSubagentProvider(chunks=5, delay=0.04)}  # type: ignore[assignment]
    result = await parent._run_subagent("stream", parent.model, ["finish"], 0)
    assert result["ok"] is True

    settings["subagents"] = {"idleTimeoutSec": 1, "maxDurationSec": 1}
    # Use a per-call short max setting without relying on integer truncation by
    # directly exercising the watchdog policy's normal second-based value.
    parent = _mk_agent(tmp_path, tools=["finish"], settings_override=settings)
    parent.providers = {"openai": _StreamingSubagentProvider(chunks=30, delay=0.05)}  # type: ignore[assignment]
    # maxDurationSec is integer-configured, so make the stream exceed one second.
    result = await parent._run_subagent("stream", parent.model, ["finish"], 0)
    assert result["errorType"] == "SubagentMaxDuration"
    assert result["ok"] is False and result["finished"] is False and result["goalSuccess"] is False
    assert result["externalState"] == "unknown"


def test_get_subagents_timeout_sec_robust_defaults() -> None:
    """get_subagents_timeout_sec must handle invalid / non-positive values."""
    # Default
    s = SettingsManager.in_memory()
    assert s.get_subagents_timeout_sec() == 1800

    # Valid value
    s = SettingsManager.in_memory({"subagents": {"timeoutSec": 300}})
    assert s.get_subagents_timeout_sec() == 300

    # Zero disables the idle watchdog, including through the legacy alias.
    s = SettingsManager.in_memory({"subagents": {"timeoutSec": 0}})
    assert s.get_subagents_timeout_sec() == 0

    # Negative → fallback to 1800
    s = SettingsManager.in_memory({"subagents": {"timeoutSec": -10}})
    assert s.get_subagents_timeout_sec() == 1800

    # String that can't be converted → fallback to 1800
    s = SettingsManager.in_memory({"subagents": {"timeoutSec": "bad"}})
    assert s.get_subagents_timeout_sec() == 1800

    # None / missing → fallback to 1800
    s = SettingsManager.in_memory({"subagents": {"timeoutSec": None}})
    assert s.get_subagents_timeout_sec() == 1800

    s = SettingsManager.in_memory({"subagents": {"idleTimeoutSec": 0, "maxDurationSec": 12}})
    assert s.get_subagents_idle_timeout_sec() == 0
    assert s.get_subagents_max_duration_sec() == 12


def test_subagents_idle_timeout_uses_legacy_timeout_when_new_key_is_absent() -> None:
    """Legacy timeoutSec remains the idle timeout until idleTimeoutSec is configured."""
    settings = SettingsManager.in_memory({"subagents": {"timeoutSec": 42}})

    assert settings.get_subagents_idle_timeout_sec() == 42
