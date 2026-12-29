# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import inspect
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


# ---------------------------------------------------------------------------
# Issue #112: the same stable prefix for every adapter, not only for Codex
# ---------------------------------------------------------------------------

_ADAPTER_CASES = [
    ("chatgpt", "gpt-6.2-sol"),
    ("openai", "gpt-4.1"),
    ("openrouter", "openrouter/free"),
    ("deepseek", "deepseek-chat"),
    ("groq", "llama-3.3-70b-versatile"),
    ("mistral", "mistral-large-latest"),
    ("xai", "grok-4"),
    ("anthropic", "claude-sonnet-4-5"),
    ("gemini", "gemini-2.5-pro"),
    ("llama.cpp", "qwen3.6-35b-a3b"),
    ("ollama", "llama3.1"),
    ("ollama-cloud", "llama3.1"),
    ("strata", "strata_loc"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "model_id"), _ADAPTER_CASES)
async def test_prefix_hash_survives_plan_transitions_for_every_adapter(
    tmp_path: Path, provider: str, model_id: str
) -> None:
    """No adapter may put the active plan or date inside the cached prefix."""
    from dataclasses import replace

    from one.providers.registry import build_provider_registry

    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    agent.model = replace(agent.model, provider=provider, id=model_id)
    adapter = build_provider_registry()[provider]
    agent.providers = {provider: adapter}  # type: ignore[assignment]

    # Every shipped adapter carries the volatile block itself, after its own
    # cache breakpoint, so AgentSession adds no synthetic turn to the history.
    assert "runtime_context" in inspect.signature(adapter.chat).parameters
    assert agent._runtime_context_channel() == "adapter"

    def stable_request() -> list[dict[str, Any]]:
        request = agent._flatten_messages_for_provider()
        system_text = " ".join(str(m.get("content", "")) for m in request if m.get("role") == "system")
        assert "# Active Plan" not in system_text
        assert "# Current Date" not in system_text
        # The static prompt may explain the marker; no conversation turn may carry it here.
        assert not any(
            "<system-reminder>" in str(m.get("content", "")) for m in request if m.get("role") != "system"
        )
        return request

    before_hash, before_request = agent._stable_prefix_hash(), stable_request()

    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    created_hash, created_request = agent._stable_prefix_hash(), stable_request()
    created_context = agent._provider_runtime_context("response")
    assert created_context is not None
    assert "# Active Plan" in created_context and "[>] inspect" in created_context

    await agent._run_tool_call(
        "plan",
        {"plan": [{"step": "inspect", "status": "completed"}, {"step": "fix", "status": "pending"}]},
    )
    updated_hash, updated_request = agent._stable_prefix_hash(), stable_request()
    updated_context = agent._provider_runtime_context("response")
    assert "[x] inspect" in updated_context and "[ ] fix" in updated_context

    await agent._run_tool_call("read", {"path": "missing.txt"})
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})
    cleared_hash, cleared_request = agent._stable_prefix_hash(), stable_request()

    assert agent._plan is None
    assert before_hash == created_hash == updated_hash == cleared_hash
    # The cacheable system block is byte-identical in every state; only the conversation
    # grows, and the request-scoped context travels through the adapter.
    def system_block(request: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [m for m in request if m.get("role") == "system"]

    assert system_block(before_request) == system_block(created_request) == system_block(updated_request)
    assert system_block(before_request) == system_block(cleared_request)
    cleared_context = agent._provider_runtime_context("response")
    assert cleared_context is not None
    assert "# Active Plan" not in cleared_context and "# Current Date" in cleared_context


@pytest.mark.asyncio
async def test_adapter_without_a_channel_still_receives_the_plan(tmp_path: Path) -> None:
    """A stub adapter is never silently denied the active plan (issue #112)."""
    from dataclasses import replace

    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    agent.model = replace(agent.model, provider="openai", id="gpt-4.1")
    agent.providers = {"openai": object()}  # type: ignore[assignment]  # an adapter without chat()
    assert agent._runtime_context_channel() == "message"

    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})
    request = agent._flatten_messages_for_provider()
    last = request[-1]
    assert last["role"] == "user"
    assert "# Active Plan" in str(last["content"])
    assert "# Active Plan" not in " ".join(
        str(m.get("content", "")) for m in request[:-1] if m.get("role") == "system"
    )


@pytest.mark.asyncio
async def test_conversation_hash_sees_what_the_prefix_hash_cannot(tmp_path: Path) -> None:
    """The history fingerprint covers the turns `_stable_prefix_hash()` cannot see.

    The prefix fingerprint is system prompt plus tool definitions only, so a durable
    marker surviving a raw-branch reload - the defect the issue #112 review found -
    changes what follows the cached prefix without showing up in `prefixHash`.
    """
    agent = _agent(tmp_path, tools=["plan", "read", "finish"])
    await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "in_progress"}]})

    before = agent._conversation_history_hash()
    await agent._run_tool_call("read", {"path": "missing.txt"})
    after_read = agent._conversation_history_hash()
    assert after_read != before  # a real new turn must show up

    # Reassigning the raw branch (model switch, native-compaction retry or fallback)
    # must not change it: the persisted plan marker is durable state, not a provider turn.
    raw = agent.session_manager.build_session_context(raw_messages=True)["messages"]
    assert [m for m in raw if m.get("customType") == "plan"]
    agent.messages = list(raw)
    assert agent._conversation_history_hash() == after_read
    assert agent.get_context_usage()["conversationHash"] == after_read

    # Meanwhile the cached prefix is untouched through the whole sequence.
    prefix = agent._stable_prefix_hash()
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})
    assert agent._stable_prefix_hash() == prefix


def test_conversation_hash_covers_native_tool_calls_and_turn_boundaries(tmp_path: Path) -> None:
    """The history fingerprint covers every field the adapters consume (review point 1).

    `_flatten_conversation()` retains the private `_nativeToolCalls` / `_nativeToolCallId`
    correlation fields for native-capable adapters, so a changed tool-call name, ID or
    argument changes the wire payload and must change the fingerprint. Canonical JSON is
    the encoding, so key order cannot change the hash, turn boundaries cannot be ignored,
    and content containing the delimiter used by the earlier encoding cannot masquerade as
    a different conversation.
    """
    def history(
        *,
        name: str = "bash",
        call_id: str = "call-1",
        arguments: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        return [
            {"role": "user", "content": "first"},
            {
                "role": "assistant",
                "content": "working",
                "_nativeToolCallId": call_id,
                "_nativeToolCalls": [
                    {"id": call_id, "name": name, "arguments": arguments or {"command": "echo one"}}
                ],
            },
            {"role": "toolResult", "toolCallId": call_id, "content": "one"},
        ]

    def conversation_hash(messages: list[dict[str, Any]]) -> str:
        agent = _agent(tmp_path, tools=["plan", "read", "bash"])
        agent.messages = list(messages)
        return agent._conversation_history_hash()

    agent = _agent(tmp_path, tools=["plan", "read", "bash"])
    provider = agent.providers.get("chatgpt")
    assert provider is not None and getattr(provider, "supports_native_tools", False), (
        "only a native-capable adapter consumes the private correlation fields"
    )
    agent.messages = history()
    conversation = agent._provider_request_view(include_handoff=False, include_runtime_context=False)[1:]
    assert any("_nativeToolCalls" in message for message in conversation), (
        "the native correlation fields must be part of the conversation that is fingerprinted"
    )

    baseline = agent._conversation_history_hash()
    assert baseline == conversation_hash(history()), (
        "the same normalized conversation must hash the same way on every read"
    )
    assert conversation_hash(
        history(arguments={"command": "echo one", "timeout": 30})
    ) == conversation_hash(history(arguments={"timeout": 30, "command": "echo one"})), (
        "canonical serialization must not depend on argument key order"
    )

    # A changed tool-call name, ID or argument changes the payload, so it must change the
    # fingerprint even though the role and content text stay identical.
    assert conversation_hash(history(name="read")) != baseline
    assert conversation_hash(history(call_id="call-2")) != baseline
    assert conversation_hash(history(arguments={"command": "echo two"})) != baseline

    # Turn boundaries are part of the fingerprint: three turns are not one turn carrying
    # the same characters, and content containing the old delimiter cannot collide.
    split = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b"},
        {"role": "user", "content": "c"},
    ]
    ambiguous = [
        {"role": "user", "content": "a"},
        {"role": "user", "content": "b\n\nuser\nc"},
    ]
    merged = [{"role": "user", "content": "a\nb\nc"}]
    assert conversation_hash(split) != conversation_hash(ambiguous)
    assert conversation_hash(split) == conversation_hash(list(split))
    assert conversation_hash(split) != conversation_hash(merged)
