# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.providers.base import ChatResult


class _Loader:
    def get_system_prompt(self, **_: object) -> str:
        return "test"


def _agent(
    tmp_path: Path,
    settings: dict[str, Any] | None = None,
    tools: list[str] | None = None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("chatgpt", "test")
    registry = ModelRegistry.create(auth)
    model = registry.find("chatgpt", "gpt-6.2-sol")
    assert model is not None
    return AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        SettingsManager.in_memory(settings or {"tools": {"maxSteps": 2}}),
        registry,
        _Loader(),
        model,
        "off",
        tools=tools if tools is not None else [],
    )


class _Provider:
    def __init__(self) -> None:
        self.calls = 0
        self.last_payload: dict[str, Any] | None = None

    async def chat(self, prompt_cache: dict[str, Any] | None = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        self.last_payload = kwargs
        return ChatResult(text="done", usage={}, stop_reason="stop", raw={})


@pytest.mark.asyncio
async def test_stable_prefix_hash_identical_across_requests(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    provider = _Provider()
    agent.providers = {"chatgpt": provider}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("hello")
    await agent.prompt("world")

    starts = [e for e in events if e["type"] == "provider_request_start"]
    assert len(starts) == 2
    assert starts[0]["prefixHash"] == starts[1]["prefixHash"]


@pytest.mark.asyncio
async def test_system_prompt_is_first_developer_message(tmp_path: Path) -> None:
    from one.providers.codex_responses import CodexResponsesAdapter

    adapter = CodexResponsesAdapter()
    payload = adapter._build_payload(
        "gpt-6.2-sol",
        [{"role": "system", "content": "be terse"}, {"role": "user", "content": "hi"}],
        "medium", stream=False,
    )
    first = payload["input"][0]
    assert first["role"] == "developer"
    assert first["content"][0]["type"] == "input_text"
    assert first["content"][0]["text"] == "be terse"
    # instructions stays a short constant, not the full system prompt.
    assert payload["instructions"] != "be terse"


@pytest.mark.asyncio
async def test_native_tool_definitions_sorted_stable(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    # Force a known tool set and confirm ordering is deterministic.
    agent._active_tools = ["bash", "read", "write", "edit", "grep", "finish"]
    defs = agent._native_tool_definitions()
    names = [d["name"] for d in defs]
    assert names == sorted(names)


@pytest.mark.asyncio
async def test_prewarm_fires_once_when_enabled(tmp_path: Path) -> None:
    agent = _agent(tmp_path, {
        "tools": {"maxSteps": 2},
        "providerProfiles": {"chatgpt": {"promptCache": {"enabled": True, "prewarm": True}}},
    })
    provider = _Provider()
    agent.providers = {"chatgpt": provider}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("hello")
    await agent.prompt("world")

    purposes = [e.get("purpose") for e in events if e["type"] == "provider_request_start"]
    assert purposes.count("prewarm") == 1
    assert purposes.count("response") == 2


@pytest.mark.asyncio
async def test_prewarm_skipped_when_disabled(tmp_path: Path) -> None:
    agent = _agent(tmp_path)
    provider = _Provider()
    agent.providers = {"chatgpt": provider}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("hello")

    purposes = [e.get("purpose") for e in events if e["type"] == "provider_request_start"]
    assert "prewarm" not in purposes

# ---------------------------------------------------------------------------
# Issue #93: plan changes must not invalidate the provider prompt-cache prefix
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_create_update_clear_keep_stable_prefix_fingerprint(tmp_path: Path) -> None:
    """Creating, updating, and clearing the plan must not move the prefix hash."""
    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    before = agent._stable_prefix_hash()
    assert "# Active Plan" not in agent._provider_system_prompt()

    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    created = agent._stable_prefix_hash()
    assert agent._plan == [{"step": "inspect", "status": "in_progress"}]

    await agent._run_tool_call(
        "plan",
        {"plan": [{"step": "inspect", "status": "completed"}, {"step": "fix", "status": "pending"}]},
    )
    updated = agent._stable_prefix_hash()
    assert agent._plan == [{"step": "inspect", "status": "completed"}, {"step": "fix", "status": "pending"}]

    # A real tool step disarms the plan-just-created finish guard, so this
    # exercises the ordinary clear-on-finish path.
    await agent._run_tool_call("read", {"path": "missing.txt"})
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})
    cleared = agent._stable_prefix_hash()

    assert agent._plan is None
    assert created == updated == cleared == before


@pytest.mark.asyncio
async def test_active_plan_stays_in_codex_instructions_not_conversation(tmp_path: Path) -> None:
    """Codex receives volatile state as request-scoped instructions, not a fake user turn."""
    from one.providers.codex_responses import CodexResponsesAdapter

    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    adapter = CodexResponsesAdapter()
    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    assert agent._plan is not None

    request = agent._flatten_messages_for_provider()
    system_messages = [m for m in request if m.get("role") == "system"]
    assert len(system_messages) == 1
    assert "# Active Plan" not in system_messages[0]["content"]
    assert not any(
        m.get("role") == "user" and str(m.get("content", "")).startswith("<system-reminder>")
        for m in request
    )

    payload = adapter._build_payload(
        "gpt-6.2-sol", request, "medium", stream=False,
        runtime_context=agent._provider_runtime_context("response"),
    )
    assert "# Active Plan" in payload["instructions"]
    assert "[>] inspect" in payload["instructions"]
    assert "# Current Date" in payload["instructions"]
    assert all("Active Plan" not in repr(item) for item in payload["input"])

    await agent._run_tool_call("read", {"path": "missing.txt"})
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})

    cleared_payload = adapter._build_payload(
        "gpt-6.2-sol", agent._flatten_messages_for_provider(), "medium", stream=False,
        runtime_context=agent._provider_runtime_context("response"),
    )
    assert "# Active Plan" not in cleared_payload["instructions"]
    assert "# Current Date" in cleared_payload["instructions"]


@pytest.mark.asyncio
async def test_codex_breakpoint_prefix_excludes_the_active_plan(tmp_path: Path) -> None:
    """Wire shape: the breakpoint closes the stable developer block, the plan follows it."""
    from one.providers.codex_responses import CodexResponsesAdapter

    agent = _agent(tmp_path, {
        "tools": {"maxSteps": 2},
        "providerProfiles": {"chatgpt": {"promptCache": {"enabled": True}}},
    }, ["plan", "read", "finish"])
    settings = agent.settings_manager.get_prompt_cache_settings("chatgpt")
    adapter = CodexResponsesAdapter()

    async def stable_block() -> tuple[str, str]:
        payload = adapter._build_payload(
            "gpt-6.2-sol",
            agent._flatten_messages_for_provider(),
            "medium",
            stream=False,
            prompt_cache=settings,
            runtime_context=agent._provider_runtime_context("response"),
        )
        developer = payload["input"][0]
        assert developer["role"] == "developer"
        block = developer["content"][0]
        assert block["type"] == "input_text"
        assert block["prompt_cache_breakpoint"] == {"mode": "explicit"}
        assert "# Active Plan" not in block["text"]
        assert all("Active Plan" not in repr(item) for item in payload["input"])
        return block["text"], payload["instructions"]

    stable_no_plan, instructions_no_plan = await stable_block()
    assert "# Active Plan" not in instructions_no_plan
    assert "# Current Date" in instructions_no_plan

    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    stable_created, instructions_created = await stable_block()
    assert "# Active Plan" in instructions_created and "[>] inspect" in instructions_created

    await agent._run_tool_call(
        "plan",
        {"plan": [{"step": "inspect", "status": "completed"}, {"step": "fix", "status": "pending"}]},
    )
    stable_updated, instructions_updated = await stable_block()
    assert "[>] inspect" not in instructions_updated and "[x] inspect" in instructions_updated

    assert stable_no_plan == stable_created == stable_updated


@pytest.mark.asyncio
async def test_pre_gpt62_codex_uses_late_developer_message(tmp_path: Path) -> None:
    """Older Codex models keep the plan in a developer message after input history."""
    from dataclasses import replace

    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    agent.model = replace(agent.model, id="gpt-5.6-sol")
    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})

    request = agent._flatten_messages_for_provider()
    assert request[-1]["role"] == "developer"
    assert "# Active Plan" in request[-1]["content"]
    assert agent._provider_runtime_context("response") is None

@pytest.mark.asyncio
async def test_provider_request_prefix_hash_survives_a_plan_change(tmp_path: Path) -> None:
    """provider_request_start.prefixHash stays identical when a plan appears."""
    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    provider = _Provider()
    agent.providers = {"chatgpt": provider}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("hello")
    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    assert agent._plan is not None
    await agent.prompt("world")

    starts = [e for e in events if e["type"] == "provider_request_start"]
    assert len(starts) >= 2
    # Every request after the plan change reports the same stable prefix.
    assert {e["prefixHash"] for e in starts} == {starts[0]["prefixHash"]}
