# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.providers.base import ChatResult
from one.tools.plan import render_plan


class _Loader:
    def get_system_prompt(self) -> str:
        return "You are a coding agent."


class _RecordingProvider:
    """Fake provider that records every request's messages for assertions."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []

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

        self.requests.append(messages)
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _RecordingNativeProvider:
    supports_native_tools = True

    def __init__(self, responses: list[ChatResult]) -> None:
        self.responses = responses
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []

    async def chat(self, api_key: str, model: str, messages: list[dict[str, Any]], thinking_level: str, **kwargs: Any) -> ChatResult:
        self.requests.append(messages)
        response = self.responses[self.calls]
        self.calls += 1
        return response


def _make_agent(
    tmp_path: Path,
    responses: list[str],
    tools: list[str] | None = None,
    approval_callback=None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(
        session,
        settings,
        registry,
        _Loader(),
        model,
        "medium",
        tools=tools or ["read", "plan", "finish"],
        approval_callback=approval_callback,
    )
    agent.providers = {"openai": _RecordingProvider(responses)}  # type: ignore[assignment]
    return agent


def _plan_entries(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter entries for customType=plan messages."""
    out: list[dict[str, Any]] = []
    for e in entries:
        msg = e.get("message", {})
        if msg.get("customType") == "plan":
            out.append(msg)
    return out


@pytest.mark.parametrize(
    ("plan", "max_chars", "expected"),
    [
        (None, None, ""),
        (None, 10, ""),
        ("abc", None, "abc"),
        ("abc", 3, "abc"),
        ("abcd", 3, "ab…"),
        ("abcd", 1, "…"),
        ("abcd", 0, ""),
        ("abcd", -1, ""),
    ],
)
def test_render_plan_handles_none_and_respects_truncation_bounds(
    plan: str | None, max_chars: int | None, expected: str
):
    assert render_plan(plan, max_chars=max_chars) == expected
    if max_chars is not None and max_chars > 0:
        assert len(render_plan(plan, max_chars=max_chars)) <= max_chars


# ---------------------------------------------------------------------------
# Session-level: plan call sets state, emits events, and the next request carries the plan
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_sets_session_plan_and_dynamic_context(tmp_path: Path):
    """Calling plan sets session._plan, emits plan_update, and the next request carries the plan."""
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"read file","status":"in_progress"},{"step":"edit content","status":"pending"},{"step":"finish","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"missing.txt"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("Plan and finish.")

    # plan_update event emitted with the plan text
    plan_events = [e for e in events if e.get("type") == "plan_update"]
    assert len(plan_events) >= 1
    assert plan_events[0]["plan"] == "[>] read file\n[ ] edit content\n[ ] finish"
    assert plan_events[0]["planItems"][0] == {"step": "read file", "status": "in_progress"}

    # Issue #112: volatile plan/date state is never merged into the system prompt for any
    # adapter.  An adapter without its own request-scoped channel receives it as one
    # trailing turn, so the cached prefix (system prompt plus history) stays byte-stable.
    provider = agent.providers["openai"]  # type: ignore[index]
    assert len(provider.requests) >= 2  # type: ignore[attr-defined]
    second_req = provider.requests[1]  # type: ignore[attr-defined]
    system_text = "".join(str(m.get("content", "")) for m in second_req if m.get("role") == "system")
    assert "# Active Plan" not in system_text
    assert "[>] read file" not in system_text
    assert "# Current Date" not in system_text
    runtime_turn = second_req[-1]
    assert runtime_turn.get("role") == "user"
    runtime_text = str(runtime_turn.get("content", ""))
    assert runtime_text.startswith("<system-reminder>")
    assert "# Active Plan" in runtime_text
    assert "[>] read file" in runtime_text
    assert "# Current Date" in runtime_text
    # Earlier user turns stay untouched: the block is the last turn, never a smuggled one.
    assert not any("<system-reminder>" in str(m.get("content", "")) for m in second_req[:-1] if m.get("role") == "user")


@pytest.mark.asyncio
async def test_plan_finish_clears_plan_and_emits_empty_update(tmp_path: Path):
    """Calling finish after a plan clears session._plan and emits plan_update with empty text."""
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"step one","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"missing.txt"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("Plan and finish.")

    # finish cleared the plan
    assert agent._plan is None

    # last plan_update event has empty plan
    plan_events = [e for e in events if e.get("type") == "plan_update"]
    assert len(plan_events) >= 2
    assert plan_events[-1]["plan"] == ""


# ---------------------------------------------------------------------------
# Persistence: plan message in jsonl, not in provider messages, survives reload
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_persists_as_custom_type_message(tmp_path: Path):
    """After a plan call, the session jsonl contains a customType=plan message;
    self.messages does NOT contain it."""
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"persist me","status":"pending"}]}}',
        ],
        tools=["read", "plan", "finish"],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    # Don't call prompt — just simulate a plan call by calling _run_tool_call directly
    result = await agent._run_tool_call("plan", {"plan": [{"step": "persist me", "status": "pending"}]})
    assert result["ok"] is True

    # The plan message is in the session manager's jsonl entries
    entries = agent.session_manager.get_entries()
    plan_entries = _plan_entries(entries)
    assert len(plan_entries) >= 1
    assert plan_entries[-1]["content"] == [{"step": "persist me", "status": "pending"}]

    # Plan messages are NOT in self.messages
    assert not any(m.get("customType") == "plan" for m in agent.messages)


@pytest.mark.asyncio
async def test_plan_restored_on_session_reload(tmp_path: Path):
    """Creating a new session over the same jsonl restores _plan from the last plan message."""
    # Create agent and set plan directly (no provider needed)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    loader = _Loader()

    agent1 = AgentSession(session, settings, registry, loader, model, "medium", tools=["read", "plan", "finish"])
    await agent1._run_tool_call("plan", {"plan": [{"step": "restored plan", "status": "pending"}]})
    assert agent1._plan == [{"step": "restored plan", "status": "pending"}]

    # Plan messages are not in messages
    assert not any(m.get("customType") == "plan" for m in agent1.messages)

    # Create a new session over the same session_manager
    agent2 = AgentSession(session, settings, registry, loader, model, "medium")
    assert agent2._plan == [{"step": "restored plan", "status": "pending"}]
    # Plan messages still not in the provider message list
    assert not any(m.get("customType") == "plan" for m in agent2.messages)


def test_legacy_string_plan_restores_and_renders_in_context(tmp_path: Path):
    """Old JSONL string plans remain provider-visible without re-persisting them."""
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    session = SessionManager.in_memory(str(tmp_path))
    session.append_message({"role": "user", "customType": "plan", "content": "1. legacy step", "timestamp": 1})

    agent = AgentSession(session, SettingsManager.in_memory(), registry, _Loader(), model, "medium")

    assert agent._plan == "1. legacy step"
    assert "1. legacy step" in agent._dynamic_context_block()
    assert not any(message.get("customType") == "plan" for message in agent.messages)


@pytest.mark.asyncio
async def test_plan_cleared_on_finish_and_restored_as_none(tmp_path: Path):
    """After finish clears the plan, reloading restores _plan as None."""
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    loader = _Loader()

    agent1 = AgentSession(session, settings, registry, loader, model, "medium", tools=["read", "plan", "finish"])
    # Set plan
    await agent1._run_tool_call("plan", {"plan": [{"step": "will be cleared", "status": "pending"}]})
    assert agent1._plan == [{"step": "will be cleared", "status": "pending"}]

    # A non-plan tool step permits finish and clears the plan.
    await agent1._run_tool_call("read", {"path": "missing.txt"})
    await agent1._run_tool_call("finish", {"summary": "done", "goal_success": True})
    assert agent1._plan is None

    # Verify a cleared marker was written
    entries = agent1.session_manager.get_entries()
    plan_entries = _plan_entries(entries)
    assert plan_entries[-1]["content"] == ""

    # Reload - _plan should be None
    agent2 = AgentSession(session, settings, registry, loader, model, "medium")
    assert agent2._plan is None


@pytest.mark.asyncio
async def test_plan_finish_goal_success_false_clears_plan_and_preserves_flag(tmp_path: Path):
    """finish(goal_success=false) is terminal: clears plan, emits empty plan_update,
    and the final assistant message carries goalSuccess=False."""
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"step one","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"missing.txt"}}',
            '{"tool":"finish","args":{"summary":"failed task","goal_success":false}}',
        ],
    )

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent.prompt("Plan and finish (fail).")

    # finish cleared the plan
    assert agent._plan is None

    # last plan_update event has empty plan
    plan_events = [e for e in events if e.get("type") == "plan_update"]
    assert len(plan_events) >= 2
    assert plan_events[-1]["plan"] == ""

    # Final assistant message contains goalSuccess=false
    assistant_events = [e for e in events if e.get("type") == "message_end"]
    assert len(assistant_events) >= 1
    # The last assistant message is the finish summary
    last_assistant = assistant_events[-1].get("message", {})
    assert last_assistant.get("goalSuccess") is False


@pytest.mark.asyncio
async def test_plan_finish_goal_success_false_restored_none(tmp_path: Path):
    """After finish(goal_success=false) clears the plan, reloading restores _plan as None."""
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 6, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    loader = _Loader()

    agent1 = AgentSession(session, settings, registry, loader, model, "medium", tools=["read", "plan", "finish"])
    await agent1._run_tool_call("plan", {"plan": [{"step": "will be cleared", "status": "pending"}]})
    assert agent1._plan == [{"step": "will be cleared", "status": "pending"}]

    await agent1._run_tool_call("read", {"path": "missing.txt"})
    await agent1._run_tool_call("finish", {"summary": "failed", "goal_success": False})
    assert agent1._plan is None

    # Verify a cleared marker was written
    entries = agent1.session_manager.get_entries()
    plan_entries = _plan_entries(entries)
    assert plan_entries[-1]["content"] == ""

    # Reload - _plan should be None
    agent2 = AgentSession(session, settings, registry, loader, model, "medium")
    assert agent2._plan is None


# ---------------------------------------------------------------------------
# Completion guard: planning alone is not a completed task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_then_finish_is_rejected_and_session_continues(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"inspect file","status":"pending"}]}}',
            '{"tool":"finish","args":{"summary":"premature","goal_success":true}}',
            '{"tool":"read","args":{"path":"input.txt"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("Make a plan and complete it.")

    rejected = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "finish" and not e.get("ok")]
    assert len(rejected) == 1
    assert rejected[0]["result"]["error"] == "The plan was just created. Execute and verify a planned step before finishing."
    assert agent.providers["openai"].calls == 4  # type: ignore[index,union-attr]
    assert agent._plan is None


@pytest.mark.asyncio
async def test_plan_then_read_then_finish_is_allowed(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"inspect file","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"input.txt"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )

    await agent.prompt("Make a plan, inspect, and complete it.")

    assert agent.providers["openai"].calls == 3  # type: ignore[index,union-attr]
    assert agent._plan is None


@pytest.mark.asyncio
async def test_completed_plan_update_after_action_does_not_rearm_finish_guard(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"input.txt"}}',
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"completed"}]}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("Plan, inspect, mark complete, and finish.")

    assert agent.providers["openai"].calls == 4  # type: ignore[index,union-attr]
    assert not [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "finish" and not e.get("ok")]
    assert agent._plan is None
    assert _plan_entries(agent.session_manager.get_entries())[-1]["content"] == ""


@pytest.mark.asyncio
async def test_multiple_plan_updates_after_action_never_rearm_finish_guard(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"pending"}]}}',
            '{"tool":"read","args":{"path":"input.txt"}}',
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"in_progress"}]}}',
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"completed"}]}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("Plan, inspect, update twice, and finish.")

    assert agent.providers["openai"].calls == 5  # type: ignore[index,union-attr]
    assert not [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "finish" and not e.get("ok")]
    assert agent._plan is None


@pytest.mark.asyncio
async def test_completed_plan_update_before_action_keeps_finish_guard(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(
        tmp_path,
        [
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"pending"}]}}',
            '{"tool":"plan","args":{"plan":[{"step":"inspect","status":"completed"}]}}',
            '{"tool":"finish","args":{"summary":"premature","goal_success":true}}',
            '{"tool":"finish","args":{"summary":"still premature","goal_success":true}}',
            '{"tool":"read","args":{"path":"input.txt"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("Plan, update it, then finish only after inspection.")

    rejected = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "finish" and not e.get("ok")]
    assert len(rejected) == 2
    assert agent.providers["openai"].calls == 6  # type: ignore[index,union-attr]
    requests = agent.providers["openai"].requests  # type: ignore[index,union-attr]
    # The plan is still visible to the model - as the trailing request turn, not inside the
    # cached system prefix (issue #112).
    assert "# Active Plan" in str(requests[3][-1].get("content", ""))
    assert agent._plan is None


@pytest.mark.asyncio
async def test_invalid_plan_update_preserves_existing_guard_state(tmp_path: Path):
    agent = _make_agent(tmp_path, [])
    original = [{"step": "inspect", "status": "pending"}]
    await agent._run_tool_call("plan", {"plan": original})

    invalid = await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "invalid"}]})
    assert invalid["ok"] is False
    assert "plan[0].status" in invalid["error"]
    assert agent._plan == original
    assert agent._plan_just_created is True

    await agent._run_tool_call("read", {"path": "missing.txt"})
    assert agent._plan_just_created is False
    invalid = await agent._run_tool_call("plan", {"plan": [{"step": "inspect", "status": "invalid"}]})
    assert invalid["ok"] is False
    assert "plan[0].status" in invalid["error"]
    assert agent._plan == original
    assert agent._plan_just_created is False


@pytest.mark.asyncio
async def test_native_completed_plan_update_after_action_allows_finish(tmp_path: Path):
    (tmp_path / "input.txt").write_text("observed\n", encoding="utf-8")
    agent = _make_agent(tmp_path, [], tools=["read", "plan", "finish"])
    provider = _RecordingNativeProvider([
        ChatResult(text="", raw={}, usage={}, had_native_tool_call=True, native_tool_calls=[
            {"id": "plan-create", "name": "plan", "arguments": {"plan": [{"step": "inspect", "status": "pending"}]}},
        ]),
        ChatResult(text="", raw={}, usage={}, had_native_tool_call=True, native_tool_calls=[
            {"id": "read", "name": "read", "arguments": {"path": "input.txt"}},
        ]),
        ChatResult(text="", raw={}, usage={}, had_native_tool_call=True, native_tool_calls=[
            {"id": "plan-complete", "name": "plan", "arguments": {"plan": [{"step": "inspect", "status": "completed"}]}},
        ]),
        ChatResult(text="", raw={}, usage={}, had_native_tool_call=True, native_tool_calls=[
            {"id": "finish", "name": "finish", "arguments": {"summary": "done", "goal_success": True}},
        ]),
    ])
    agent.providers = {"openai": provider}  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("Plan, inspect, update, and finish.")

    assert provider.calls == 4
    assert not [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "finish" and not e.get("ok")]
    assert agent._plan is None


@pytest.mark.asyncio
async def test_finish_without_plan_is_allowed(tmp_path: Path):
    agent = _make_agent(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true}}'])

    await agent.prompt("Complete this.")

    assert agent.providers["openai"].calls == 1  # type: ignore[index,union-attr]


# ---------------------------------------------------------------------------
# Issue #112 review: a plan marker is durable state, never a provider turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plan_markers_never_flatten_into_provider_turns(tmp_path: Path) -> None:
    """Raw-branch reloads must not turn a plan marker into an empty `user` turn.

    The raw branch is what the model-switch, native-compaction retry and v2 fallback
    paths assign to `self.messages`, and what `_raw_provider_request()` flattens. The
    live plan/date state travels as the request-scoped block, so the persisted marker
    must never appear in the flattened history - not as a turn, not as empty content.
    """
    agent = _make_agent(tmp_path, ["unused"])

    await agent._run_tool_call("plan", {"plan": [{"step": "read file", "status": "in_progress"}]})
    await agent._run_tool_call("read", {"path": "missing.txt"})
    assert agent._plan is not None

    def raw_messages() -> list[dict[str, Any]]:
        return agent.session_manager.build_session_context(raw_messages=True)["messages"]

    def empty_user_turns(request: list[dict[str, Any]]) -> int:
        return sum(1 for m in request if m.get("role") == "user" and not str(m.get("content", "")).strip())

    markers = [m for m in raw_messages() if m.get("customType") == "plan"]
    assert len(markers) == 1 and isinstance(markers[0].get("content"), list)

    # Ordinary view after a raw-branch reassignment (model switch / compaction fallback).
    agent.messages = raw_messages()
    view = agent._flatten_messages_for_provider()
    assert empty_user_turns(view) == 0
    assert not any(m.get("customType") == "plan" for m in view)
    # The plan is still delivered to the model, as the request-scoped block.
    assert "[>] read file" in str(view[-1].get("content", ""))

    # Canonical request shape used by native compaction.
    raw_request = agent._raw_provider_request(raw_messages())
    assert empty_user_turns(raw_request) == 0
    assert "[>] read file" in str(raw_request[-1].get("content", ""))

    # After `finish` both the active and the cleared marker are persisted.
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})
    assert agent._plan is None
    markers = [m for m in raw_messages() if m.get("customType") == "plan"]
    assert len(markers) == 2 and not markers[-1].get("content")

    agent.messages = raw_messages()
    assert empty_user_turns(agent._flatten_messages_for_provider()) == 0
    assert empty_user_turns(agent._raw_provider_request(raw_messages())) == 0
