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


class _Loader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a coding agent."

    async def reload(self) -> None:
        return


class _Provider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0
        self.last_messages: list[dict[str, Any]] = []
        self.max_tokens: int | None = None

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

        self.calls += 1
        self.last_messages = messages
        self.max_tokens = max_tokens
        idx = min(self.calls - 1, len(self.responses) - 1)
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _FailProvider:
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
        raise RuntimeError("summarizer down")


class _CallbackProvider:
    def __init__(self) -> None:
        self.callbacks: tuple[bool, bool] | None = None

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
    ) -> Any:
        from one.providers.base import ChatResult

        self.callbacks = (on_delta is not None, on_thinking_delta is not None)
        if on_delta:
            on_delta("summary")
        if on_thinking_delta:
            on_thinking_delta("reasoning")
        return ChatResult(text="MODEL SUMMARY", raw={}, usage={}, stop_reason="completed")


class _OverflowThenSuccessProvider:
    def __init__(self, failures: int = 1) -> None:
        self.failures = failures
        self.calls = 0

    async def chat(self, **kwargs: Any) -> Any:
        from one.providers.base import ChatResult

        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError(
                "llama.cpp API error 400: exceed_context_size_error "
                "n_prompt_tokens=1200 n_ctx=1024"
            )
        callback = kwargs.get("on_delta")
        if callback:
            callback("done")
        return ChatResult(
            text="done " * 60, raw={},
            usage={"prompt_tokens": 900, "completion_tokens": 4}, stop_reason="stop",
        )


def _mk_agent(
    tmp_path,
    settings_override: dict[str, Any] | None = None,
    provider: Any = None,
    model: Any = None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    if model is None:
        model = registry.find("openai", "gpt-4.1")
        assert model is not None
    settings = SettingsManager.in_memory(settings_override or {"compaction": {"summarizeWithModel": False}})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(session, settings, registry, _Loader(), model, "medium")
    if provider is not None:
        agent.providers = {"openai": provider}
    return agent


def _seed(agent: AgentSession, count: int = 10, prefix: str = "user message number {} with some extra padding text to make it longer here") -> None:
    sm = agent.session_manager
    for i in range(count):
        sm.append_message({"role": "user", "content": prefix.format(i)})
        sm.append_message({"role": "assistant", "content": f"answer {i}"})
    agent.messages = sm.build_session_context()["messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture", ["small", "medium", "large", "tool-heavy", "plan", "constraints"])
async def test_synthetic_legacy_summary_contract(tmp_path, fixture):
    directory = Path(__file__).parent / "fixtures" / "compaction"
    messages = json.loads((directory / f"{fixture}.json").read_text())
    if isinstance(messages, dict):
        messages = [
            {"role": role, "content": f"{role} turn {i:03d}: " + "x" * messages["padding"]}
            for i in range(messages["turns"]) for role in ("user", "assistant")
        ]
    provider = _Provider(["SYNTHETIC SUMMARY"])
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": False, "summarizeWithModel": True, "recentTokens": 4, "minKeptMessages": 2,
    }}, provider=provider)
    for message in messages:
        if message.get("customType") == "plan":
            agent.session_manager.append_custom_message("plan", message["content"], message["display"])
        else:
            agent.session_manager.append_message(message)
    if fixture == "plan":
        assert any(entry.get("type") == "custom_message" and entry.get("customType") == "plan"
                   for entry in agent.session_manager.get_entries())
    agent.messages = agent.session_manager.build_session_context()["messages"]
    events = []
    agent.subscribe(events.append)

    result = await agent.compact()

    assert result["summary"] == "SYNTHETIC SUMMARY"
    golden = json.loads((directory / "goldens" / f"{fixture}.json").read_text())
    assert provider.last_messages == golden["prompt"]
    assert [e["type"] for e in events if e["type"].startswith("compaction_")] == [
        "compaction_start", "compaction_end"
    ]

    def projection(messages):
        return [{k: m[k] for k in ("role", "customType", "content", "_nativeToolCalls", "_nativeToolCallId")
                 if k in m} for m in messages]

    assert projection(agent.messages) == golden["context"]
    assert projection(agent.session_manager.build_session_context()["messages"]) == golden["context"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "failure"), [(_FailProvider(), "error"), (_Provider([""]), "empty")])
async def test_summary_failure_is_recorded_without_diagnostics(tmp_path, provider, failure):
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": False, "summarizeWithModel": True}}, provider=provider)
    _seed(agent, 2)
    events = []
    agent.subscribe(events.append)
    result = await agent.compact()
    assert result["summary"].startswith("Compacted previous ")
    assert [e for e in events if e["type"] == "compaction_failed"] == [
        {"type": "compaction_failed", "reason": "manual", "failureReason": failure,
         "strategy": "local_separate", "attempts": 1, "provider": "openai", "model": "gpt-4.1"}
    ]
    stats = agent.session_manager.get_compaction_stats()
    assert stats["failed"] == 1
    assert stats["failureReasons"] == {failure: 1}
    assert "summarizer down" not in str(stats)
    assert agent.session_manager.get_last_compaction()["fallback"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [True, False])
async def test_compaction_usage_and_retained_tokens(tmp_path, reported):
    from one.providers.base import ChatResult

    class UsageProvider(_Provider):
        async def chat(self, *args, **kwargs):
            return ChatResult(text="summary", raw={}, usage={
                "prompt_tokens": 100, "completion_tokens": 8,
                "prompt_tokens_details": {"cached_tokens": 40},
            } if reported else {}, stop_reason="stop")

    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": False, "summarizeWithModel": True}}, provider=UsageProvider([]))
    _seed(agent, 2)
    await agent.compact()
    entry = agent.session_manager.get_last_compaction()
    assert entry["strategy"] == "local_separate" and entry["summarySchema"] == "legacy"
    assert entry["attempts"] == 1 and entry["fallback"] is False
    assert entry["tokensKept"] > 0 and entry["tokensAfter"] > entry["tokensKept"]
    assert entry["usage"] == ({"inputTokens": 100, "cachedTokens": 40, "outputTokens": 8} if reported else None)
    cache = agent.session_manager.get_compaction_stats()["cache"]
    assert cache["input"] == (100 if reported else None)
    assert cache["cacheRatio"] == (0.4 if reported else None)


def test_context_usage_includes_runtime_prompt_and_uses_new_default_threshold(tmp_path):
    agent = _mk_agent(tmp_path, {})
    agent.messages = [{"role": "user", "content": "hello"}]

    usage = agent.get_context_usage()
    assert usage is not None
    assert usage["tokens"] > agent._approx_message_tokens(agent.messages[0])
    assert agent.settings_manager.get_compaction_threshold_percent() == 80


@pytest.mark.asyncio
async def test_live_context_policy_switch_changes_usage_and_outgoing_reserve(tmp_path):
    model = ModelInfo("openai", "test-model", context_window=872_000,
                      max_context_window=872_000, default_input_budget=272_000)
    provider = _Provider(["DONE"])
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}}, provider=provider, model=model)
    agent.messages = [{"role": "user", "content": "hello"}]
    endpoint = agent.get_context_usage()
    assert endpoint is not None and endpoint["effectiveContextWindow"] == 855_616
    agent.settings_manager.set_config_value("context.policy", "provider-default")
    default = agent.get_context_usage()
    assert default is not None and default["effectiveContextWindow"] == 272_000
    request = agent._flatten_messages_for_provider()
    await agent._invoke_provider(request)
    assert provider.max_tokens == 16_384


@pytest.mark.asyncio
async def test_preflight_compacts_before_oversized_provider_request(tmp_path):
    model = ModelInfo(provider="openai", id="test-model", context_window=200)
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 4, "minKeptMessages": 1}},
        provider=provider,
        model=model,
    )
    _seed(agent)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("continue")

    # A tiny selected total can still have no output room after the safe
    # preflight compaction; it must not be sent as a misleading one-token call.
    assert provider.calls == 0
    assert any(e["type"] == "compaction_start" and e["reason"] == "auto_preflight" for e in events)


@pytest.mark.asyncio
async def test_real_context_overflow_compacts_and_retries_once_without_generic_retries(tmp_path):
    provider = _OverflowThenSuccessProvider()
    model = ModelInfo(provider="openai", id="test-model", context_window=100_000)
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 4, "minKeptMessages": 1}},
        provider=provider,
        model=model,
    )
    _seed(agent)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("continue")

    assert provider.calls == 2
    assert len([e for e in events if e["type"] == "compaction_start" and e["reason"] == "context_limit_retry"]) == 1
    final = [m for m in agent.messages if m.get("role") == "assistant"][-1]
    assert final["usage"]["input"] == 900
    assert final["usage"]["output"] == 4


@pytest.mark.asyncio
async def test_repeated_context_overflow_has_only_one_compaction_recovery_attempt(tmp_path):
    provider = _OverflowThenSuccessProvider(failures=2)
    model = ModelInfo(provider="openai", id="test-model", context_window=100_000)
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 4, "minKeptMessages": 1}},
        provider=provider,
        model=model,
    )
    _seed(agent)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("continue")

    assert provider.calls == 2
    assert len([e for e in events if e["type"] == "compaction_start" and e["reason"] == "context_limit_retry"]) == 1
    assert any("exceed_context_size_error" in str(m.get("content")) for m in agent.messages)


def test_context_overflow_recognition_parses_llama_cpp_sizes_and_code_fallback_is_conservative(tmp_path):
    error = "error: exceed_context_size_error {n_prompt_tokens: 1200, n_ctx: 1024}"
    assert AgentSession._is_context_limit_error(error)
    assert AgentSession._context_limit_details(error) == {"n_prompt_tokens": 1200, "n_ctx": 1024}
    assert AgentSession._approx_message_tokens({"content": '{"tool":"read","args":{"path":"a.py"}}'}) > (
        len('{"tool":"read","args":{"path":"a.py"}}') // 4
    )


@pytest.mark.asyncio
async def test_compact_keeps_recent_window_and_summary_message(tmp_path):
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": False, "recentTokens": 40, "minKeptMessages": 2}},
    )
    _seed(agent)
    total = len(agent.messages)
    assert total == 20

    result = await agent.compact()
    assert result["skipped"] is False
    assert result["summary"].startswith("Compacted previous")
    assert result["tokensBefore"] > 0
    # Rolling two-tier context: summary at front + recent raw window.
    assert agent.messages[0]["customType"] == "compaction_summary"
    assert agent.messages[0]["content"] == result["summary"]
    assert 3 <= len(agent.messages) < total
    assert agent.messages[-1]["content"] == "answer 9"

    entry = agent.session_manager.get_last_compaction()
    assert entry is not None
    assert entry["summary"] == result["summary"]
    # The persisted tree reconstructs exactly the live (summary + window) context.
    ctx = agent.session_manager.build_session_context()
    assert [m.get("content") for m in ctx["messages"]] == [m.get("content") for m in agent.messages]


@pytest.mark.asyncio
async def test_auto_compact_skips_when_nothing_to_drop(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}})
    agent.session_manager.append_message({"role": "user", "content": "small"})
    agent.messages = agent.session_manager.build_session_context()["messages"]
    original = list(agent.messages)

    result = await agent.compact(reason="auto")
    assert result["skipped"] is True
    assert agent.messages == original
    assert agent.session_manager.get_last_compaction() is None


@pytest.mark.asyncio
async def test_manual_compact_empty_history_still_skips(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}})

    result = await agent.compact()

    assert result["skipped"] is True
    assert result["summary"] == ""
    assert agent.session_manager.get_last_compaction() is None


@pytest.mark.asyncio
async def test_manual_compact_summarizes_short_history_and_persists(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": False, "summarizeWithModel": False}})
    _seed(agent, count=2)
    original = list(agent.messages)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent.compact()

    assert result["skipped"] is False
    assert result["summary"]
    assert result["tokensBefore"] > 0
    # Short manual compaction retains every raw message plus the summary so it
    # does not trade the only detailed context for a lossy summary.
    assert result["kept"] == len(original) + 1
    assert agent.messages[0]["customType"] == "compaction_summary"
    assert agent.messages[1:] == original
    persisted = agent.session_manager.get_last_compaction()
    assert persisted is not None
    assert persisted["summary"] == result["summary"]
    assert any(e["type"] == "compaction_start" and e["reason"] == "manual" for e in events)
    assert any(e["type"] == "compaction_end" and e["reason"] == "manual" for e in events)


@pytest.mark.asyncio
async def test_repeated_manual_compact_short_history_replaces_summary_and_reconstructs(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": False, "summarizeWithModel": False}})
    _seed(agent, count=2)
    original = list(agent.messages)

    first = await agent.compact("First manual summary.")
    second = await agent.compact("Second manual summary.")

    assert first["skipped"] is False
    assert second["skipped"] is False
    assert second["tokensBefore"] > 0
    assert [m.get("customType") for m in agent.messages].count("compaction_summary") == 1
    assert agent.messages[0]["content"] == "Second manual summary."
    assert agent.messages[1:] == original
    persisted = agent.session_manager.get_last_compaction()
    assert persisted is not None
    assert persisted["summary"] == "Second manual summary."
    assert agent.session_manager.build_session_context()["messages"] == agent.messages


@pytest.mark.asyncio
async def test_context_limit_retry_skips_short_history_without_mutation(tmp_path):
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 100_000}},
    )
    _seed(agent, count=2)
    original = list(agent.messages)

    result = await agent.compact(reason="context_limit_retry", allow_during_prompt=True)

    assert result["skipped"] is True
    assert result["tokensBefore"] == 0
    assert agent.messages == original
    assert agent.session_manager.get_last_compaction() is None
    assert agent.session_manager.build_session_context()["messages"] == original


@pytest.mark.asyncio
async def test_compact_custom_instructions_skips_model(tmp_path):
    provider = _Provider(["MODEL SUMMARY"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True, "recentTokens": 30, "minKeptMessages": 2}},
        provider=provider,
    )
    _seed(agent, count=15)

    result = await agent.compact("My custom instructions summary")
    assert result["summary"] == "My custom instructions summary"
    assert provider.calls == 0  # model summarizer never invoked


@pytest.mark.asyncio
async def test_manual_compact_custom_instructions_summarizes_short_history(tmp_path):
    provider = _Provider(["MODEL SUMMARY"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True}},
        provider=provider,
    )
    _seed(agent, count=2)

    result = await agent.compact("Keep the implementation decision.")

    assert result["skipped"] is False
    assert result["summary"] == "Keep the implementation decision."
    assert result["tokensBefore"] > 0
    assert provider.calls == 0


@pytest.mark.asyncio
async def test_manual_compact_short_history_uses_model_summary(tmp_path):
    provider = _Provider(["MODEL SUMMARY"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True}},
        provider=provider,
    )
    _seed(agent, count=2)

    result = await agent.compact()

    assert result["skipped"] is False
    assert result["summary"] == "MODEL SUMMARY"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_compaction_does_not_supply_live_callbacks_or_emit_live_events(tmp_path):
    provider = _CallbackProvider()
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True}},
        provider=provider,
    )
    _seed(agent, count=2)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent.compact()

    assert result["summary"] == "MODEL SUMMARY"
    # T013: compaction is non-streaming (no on_delta) but attaches a thinking
    # sink (internal_stream) purely to keep the idle watchdog alive; the guard
    # suppresses every UI event so no assistant/thinking deltas are emitted.
    assert provider.callbacks == (False, True)
    assert not any(event["type"] in {"message_start", "message_update", "thinking_delta"} for event in events)


@pytest.mark.asyncio
async def test_compact_summarize_rolling_with_previous_summary(tmp_path):
    provider = _Provider(["FIRST SUMMARY", "SECOND SUMMARY"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True, "recentTokens": 40, "minKeptMessages": 2}},
        provider=provider,
    )
    _seed(agent)

    r1 = await agent.compact()
    assert r1["summary"] == "FIRST SUMMARY"
    last_user = [m for m in provider.last_messages if m.get("role") == "user"][-1]
    assert "Previous summary" in last_user["content"]
    assert "History since last compaction" in last_user["content"]
    assert "user message number 0" in last_user["content"]

    # Continue the conversation, then compact again: the rolling schema feeds the
    # previous summary forward.
    sm = agent.session_manager
    for i in range(5):
        sm.append_message({"role": "user", "content": f"follow-up message {i} with some extra padding text to make it longer here"})
        sm.append_message({"role": "assistant", "content": f"fa {i}"})
    agent.messages = sm.build_session_context()["messages"]

    r2 = await agent.compact()
    assert r2["summary"] == "SECOND SUMMARY"
    last_user2 = [m for m in provider.last_messages if m.get("role") == "user"][-1]
    assert "FIRST SUMMARY" in last_user2["content"]


@pytest.mark.asyncio
async def test_compact_summarize_fallback_literal_on_error(tmp_path):
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "summarizeWithModel": True, "recentTokens": 40, "minKeptMessages": 2}},
        provider=_FailProvider(),
    )
    _seed(agent)

    result = await agent.compact()
    assert result["summary"].startswith("Compacted previous")
    assert result["summary"] != ""


@pytest.mark.asyncio
async def test_auto_compaction_triggers_above_threshold(tmp_path):
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"experimentalV2": False, "enabled": True, "thresholdPercent": 0.0, "recentTokens": 4, "minKeptMessages": 1, "summarizeWithModel": False}},
        provider=provider,
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("a" * 40)
    assert any(e["type"] == "compaction_start" and e["reason"] == "auto" for e in events)
    assert any(e["type"] == "compaction_end" and e["reason"] == "auto" for e in events)
    assert agent.messages[0]["customType"] == "compaction_summary"
    assert agent.is_compacting is False
    assert agent.session_manager.get_last_compaction() is not None


@pytest.mark.asyncio
async def test_auto_compaction_respects_disabled(tmp_path):
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"enabled": False, "thresholdPercent": 0.0, "recentTokens": 4, "minKeptMessages": 1, "summarizeWithModel": False}},
        provider=provider,
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("a" * 40)
    assert not any(e["type"] == "compaction_start" for e in events)
    assert not any(m.get("customType") == "compaction_summary" for m in agent.messages)
    assert agent.session_manager.get_last_compaction() is None


@pytest.mark.asyncio
async def test_compaction_preserves_plan_state(tmp_path):
    """A plan set before compaction must survive: _plan stays set and the system
    prompt still contains the plan after compaction."""
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 50}},
        provider=provider,
    )
    # Seed enough messages to trigger compaction
    _seed(agent, count=15)

    # Set a plan (simulating what happens after a plan tool call)
    agent._plan = "1. analyze\n2. fix\n3. verify"
    # Also append a plan message so it survives compaction
    agent.session_manager.append_message({
        "role": "user",
        "customType": "plan",
        "content": "1. analyze\n2. fix\n3. verify",
        "timestamp": 1234567890,
    })

    # Compact
    result = await agent.compact()
    assert result["skipped"] is False

    # Plan is still set
    assert agent._plan == "1. analyze\n2. fix\n3. verify"

    # The plan message is still in the jsonl tree
    entries = agent.session_manager.get_entries()
    plan_entries = [
        e for e in entries
        if e.get("type") == "message" and e.get("message", {}).get("customType") == "plan"
    ]
    # Should also find plan messages stored via append_message (type: "message")
    if not plan_entries:
        plan_entries = [
            e for e in entries
            if isinstance(e, dict) and e.get("customType") == "plan"
        ]
    assert len(plan_entries) >= 1
    content = plan_entries[-1].get("message", {}).get("content") or plan_entries[-1].get("content", "")
    assert content == "1. analyze\n2. fix\n3. verify"

    # The dynamic context block (rebuilt from restored state) still carries the
    # plan; the stable system prompt must not (issue #93).
    dynamic = agent._dynamic_context_block()
    assert "# Active Plan" in dynamic
    assert "1. analyze" in dynamic
    assert "# Active Plan" not in agent._build_runtime_system_prompt()


@pytest.mark.asyncio
async def test_compaction_preserves_structured_plan_state(tmp_path):
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": False, "recentTokens": 50}},
    )
    _seed(agent, count=15)
    plan = [{"step": "analyze", "status": "in_progress"}, {"step": "fix", "status": "pending"}]
    agent._plan = plan
    agent.session_manager.append_message(
        {"role": "user", "customType": "plan", "content": plan, "timestamp": 1234567890}
    )

    result = await agent.compact()

    assert result["skipped"] is False
    assert agent._plan == plan
    assert "[>] analyze\n[ ] fix" in agent._dynamic_context_block()


def test_runtime_dynamic_context_contains_current_date(tmp_path):
    """Phase 16: the dynamic runtime block carries a fresh '# Current Date' section."""
    from datetime import datetime

    agent = _mk_agent(tmp_path, {})
    prompt = agent._dynamic_context_block()
    now = datetime.now().astimezone()
    offset = now.strftime("%z") or "+0000"
    assert "# Current Date" in prompt
    assert f"Today is {now:%Y-%m-%d} ({now:%A})" in prompt
    assert "local time" in prompt
    assert f"UTC{offset[:3]}:{offset[3:]}" in prompt
    # The date section is part of the dynamic tail, never the stable prefix.
    assert prompt.index("# Current Date") > 0
    assert "# Current Date" not in agent._build_runtime_system_prompt()


def test_stable_prompt_prefix_across_clock_tick(tmp_path):
    """Stability: two prompts built with different dates share an identical
    stable block (base prompt + plan + MCP).  The header's ``Current date:``
    line and the ``# Current Date`` section are the only date-dependent parts.

    Uses the real DefaultResourceLoader so _build_header() is exercised —
    a regression adding sub-day time to the header would be caught.
    """
    from datetime import datetime
    from unittest.mock import patch

    from one.resources.resource_loader import DefaultResourceLoader

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    cwd = tmp_path / "proj"
    cwd.mkdir(parents=True, exist_ok=True)
    settings = SettingsManager.in_memory()

    fixed_dt = datetime(2025, 6, 15, 10, 30, 0)
    with patch("one.resources.resource_loader.datetime") as mock_dt:
        mock_dt.now.return_value = fixed_dt.astimezone()
        mock_dt.side_effect = lambda *a, **kw: datetime(*a, **kw)

        loader = DefaultResourceLoader(cwd=str(cwd), agent_dir=str(agent_dir), settings_manager=settings)
        prompt = loader.get_system_prompt()

    # The header is date-only — no time component (regression guard).
    assert "Current date:" in prompt
    assert "Current time:" not in prompt
    import re

    first_line = prompt.split("\n")[0]
    assert not re.search(r"\d{2}:\d{2}", first_line), f"first line must not contain HH:MM: {first_line!r}"

    # Stable block: everything after the header (after ``user_privileges=...``)
    # must be identical regardless of clock tick.
    stable = prompt.split("user_privileges=", 1)[1]
    # Contains the base prompt's opening.
    assert "You are ONE an autonomous terminal agent." in stable


def test_build_header_is_date_only(tmp_path):
    """_build_header() must produce date-only output — no time component."""
    from one.resources.resource_loader import _build_header

    header = _build_header("/tmp/test")
    lines = header.split("\n")
    first_line = lines[0]
    assert "Current date:" in first_line
    assert "Current time:" not in first_line
    # No HH:MM pattern in the first line
    import re
    assert not re.search(r"\d{2}:\d{2}", first_line), f"first line must not contain HH:MM: {first_line!r}"


def test_agent_keeps_missing_context_window_unknown(tmp_path):
    """The internal fallback remains available without becoming UI metadata."""
    from one.core.agent_session import FALLBACK_CONTEXT_WINDOW
    from one.core.types import ModelInfo

    model = ModelInfo(provider="ollama-cloud", id="unknown-capacity-model", context_window=None)
    agent = _mk_agent(tmp_path, {}, model=model)
    assert agent.model is not None and agent.model.context_window is None

    usage = agent.get_context_usage()
    assert usage is not None
    assert usage["contextWindow"] is None
    assert usage["effectiveContextWindow"] == FALLBACK_CONTEXT_WINDOW
    assert usage["percent"] is None


@pytest.mark.asyncio
async def test_set_model_keeps_missing_context_window_unknown(tmp_path):
    from one.core.agent_session import FALLBACK_CONTEXT_WINDOW
    from one.core.types import ModelInfo

    agent = _mk_agent(tmp_path, {})
    other = ModelInfo(provider="openrouter", id="some/model", context_window=None)
    await agent.set_model(other)
    assert agent.model is not None and agent.model.context_window is None
    assert agent.get_context_usage()["effectiveContextWindow"] == FALLBACK_CONTEXT_WINDOW


@pytest.mark.asyncio
async def test_set_model_uses_verified_llama_runtime_context(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            assert api_key == ""
            assert model == "alias/with spaces"
            assert headers == {}
            return 16_384

    agent = _mk_agent(tmp_path, {})
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(ModelInfo(provider="llama.cpp", id="alias/with spaces", context_window=None,
                                    metadata_source="models.json"))
    assert agent.model is not None and agent.model.context_window == 16_384
    assert agent.model.manual_fields == frozenset()
    assert agent.model.metadata_source == "provider endpoint"
    usage = agent.get_context_usage()
    assert usage is not None and usage["contextWindow"] == 16_384
    assert usage["effectiveContextWindow"] == 14_336


@pytest.mark.asyncio
async def test_set_model_overrides_builtin_llama_context_with_runtime_props(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return 65_536

    agent = _mk_agent(tmp_path, {})
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(ModelInfo(provider="llama.cpp", id="local", context_window=32_768))
    assert agent.model is not None and agent.model.context_window == 65_536


@pytest.mark.asyncio
async def test_llama_endpoint_preserves_manual_limits_and_uses_server_constraint(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return 65_536

    manual = ModelInfo("llama.cpp", "local", context_window=100_000, input_limit=50_000,
                       metadata_source="models.json", manual_fields=frozenset({"context_window", "input_limit"}))
    agent = _mk_agent(tmp_path, {}, model=manual)
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(manual)
    assert agent.model is not None
    assert (agent.model.context_window, agent.model.input_limit, agent.model.server_context_window) == (100_000, 50_000, 65_536)
    assert agent._effective_context_window == 50_000


@pytest.mark.asyncio
async def test_llama_manual_smaller_context_wins_over_server_constraint(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return 65_536

    manual = ModelInfo("llama.cpp", "local", context_window=32_768, metadata_source="models.json",
                       manual_fields=frozenset({"context_window"}))
    agent = _mk_agent(tmp_path, {}, model=manual)
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(manual)
    assert agent.model is not None and agent.model.context_window == 32_768
    assert agent.model.server_context_window == 65_536
    assert agent._effective_context_window == 28_672


@pytest.mark.asyncio
async def test_repeated_catalog_and_endpoint_refresh_preserves_manual_limits(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return 65_536

    manual = ModelInfo("llama.cpp", "local", context_window=100_000, input_limit=50_000,
                       metadata_source="models.json", manual_fields=frozenset({"context_window", "input_limit"}))
    agent = _mk_agent(tmp_path, {}, model=manual)
    agent.providers = {"llama.cpp": LlamaProvider()}
    agent.model_registry.catalog.facts = {("llama.cpp", "local"): {"contextWindow": 1_000_000, "inputLimit": 272_000}}
    await agent.set_model(manual)
    await agent.refresh_context_window_metadata()
    assert agent.model is not None
    assert agent.model.metadata_source == "mixed"
    assert (agent.model.context_window, agent.model.input_limit, agent.model.server_context_window) == (100_000, 50_000, 65_536)


@pytest.mark.asyncio
async def test_session_refresh_updates_and_removes_catalog_overlays(tmp_path):
    base = ModelInfo("openai", "catalog-demo", context_window=100_000)
    agent = _mk_agent(tmp_path, {}, model=base)
    catalog = agent.model_registry.catalog
    catalog.facts = {("openai", "catalog-demo"): {"contextWindow": 1_000_000, "inputLimit": 272_000}}
    await agent.refresh_context_window_metadata()
    assert agent.model is not None and (agent.model.context_window, agent.model.input_limit) == (1_000_000, 272_000)

    catalog.facts = {("openai", "catalog-demo"): {"contextWindow": 500_000}}
    await agent.refresh_context_window_metadata()
    assert agent.model is not None and (agent.model.context_window, agent.model.input_limit) == (500_000, None)

    catalog.facts = {}
    await agent.refresh_context_window_metadata()
    assert agent.model is not None and agent.model.context_window == 100_000


@pytest.mark.asyncio
async def test_set_model_keeps_builtin_llama_context_when_props_unavailable(tmp_path):
    class LlamaProvider:
        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return None

    agent = _mk_agent(tmp_path, {})
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(ModelInfo(provider="llama.cpp", id="local", context_window=32_768))
    assert agent.model is not None and agent.model.context_window == 32_768


@pytest.mark.asyncio
async def test_llama_context_uses_model_specific_base_url(tmp_path):
    class LlamaProvider:
        def __init__(self, endpoint="global"):
            self.endpoint = endpoint

        def with_base_url(self, base_url):  # noqa: ANN001
            return LlamaProvider(base_url)

        async def get_context_window(self, api_key, model, headers):  # noqa: ANN001
            return 8_192 if self.endpoint == "http://model-server/v1" else None

    agent = _mk_agent(tmp_path, {})
    agent.providers = {"llama.cpp": LlamaProvider()}
    await agent.set_model(ModelInfo(provider="llama.cpp", id="local", base_url="http://model-server/v1"))
    assert agent.model is not None and agent.model.context_window == 8_192


@pytest.mark.asyncio
async def test_set_model_refreshes_stale_chatgpt_catalogue_context(tmp_path):
    class CodexProvider:
        async def list_models_detailed(self, api_key, headers):  # noqa: ANN001
            return [{"id": "gpt-codex", "contextWindow": 272_000}]

    agent = _mk_agent(tmp_path, {})
    agent.model_registry._auth.set_runtime_api_key("chatgpt", "test")
    agent.providers = {"chatgpt": CodexProvider()}
    await agent.set_model(ModelInfo(provider="chatgpt", id="gpt-codex", context_window=128_000))
    assert agent.model is not None and agent.model.context_window == 272_000


@pytest.mark.asyncio
async def test_endpoint_enriches_empty_models_json_capacity_and_reports_usage(tmp_path):
    class CodexProvider:
        async def list_models_detailed(self, api_key, headers):  # noqa: ANN001
            return [{"id": "gpt-codex", "contextWindow": 872_000, "maxContextWindow": 872_000}]

    model = ModelInfo("chatgpt", "gpt-codex", context_window=None, max_context_window=None,
                      metadata_source="models.json")
    agent = _mk_agent(tmp_path, {}, model=model)
    agent.model_registry._auth.set_runtime_api_key("chatgpt", "test")
    agent.providers = {"chatgpt": CodexProvider()}
    agent._exact_context_tokens = 11_169
    agent._exact_context_signature = agent._request_signature(agent._flatten_messages_for_provider())

    await agent.set_model(model)

    assert agent.model is not None
    assert (agent.model.context_window, agent.model.max_context_window) == (872_000, 872_000)
    assert agent.model.manual_fields == frozenset()
    assert agent.model.metadata_source == "provider endpoint"
    usage = agent.get_context_usage()
    assert usage is not None
    assert usage["contextWindow"] == usage["maxContextWindow"] == 872_000
    assert usage["effectiveContextWindow"] == 855_616
    assert usage["percent"] == usage["effectivePercent"] == pytest.approx(11_169 / 855_616 * 100)


def test_server_only_context_has_a_known_gauge_without_raw_context_window(tmp_path):
    model = ModelInfo("llama.cpp", "local", server_context_window=872_000)
    agent = _mk_agent(tmp_path, {}, model=model)
    agent._exact_context_tokens = 11_169
    agent._exact_context_signature = agent._request_signature(agent._flatten_messages_for_provider())

    usage = agent.get_context_usage()
    assert usage is not None
    assert usage["contextWindow"] is None
    assert usage["selectedContextWindow"] == 872_000
    assert usage["percent"] == usage["effectivePercent"] == pytest.approx(11_169 / 855_616 * 100)


@pytest.mark.asyncio
async def test_auto_compaction_not_below_threshold(tmp_path):
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"thresholdPercent": 100.0, "recentTokens": 4, "minKeptMessages": 1, "summarizeWithModel": False}},
        provider=provider,
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("a" * 40)
    assert not any(e["type"] == "compaction_start" for e in events)
    assert not any(m.get("customType") == "compaction_summary" for m in agent.messages)


# ── Fix 1: compact busy guard ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compact_busy_when_streaming(tmp_path):
    """Manual compact() during an active prompt must return busy, not mutate state."""
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}})
    _seed(agent, count=10)
    total_before = len(agent.messages)

    # Pretend streaming is active (simulates a prompt in flight).
    agent._is_streaming = True
    result = await agent.compact()
    assert result["busy"] is True
    assert result["skipped"] is True
    assert len(agent.messages) == total_before  # no mutation
    assert agent.session_manager.get_last_compaction() is None


# ── Fix 2: context-limit compaction during retry ─────────────────────────────

class _ContextLimitProvider:
    """Provider that fails with a context-limit error on first call, succeeds on second."""

    def __init__(self) -> None:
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

        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("openrouter API error 400: maximum context length exceeded")
        return ChatResult(text="Task completed successfully.\n\nThe previous conversation history was summarized during compaction, reducing the context so the model can respond. This is the final answer with no tool calls needed.", raw={}, usage={}, stop_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [
    {"enabled": True, "maxRetries": 3, "baseDelayMs": 1, "maxDelayMs": 1},
    {"enabled": False, "maxRetries": 3, "baseDelayMs": 1, "maxDelayMs": 1},
    {"enabled": True, "maxRetries": 0, "baseDelayMs": 1, "maxDelayMs": 1},
])
async def test_retry_context_limit_triggers_compaction(tmp_path, retry):
    """A context-length error should compact before retrying, not just retry blindly."""
    provider = _ContextLimitProvider()
    agent = _mk_agent(
        tmp_path,
        {
            "compaction": {"summarizeWithModel": False, "recentTokens": 30, "minKeptMessages": 1},
            "retry": retry,
            "tools": {"maxSteps": 2, "timeoutSec": 5},
        },
        provider=provider,
    )
    _seed(agent, count=10)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")
    # Provider should have been called twice: fail → compact → success.
    assert provider.calls == 2
    # The retry should include a compaction_start with reason "context_limit_retry".
    assert any(e["type"] == "compaction_start" and e["reason"] == "context_limit_retry" for e in events)
    # The final turn should succeed.
    assert any(e["type"] == "turn_end" and e.get("ok") is True for e in events)
    assert not agent.is_streaming


# ── Fix 3: _is_compacting resets in finally + abort check after auto-compaction ─


@pytest.mark.asyncio
async def test_compaction_resets_flag_on_error(tmp_path):
    """If compaction raises (e.g. summarizer error), _is_compacting must be False."""
    agent = _mk_agent(
        tmp_path,
        {"compaction": {"summarizeWithModel": True, "recentTokens": 4, "minKeptMessages": 1}},
        provider=_FailProvider(),
    )
    _seed(agent, count=10)
    assert agent.is_compacting is False

    result = await agent.compact()
    assert result["skipped"] is False
    assert agent.is_compacting is False  # must be reset even on summarizer failure


@pytest.mark.asyncio
async def test_auto_compaction_abort_check_before_followup(tmp_path):
    """After auto-compaction the session must check abort before draining queued messages."""
    provider = _Provider(["DONE"])
    agent = _mk_agent(
        tmp_path,
        {
            "compaction": {"enabled": True, "thresholdPercent": 0.0, "recentTokens": 4, "minKeptMessages": 1, "summarizeWithModel": False},
            "retry": {"enabled": False},
            "tools": {"maxSteps": 2, "timeoutSec": 5},
        },
        provider=provider,
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    # Start a prompt, queue a steer+followup, then abort.
    task = asyncio.create_task(agent.prompt("first"))
    await asyncio.sleep(0.01)
    await agent.steer("queued-steer")
    await agent.follow_up("queued-follow")
    await agent.abort()
    await task

    # Queues must be preserved (not drained).
    assert agent.get_pending_queues() == {"steering": ["queued-steer"], "followUp": ["queued-follow"]}


@pytest.mark.asyncio
async def test_wait_for_idle_waits_for_compaction(tmp_path):
    """wait_for_idle should not return while compacting."""
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}})
    _seed(agent, count=10)

    agent._is_compacting = True
    done = asyncio.Event()

    async def _wait():
        await agent.wait_for_idle()
        done.set()

    task = asyncio.create_task(_wait())
    await asyncio.sleep(0.05)
    assert not done.is_set()  # should still be waiting
    agent._is_compacting = False
    await task
    assert done.is_set()


@pytest.mark.asyncio
async def test_disabled_v2_knobs_do_not_change_legacy_compaction(tmp_path):
    base = {"experimentalV2": False, "summarizeWithModel": True, "recentTokens": 50, "minKeptMessages": 2}
    variants = [base, {**base, "experimentalV2": False, "strategy": "extractive", "cacheAware": False,
                       "buffer": {"percent": 99, "minTokens": 1},
                       "summary": {"maxOutputTokens": 1}, "constraints": {"enabled": False},
                       "failure": {"latchAfter": 1}, "rehydrate": {"enabled": True},
                       "precompute": {"enabled": True}}]
    results = []
    for config in variants:
        provider = _Provider(["same summary"])
        agent = _mk_agent(tmp_path, {"compaction": config}, provider=provider)
        _seed(agent, 15)
        result = await agent.compact()
        retained = [{k: v for k, v in message.items() if k != "timestamp"} for message in agent.messages]
        results.append((result["summary"], provider.last_messages, retained))
    assert results[0] == results[1]


@pytest.mark.asyncio
async def test_v2_irreducible_and_long_summary_preserve_history(tmp_path):
    from copy import deepcopy

    model = ModelInfo("openai", "small", context_window=16000)
    config = {"experimentalV2": True, "recentTokens": 10, "minKeptMessages": 1,
              "summary": {"maxOutputTokens": 10}, "summarizeWithModel": True}
    provider = _Provider(["x" * 100000])
    agent = _mk_agent(tmp_path, {"compaction": config}, provider=provider, model=model)
    _seed(agent, 10)
    before = deepcopy(agent.messages)
    result = await agent.compact()
    assert result["failureReason"] == "invalid_fallback" and result["summary"] == ""
    assert agent.messages == before and agent.session_manager.get_last_compaction() is None
    assert provider.calls == 2
    agent.messages = [{"role": "user", "content": "x" * 100000}]
    before = deepcopy(agent.messages)
    result = await agent.compact(reason="auto")
    # A single indivisible message that cannot fit is an oversized exchange,
    # not a floor problem; the reason must say which one it was.
    assert result["skipReason"] == "oversized_exchange"
    assert agent.messages == before and provider.calls == 2


@pytest.mark.asyncio
async def test_v2_short_manual_and_resume(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True, "summarizeWithModel": False}})
    _seed(agent, 2)
    original = list(agent.messages)
    result = await agent.compact()
    assert not result["skipped"]
    assert agent.messages[1:] == original
    assert agent.session_manager.build_session_context()["messages"] == agent.messages


@pytest.mark.asyncio
async def test_v2_oversize_prompt_does_not_call_provider(tmp_path):
    provider = _Provider(["unexpected"])
    model = ModelInfo("openai", "small", context_window=16000)
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}}, provider=provider, model=model)
    await agent.prompt("x" * 100000)
    assert provider.calls == 0
    assert agent.session_manager.get_last_compaction() is None
    assert "shorten the latest exchange" in str(agent.messages[-1]["content"])


@pytest.mark.asyncio
async def test_v2_preflight_exact_threshold_and_no_stale_count(tmp_path):
    class CountingProvider(_Provider):
        async def count_request_tokens(self, **kwargs):
            return self.count

    provider = CountingProvider(["ok"])
    provider.count = 11999
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True, "summarizeWithModel": False}},
                      provider=provider, model=ModelInfo("openai", "small", context_window=32000))
    _seed(agent, 2)
    calls = []

    async def compact(**kwargs):
        calls.append(kwargs["reason"])
        return {"skipped": True}

    agent.compact = compact
    await agent._preflight_compact()
    assert calls == []
    provider.count = 12000
    await agent._preflight_compact()
    assert calls == ["auto_preflight"]
    # T012/T015: 28001 fits the 32000 window (leaving > minOutput), so it is now
    # sendable; only a request with no output room may abort.
    provider.count = 28001
    await agent._preflight_compact()
    provider.count = 32000
    with pytest.raises(RuntimeError, match="shorten the latest exchange"):
        await agent._preflight_compact()


@pytest.mark.asyncio
async def test_v2_resume_restores_dropped_plan_and_native_pair(tmp_path):
    config = {"experimentalV2": True, "summarizeWithModel": False, "recentTokens": 1, "minKeptMessages": 1}
    agent = _mk_agent(tmp_path, {"compaction": config})
    sm = agent.session_manager
    sm.append_message({"role": "user", "customType": "plan", "content": "fix it"})
    for message in [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "latest"},
        {"role": "assistant", "content": "", "_nativeToolCalls": [{"id": "x", "name": "read", "arguments": {}}]},
        {"role": "toolResult", "content": "result", "_nativeToolCallId": "x"},
    ]:
        sm.append_message(message)
    agent.messages = sm.build_session_context()["messages"]
    agent._restore_plan_from_messages(agent.messages)
    assert not (await agent.compact())["skipped"]
    resumed = AgentSession(sm, agent.settings_manager, agent.model_registry, _Loader(), agent.model, "medium")
    assert resumed._plan == "fix it"
    assert resumed.messages == agent.messages
    assert resumed.messages[-2]["_nativeToolCalls"][0]["id"] == resumed.messages[-1]["_nativeToolCallId"]


@pytest.mark.asyncio
@pytest.mark.parametrize("large_previous", [False, True])
async def test_v2_oversize_summary_request_skips_without_provider(tmp_path, large_previous):
    from copy import deepcopy

    provider = _Provider(["unexpected"])
    config = {"experimentalV2": True, "recentTokens": 1, "minKeptMessages": 1,
              "summary": {"maxOutputTokens": 10}}
    agent = _mk_agent(tmp_path, {"compaction": config}, provider=provider,
                      model=ModelInfo("openai", "small", context_window=16000))
    _seed(agent, 2, prefix="x" * 70000 if not large_previous else "old {}")
    if large_previous:
        agent.session_manager.append_compaction("p" * 70000, agent.session_manager.get_message_entry_ids()[0], 0)
    before = deepcopy(agent.messages)
    result = await agent.compact()
    if large_previous:
        # V2 bounds previous checkpoints in the prompt, then repairs once.
        assert result["failureReason"] == "invalid_fallback" and result["summary"] == ""
    else:
        assert result["skipReason"] == "oversized_exchange"
    assert agent.messages == before and provider.calls == (2 if large_previous else 0)
    assert agent.session_manager.get_compaction_stats()["completed"] == int(large_previous)


@pytest.mark.asyncio
async def test_v2_summary_exact_wire_count_and_cache_restored(tmp_path):
    class CountingProvider(_Provider):
        async def count_request_tokens(self, **kwargs):
            self.counted = kwargs["messages"]
            return 1000

    provider = CountingProvider(["summary"])
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}}, provider=provider,
                      model=ModelInfo("openai", "small", context_window=16000))
    agent._exact_context_tokens, agent._exact_context_signature = 123, "old"
    assert await agent._summarize_context([{"role": "user", "content": "hello"}]) == "summary"
    assert provider.counted == provider.last_messages
    assert provider.last_messages[0]["content"] == "You are a conversation summarizer."
    assert (agent._exact_context_tokens, agent._exact_context_signature) == (123, "old")
    assert provider.max_tokens == agent._context_budget(request_tokens=1000).outgoing_max_tokens


@pytest.mark.asyncio
async def test_v2_candidate_exact_count_uses_candidate_shape_without_caching(tmp_path):
    class CountingProvider(_Provider):
        async def count_request_tokens(self, **kwargs):
            self.counted = kwargs["messages"]
            return 1000

    provider = CountingProvider([])
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True, "summarizeWithModel": False,
                                                "recentTokens": 1, "minKeptMessages": 1}}, provider=provider)
    _seed(agent, 3)
    agent._exact_context_tokens, agent._exact_context_signature = 123, "old"
    result = await agent.compact()
    assert not result["skipped"]
    # The count used the concrete candidate view: the projection window without the live
    # handoff and without the request-scoped runtime turn (issue #112).
    assert provider.counted == agent._flatten_messages_for_provider(include_runtime_context=False)
    assert (agent._exact_context_tokens, agent._exact_context_signature) == (123, "old")


@pytest.mark.asyncio
@pytest.mark.parametrize("error_name", ["_RunAdmissionError", "_CompactionInputError"])
async def test_v2_summary_admission_and_input_errors_propagate(tmp_path, error_name):
    from one.core import agent_session

    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}})
    async def fail(*args, **kwargs):
        raise getattr(agent_session, error_name)("refused")

    agent._invoke_provider = fail
    with pytest.raises(getattr(agent_session, error_name), match="refused"):
        await agent._summarize_context([{"role": "user", "content": "hello"}])


# --- Single-turn (agentic loop) compaction regressions -----------------------
# A session with one user message and many tool steps used to be structurally
# uncompactable: the whole history counted as the "latest exchange".


def _seed_agentic_loop(agent: AgentSession, steps: int = 12, tool_chars: int = 4000) -> None:
    sm = agent.session_manager
    sm.append_message({"role": "user", "content": "fix the failing test"})
    for i in range(steps):
        sm.append_message({
            "role": "assistant", "content": "",
            "_nativeToolCalls": [{"id": f"c{i}", "name": "bash", "arguments": {"command": f"cmd {i}"}}],
        })
        sm.append_message({
            "role": "toolResult", "content": json.dumps({"tool": "bash", "ok": True, "output": "y" * tool_chars}),
            "_nativeToolCallId": f"c{i}",
        })
    agent.messages = sm.build_session_context()["messages"]


@pytest.mark.asyncio
async def test_v2_single_user_turn_compacts_by_splitting_the_exchange(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1000, "minKeptMessages": 8,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    _seed_agentic_loop(agent, steps=12)
    before = len(agent.messages)
    result = await agent.compact(reason="auto_preflight")
    assert not result["skipped"], result
    assert len(agent.messages) < before
    # The kept tail must start at a tool step, never with an orphaned result.
    assert agent.messages[1]["role"] == "assistant"
    assert agent.messages[1].get("_nativeToolCalls")
    assert agent.messages[2]["role"] == "toolResult"
    assert agent.messages[2]["_nativeToolCallId"] == agent.messages[1]["_nativeToolCalls"][0]["id"]


@pytest.mark.asyncio
async def test_v2_skip_records_reason_and_budget_in_durable_stats(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1, "minKeptMessages": 1,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    agent.messages = [{"role": "user", "content": "x" * 200000}]
    agent.session_manager.append_message(agent.messages[0])
    result = await agent.compact(reason="auto_preflight")
    assert result["skipped"] and result["skipReason"] == "oversized_exchange"
    stats = agent.session_manager.get_compaction_stats()
    assert stats["skipReasons"] == {"oversized_exchange": 1}
    assert stats["lastSkip"]["skipReason"] == "oversized_exchange"
    assert stats["lastSkip"]["reason"] == "auto_preflight"
    assert stats["lastSkip"]["availableTokens"] is not None


@pytest.mark.asyncio
async def test_v2_preflight_accepts_candidate_above_trigger_but_within_budget(tmp_path):
    """A survival compaction must not be rejected by the hysteresis threshold."""
    class CountingProvider(_Provider):
        async def count_request_tokens(self, **kwargs):
            return self.count

    class ShapeAwareProvider(_Provider):
        """Count the fixed prompt small and the full request near the budget."""

        def __init__(self):
            super().__init__([])
            self.full_count = 0

        async def count_request_tokens(self, **kwargs):
            messages = kwargs["messages"]
            # The fixed prompt overhead is represented by the system message;
            # dynamic runtime context stays in that system-role prompt here.
            conversation = [m for m in messages if m.get("role") != "system"]
            if not conversation:
                return 500
            return self.full_count

    provider = ShapeAwareProvider()
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1, "minKeptMessages": 1,
    }}, provider=provider, model=ModelInfo("openai", "small", context_window=32000))
    _seed(agent, 4)
    budget = agent._context_budget()
    # The trigger sits at 80% of the input budget; 95% is above it but still
    # inside the hard budget, which is exactly the case that used to be refused.
    provider.full_count = int(budget.input_budget * 0.95)
    result = await agent.compact(reason="auto_preflight")
    assert not result["skipped"], result


@pytest.mark.asyncio
async def test_v2_elision_fits_budget_without_mutating_history(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1, "minKeptMessages": 1, "elideToolResults": True,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    _seed_agentic_loop(agent, steps=6, tool_chars=20000)
    durable_before = [dict(m) for m in agent.session_manager.build_session_context()["messages"]]
    result = await agent.compact(reason="auto_preflight")
    assert not result["skipped"], result
    # Durable message entries are untouched; only the live provider view was
    # reduced. The branch gains a compaction entry, not rewritten messages.
    assert agent.session_manager.get_compaction_stats()["elided"]["count"] >= 1
    durable_after = [e["message"] for e in agent.session_manager.get_branch()
                     if e.get("type") == "message"]
    assert durable_after == durable_before
    # The live view is smaller than the durable history it was derived from.
    assert sum(agent._approx_message_tokens(m) for m in agent.messages) < sum(
        agent._approx_message_tokens(m) for m in durable_before)


@pytest.mark.asyncio
async def test_v2_elision_can_be_disabled(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1, "minKeptMessages": 1, "elideToolResults": False,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    _seed_agentic_loop(agent, steps=6, tool_chars=20000)
    result = await agent.compact(reason="auto_preflight")
    assert result["skipped"]
    assert agent.session_manager.get_compaction_stats()["elided"] == {}


@pytest.mark.asyncio
async def test_context_usage_reports_count_source(tmp_path):
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}})
    _seed(agent, 2)
    assert agent.get_context_usage()["countSource"] == "estimate"
    request = agent._flatten_messages_for_provider()
    agent._exact_context_tokens = 1234
    agent._exact_context_signature = agent._request_signature(request)
    usage = agent.get_context_usage()
    assert usage["countSource"] == "exact" and usage["tokens"] == 1234
    # T003: the shared measurement records its source and applied margin.
    assert usage["measurementSource"] == "exact" and usage["measurementMargin"] == 1.0
    agent._exact_context_tokens = None
    assert agent.get_context_usage()["measurementSource"] == "estimate"


def test_merge_elision_stats_accumulates_and_rejects_zero():
    """Counter merging must add passes and never record a zero reduction."""
    from one.core.agent_session import _merge_elision_stats

    assert _merge_elision_stats(None, None) is None
    assert _merge_elision_stats(None, {"count": 0, "tokensReclaimed": 0}) is None
    assert _merge_elision_stats({"count": 0, "tokensReclaimed": 0}, {"count": 0, "tokensReclaimed": 0}) is None
    assert _merge_elision_stats({"count": 4, "tokensReclaimed": 900}, None) == {
        "count": 4, "tokensReclaimed": 900,
    }
    assert _merge_elision_stats({"count": 4, "tokensReclaimed": 900}, {"count": 0, "tokensReclaimed": 0}) == {
        "count": 4, "tokensReclaimed": 900,
    }, "a zero-gain later pass must not erase the earlier reduction"
    assert _merge_elision_stats({"count": 4, "tokensReclaimed": 900}, {"count": 2, "tokensReclaimed": 100}) == {
        "count": 6, "tokensReclaimed": 1000,
    }


@pytest.mark.asyncio
async def test_v2_preflight_guard_allows_many_needed_compactions(tmp_path):
    """The guard must stop livelocks, not long turns with real reductions."""
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=16000))
    agent.messages = [{"role": "user", "content": "x" * 40000}]
    agent.session_manager.append_message(agent.messages[0])
    calls: list[str] = []

    async def reducing(**kwargs):
        calls.append(kwargs["reason"])
        agent.messages = [{"role": "user", "content": "summary"}]
        return {"skipped": False, "summary": "s"}

    agent.compact = reducing

    for need in range(1, 5):
        for _ in range(12):
            agent.messages.append({"role": "assistant", "content": "a" * 3000})
            agent.messages.append({"role": "toolResult", "content": "t" * 3000})
        await agent._preflight_compact()
        assert len(calls) == need, f"needed compaction #{need} was blocked"


@pytest.mark.asyncio
async def test_v2_preflight_guard_stops_repeated_no_progress(tmp_path):
    """Two consecutive no-progress attempts must stop the loop, not spin."""
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=16000))
    agent.messages = [{"role": "user", "content": "x" * 40000}]
    agent.session_manager.append_message(agent.messages[0])
    calls: list[str] = []

    async def stuck(**kwargs):
        calls.append(kwargs["reason"])
        return {"skipped": True, "skipReason": "no_safe_reduction"}

    agent.compact = stuck
    for _ in range(5):
        with pytest.raises(RuntimeError, match="Request needs"):
            await agent._preflight_compact()
    assert len(calls) == 2, "guard must cap consecutive no-progress attempts at two"


@pytest.mark.asyncio
async def test_v2_zero_min_kept_messages_still_compacts(tmp_path):
    """minKeptMessages=0 is a valid setting and must not become a refusal."""
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 20, "minKeptMessages": 0,
    }}, model=ModelInfo("openai", "small", context_window=32000))
    _seed(agent, 5)
    result = await agent.compact()
    assert not result["skipped"], result


def _seed_tool_heavy(agent: AgentSession, results: int, size: int) -> None:
    """One user turn followed by ``results`` tool calls with huge observations."""
    sm = agent.session_manager
    sm.append_message({"role": "user", "content": "do the task"})
    for i in range(results):
        sm.append_message({"role": "assistant", "content": "",
                           "_nativeToolCalls": [{"id": f"c{i}", "name": "web_deepsearch", "arguments": {}}]})
        sm.append_message({"role": "toolResult", "content": "x" * size, "_nativeToolCallId": f"c{i}"})
    agent.messages = sm.build_session_context()["messages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
@pytest.mark.parametrize(
    ("results", "size"),
    [
        (30, 30_000),   # many medium results, far over budget
        (8, 60_000),    # few large results
        (3, 120_000),   # very few huge results
        (2, 400_000),   # a single result larger than the input budget
        (1, 500_000),   # one indivisible oversized observation
    ],
)
async def test_compaction_survives_tool_heavy_single_turn(tmp_path, v2, results, size):
    """A single-turn tool loop must always compact down to a sendable request.

    Regression for the incident where ``maxOutputTokens: 32768`` left no output
    room and the turn died with "Context window has no room for output" because
    the legacy retention kept ``minKeptMessages`` huge tool results verbatim.
    """
    provider = _Provider(["done"])
    model = ModelInfo("openai", "test-model", context_window=131_072)
    agent = _mk_agent(
        tmp_path,
        {"generation": {"maxOutputTokens": 32_768},
         "compaction": {"summarizeWithModel": False, "experimentalV2": v2}},
        provider=provider,
        model=model,
    )
    _seed_tool_heavy(agent, results, size)
    assert agent.get_context_usage()["tokens"] > agent.get_context_usage()["effectiveContextWindow"]

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("continue")

    # The turn must complete with a real provider response, not a hard error.
    assert provider.calls >= 1
    final = agent.messages[-1]
    assert "done" in str(final.get("content"))
    assert "no room for output" not in str(final.get("content"))
    # And the live context must now fit the input budget.
    usage = agent.get_context_usage()
    assert usage["tokens"] <= usage["effectiveContextWindow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
async def test_compaction_keeps_output_room_with_large_max_output_tokens(tmp_path, v2):
    """A large generation.maxOutputTokens must not starve the output reserve.

    The reserve is capped at a fraction of the window, so a 32k output setting
    on a 131k window still leaves a usable input budget and a positive
    ``outgoingMaxTokens`` after compaction.
    """
    provider = _Provider(["done"])
    model = ModelInfo("openai", "test-model", context_window=131_072)
    agent = _mk_agent(
        tmp_path,
        {"generation": {"maxOutputTokens": 32_768},
         "compaction": {"summarizeWithModel": False, "experimentalV2": v2}},
        provider=provider,
        model=model,
    )
    _seed_tool_heavy(agent, 6, 40_000)
    await agent.prompt("continue")
    usage = agent.get_context_usage()
    assert usage["outgoingMaxTokens"] > 0
    assert usage["tokens"] <= usage["effectiveContextWindow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("v2", [False, True])
async def test_summarizer_request_is_charged_its_own_size_not_full_history(tmp_path, v2):
    """The compaction summarizer must not be rejected for the live history's size.

    Regression: ``_current_request_tokens`` ignored its ``request`` argument in
    legacy mode and estimated ``self.messages`` instead. The summarizer sends a
    small request, but the output-room check charged it the full 73k-token
    history, computed ``outgoing_max_tokens == 0`` and aborted compaction with
    "Context window has no room for output" — the exact incident symptom.
    """
    provider = _Provider(["SUMMARY: did stuff"])
    model = ModelInfo("openai", "test-model", context_window=49_152)
    agent = _mk_agent(
        tmp_path,
        {"generation": {"maxOutputTokens": 32_768},
         "compaction": {"summarizeWithModel": True, "experimentalV2": v2,
                        "minKeptMessages": 20}},
        provider=provider,
        model=model,
    )
    _seed_tool_heavy(agent, 11, 17_000)
    usage = agent.get_context_usage()
    assert usage["tokens"] > usage["effectiveContextWindow"]

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("continue")

    final = str(agent.messages[-1].get("content"))
    assert "no room for output" not in final
    # The summarizer ran (a compaction completed) and the live context now fits.
    assert any(e["type"] == "compaction_end" and not (e.get("result") or {}).get("skipped")
               for e in events)
    after = agent.get_context_usage()
    assert after["tokens"] <= after["effectiveContextWindow"]


def test_current_request_tokens_honors_the_passed_request(tmp_path):
    """A small auxiliary request must be estimated as itself, not as the history."""
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": False, "summarizeWithModel": False}})
    _seed_tool_heavy(agent, 8, 20_000)
    small = [{"role": "system", "content": "summarize"},
             {"role": "user", "content": "short prompt"}]
    full = agent._estimate_request_tokens()
    assert agent._current_request_tokens(small) < full
    assert agent._current_request_tokens(small) < 1_000


def test_calibration_includes_tool_schemas(tmp_path):
    """Calibration must count tool schemas, matching the wire request.

    Regression: ``_record_context_usage`` summed only message tokens. A small
    summarizer request is dominated by the tool schemas, so the provider's
    prompt_tokens (which include them) produced a ~1.66x calibration that then
    inflated every later estimate and made a fitting context look over budget.
    """
    class _NativeProvider(_Provider):
        supports_native_tools = True

    provider = _NativeProvider(["ok"])
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}}, provider=provider)
    agent.providers["openai"].supports_native_tools = True
    _seed(agent, 2)
    # A small request: messages are tiny, tool schemas dominate.
    request = [{"role": "system", "content": "summarize"},
               {"role": "user", "content": "short"}]
    tools_tokens = (len(json.dumps(agent._native_tool_definitions(), ensure_ascii=False)) + 3) // 4
    assert tools_tokens > 0
    # Report prompt_tokens equal to the full wire estimate (messages + tools).
    raw = sum(agent._approx_message_tokens(m) for m in request) + tools_tokens
    wire_estimate = max(1, int(raw * 1.15) + 256)
    agent._record_context_usage({"prompt_tokens": wire_estimate}, request)
    # Calibration stays ~1.0 instead of inflating by the tool-schema share.
    assert agent._context_calibration == pytest.approx(1.0, abs=0.05)


@pytest.mark.asyncio
async def test_auxiliary_requests_do_not_calibrate_the_estimator(tmp_path):
    """Only the main response request may calibrate the token estimator.

    Regression: the compaction summarizer's usage folded its (denser) ratio into
    the single global calibration factor, inflating the main estimate so a
    fitting context looked over budget.
    """
    class _UsageProvider(_Provider):
        async def chat(self, *args: Any, **kwargs: Any) -> Any:
            from one.providers.base import ChatResult
            # Report a prompt_tokens far above the estimate so calibration would
            # move if this request were allowed to calibrate.
            return ChatResult(text="ok", raw={}, usage={"prompt_tokens": 100_000, "completion_tokens": 1},
                              stop_reason="stop")

    provider = _UsageProvider(["ok"])
    agent = _mk_agent(tmp_path, {"compaction": {"summarizeWithModel": False}}, provider=provider)
    _seed(agent, 2)
    before = agent._context_calibration
    request = [{"role": "system", "content": "summarize"},
               {"role": "user", "content": "short"}]
    await agent._invoke_provider(request, allow_live_stream=False, count_output_generation=False,
                                 purpose="compaction")
    assert agent._context_calibration == before, "auxiliary request must not calibrate"
    await agent._invoke_provider(agent._flatten_messages_for_provider(), allow_live_stream=False,
                                 count_output_generation=False, purpose="response")
    assert agent._context_calibration > before, "response request must calibrate"


@pytest.mark.asyncio
async def test_v2_sendable_skip_does_not_exhaust_preflight_guard(tmp_path):
    """Regression: a still-sendable skip at ~80% must not spend the guard.

    The reported failure was: first auto-compaction near the threshold skipped
    ("already within the limit"), later the history crossed the budget, but the
    preflight guard had already been consumed so no real compaction ran and the
    agent aborted with "Request needs N tokens".  A skipped attempt while the
    request is still sendable is a no-op and must not count.
    """
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=16000))
    agent.messages = [{"role": "user", "content": "x" * 1000}]
    agent.session_manager.append_message(agent.messages[0])
    calls: list[str] = []

    async def stuck(**kwargs):
        calls.append(kwargs["reason"])
        return {"skipped": True, "skipReason": "no_safe_reduction"}

    agent.compact = stuck
    # Deterministic preflight inputs: always above threshold, with a fixed size.
    size = {"tokens": 12000}

    async def _exact(*a, **k):
        return size["tokens"]

    agent._v2_should_compact = lambda tokens: True
    agent._exact_request_tokens = _exact
    agent._estimate_request_tokens = lambda *a, **k: size["tokens"]

    # While the request still fits with output room, repeated skips are no-ops.
    agent._v2_request_sendable = lambda *_a, **_k: True
    for _ in range(6):
        await agent._preflight_compact()
    assert len(calls) == 6, "sendable skips must not consume the guard"
    assert agent._v2_preflight_compactions == 0

    # Once the request is genuinely unsendable, the guard must still allow the
    # two structural attempts before capping.
    size["tokens"] = 40000
    agent._v2_request_sendable = lambda *_a, **_k: False
    for _ in range(4):
        with pytest.raises(RuntimeError, match="Request needs"):
            await agent._preflight_compact()
    assert len(calls) == 8, "unsendable skips must still be capped at two"


def test_v2_l5_planner_shrinks_tail_to_newest_messages(tmp_path):
    """T021: _plan_projection_truncation keeps the newest replay-safe suffix."""
    # 9000 rather than 8000: the planner budgets the whole request, including the
    # advertised tool schemas, and this test only asserts *that* the tail is shrunk
    # to the newest suffix - 9000 still forces truncation (the 40k-char tail is
    # well over the window) without sitting exactly on the tool-schema edge.
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=9000))
    summary = {"role": "custom", "customType": "compaction_summary", "content": "s"}
    tail = [{"role": "assistant", "content": "a" * 2000} for _ in range(20)]
    budget = agent._context_budget()
    plan = agent._plan_projection_truncation(summary, [], tail, budget=budget)
    assert plan["reason"] == "ok", plan
    assert plan["tail_pos"] > 0
    assert plan["tokens_after"] <= (budget.selected_context_window or 8000)


def test_v2_l5_planner_reports_impossible_when_pins_alone_overflow(tmp_path):
    """T021: pinned summary/derivatives alone exceeding the window is impossible."""
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "small", context_window=300))
    summary = {"role": "custom", "customType": "compaction_summary", "content": "s" * 50000}
    plan = agent._plan_projection_truncation(summary, [], [{"role": "assistant", "content": "x"}],
                                             budget=agent._context_budget())
    assert plan["reason"] == "impossible"
    assert plan["blocked_reason"] in {"pinned_prefix_exceeds_budget", "atomic_tail_exceeds_budget"}


@pytest.mark.asyncio
async def test_v2_l5_wiring_commits_truncate_when_unsendable(tmp_path, monkeypatch):
    """T021: when the retained-tail candidate is unsendable, the L5 plan is
    applied and the compaction commits with strategy=truncate instead of a
    no_safe_reduction skip."""
    from one.core.compaction.retention import RetentionPlan

    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 2000, "minKeptMessages": 2,
    }}, model=ModelInfo("openai", "small", context_window=9000))
    _seed_agentic_loop(agent, steps=12, tool_chars=200)
    total = len(agent.messages)
    # Deterministically keep a tail (so keep_start > 0) and report every
    # summary+tail candidate as unsendable so only L5 can commit.
    monkeypatch.setattr("one.core.agent_session.plan_retention",
                        lambda *a, **k: RetentionPlan(total - 6, 100, "ok"))

    async def fake_exact(messages=None, **kw):
        if messages and any(isinstance(m, dict) and m.get("customType") == "compaction_summary"
                            for m in messages):
            return 9500
        return 1000
    monkeypatch.setattr(agent, "_exact_request_tokens", fake_exact)

    result = await agent.compact(reason="auto_preflight")
    assert result["skipped"] is False, result
    assert result.get("strategy") == "truncate", result
    assert agent.session_manager.get_last_compaction().get("strategy") == "truncate"


@pytest.mark.asyncio
async def test_v2_l5_reports_impossible_for_indivisible_oversize(tmp_path):
    """T021: a single oversized atomic message still yields an explicit skip."""
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 1, "minKeptMessages": 1,
    }}, model=ModelInfo("openai", "small", context_window=8000))
    agent.messages = [{"role": "user", "content": "x" * 200000}]
    agent.session_manager.append_message(agent.messages[0])
    before = list(agent.messages)
    result = await agent.compact(reason="auto_preflight")
    assert result["skipped"] is True
    assert result["skipReason"] in {
        "oversized_exchange", "atomic_tail_exceeds_budget", "pinned_prefix_exceeds_budget",
        "no_safe_reduction",
    }
    assert agent.messages == before


@pytest.mark.asyncio
async def test_v2_emits_phase_progress_events(tmp_path):
    """T041: a v2 compaction emits bounded compaction_progress phase events."""
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 500, "minKeptMessages": 4,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    _seed_agentic_loop(agent, steps=10, tool_chars=500)
    events: list[dict] = []
    agent._listeners.append(events.append)
    await agent.compact(reason="auto_preflight")
    phases = [e.get("phase") for e in events if e.get("type") == "compaction_progress"]
    assert phases[:1] == ["planning"]
    assert {"planning", "pruning", "summarizing"}.issubset(set(phases))
    assert all("summary" not in e and "prompt" not in e for e in events
               if e.get("type") == "compaction_progress")
    assert all(isinstance(e.get("elapsedMs"), int) for e in events
               if e.get("type") == "compaction_progress")


@pytest.mark.asyncio
async def test_compaction_never_emits_thinking_for_v2(tmp_path):
    """T042: compaction must not emit thinking deltas or partial summaries."""
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 500, "minKeptMessages": 4,
    }}, model=ModelInfo("openai", "small", context_window=16000))
    _seed_agentic_loop(agent, steps=10, tool_chars=500)
    events: list[dict] = []
    agent._listeners.append(events.append)
    await agent.compact(reason="auto_preflight")
    types = [e.get("type") for e in events]
    assert "thinking_delta" not in types
    assert all("compaction_thinking_delta" != t for t in types)


@pytest.mark.asyncio
async def test_preflight_does_not_abort_when_model_window_unknown(tmp_path):
    """Regression: a small request must not abort when the model advertises no
    context window (``effective_limits`` -> ``(None, None)``).

    The preflight sendability gate used ``selected_context_window or window`` and
    treated the resulting ``None`` as unsendable, aborting the very first prompt
    with "the effective window is None".  It must fall back to the resolved
    ``input_budget`` (always a positive cap).
    """
    # Model with no context_window metadata → effective_limits returns (None, None).
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}},
                      model=ModelInfo("openai", "no-window"))
    from tests.test_compaction import _Provider
    provider = _Provider(["ok"])
    agent.providers = {"openai": provider}
    budget = agent._context_budget()
    assert budget.selected_context_window is None
    from one.core.context_budget import effective_limits
    assert effective_limits(agent.model) == (None, None)

    # The first prompt must reach the provider without raising _CompactionInputError.
    await agent.prompt("zrob analize rynkow finansowych")
    # The key assertion: no _CompactionInputError aborted the turn.
    assert provider.calls >= 1
    assert agent.messages[-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_v2_auto_compaction_truncates_when_candidate_is_unsendable(tmp_path, monkeypatch):
    """P5: an ordinary auto compaction must not skip and then overflow.

    Previously only ``survival`` reasons (preflight / context-limit retry) could
    fall through to L5, so an ``auto`` compaction at ~80% skipped with
    ``no_safe_reduction`` and the *next* request failed at ~90% with
    "Request needs N tokens". Truncation is now allowed whenever the candidate
    is genuinely unsendable, regardless of the trigger reason.
    """
    from one.core.compaction.retention import RetentionPlan

    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 2000, "minKeptMessages": 2,
    }}, model=ModelInfo("openai", "small", context_window=9000))
    _seed_agentic_loop(agent, steps=12, tool_chars=200)
    total = len(agent.messages)
    monkeypatch.setattr("one.core.agent_session.plan_retention",
                        lambda *a, **k: RetentionPlan(total - 6, 100, "ok"))

    async def fake_exact(messages=None, **kw):
        if messages and any(isinstance(m, dict) and m.get("customType") == "compaction_summary"
                            for m in messages):
            return 9500
        return 1000
    monkeypatch.setattr(agent, "_exact_request_tokens", fake_exact)

    result = await agent.compact(reason="auto")
    assert result["skipped"] is False, result
    assert result.get("strategy") == "truncate", result
    assert agent.session_manager.get_last_compaction().get("strategy") == "truncate"


@pytest.mark.asyncio
async def test_v2_auto_compaction_still_declines_when_candidate_is_sendable(tmp_path, monkeypatch):
    """P5 guard: hysteresis is preserved for a sendable-but-over-trigger candidate."""
    from one.core.compaction.retention import RetentionPlan

    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 2000, "minKeptMessages": 2,
    }}, model=ModelInfo("openai", "small", context_window=9000))
    _seed_agentic_loop(agent, steps=12, tool_chars=200)
    total = len(agent.messages)
    monkeypatch.setattr("one.core.agent_session.plan_retention",
                        lambda *a, **k: RetentionPlan(total - 6, 100, "ok"))
    async def fake_exact(messages=None, **kw):
        return 1000
    monkeypatch.setattr(agent, "_exact_request_tokens", fake_exact)
    monkeypatch.setattr(agent, "_v2_should_compact", lambda tokens: True)

    result = await agent.compact(reason="auto")
    assert result["skipped"] is True, result
    assert result["skipReason"] == "no_safe_reduction"
    assert agent.session_manager.get_last_compaction() is None


def test_native_tool_definitions_tolerate_a_manager_without_tools(tmp_path):
    """A manager exposing only server_status must not break token estimation.

    Regression: enabling V2 by default made ``_estimate_wire_request_tokens``
    call ``_native_tool_definitions`` on every request, which assumed
    ``_mcp_manager.tools()`` exists. Lightweight managers (diagnostics, test
    doubles) only implement ``server_status``.
    """
    agent = _mk_agent(tmp_path, {"compaction": {"experimentalV2": True}})

    class _StatusOnly:
        def server_status(self):
            return [{"name": "demo", "enabled": True, "running": True, "tools": ["a"]}]

    agent._mcp_manager = _StatusOnly()
    definitions = agent._native_tool_definitions()
    assert isinstance(definitions, list)
    assert agent._estimate_request_tokens() > 0
