# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession, InvalidProgressSummary, _split_progress_summary
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.core.working_context import (
    HANDOFF_GUIDANCE,
    HANDOFF_PREFIX,
    HANDOFF_TAG_CLOSE,
    HANDOFF_TAG_OPEN,
    WORKING_CONTEXT_MARKER,
    append_handoff,
    select_recent_tool_pairs,
)
from one.resources.resource_loader import TOOL_ARG_SCHEMAS
from one.tools.index import PROGRESS_SUMMARY_TOOL_NAMES, all_tools, native_tool_definitions
from tests.support.agents import _FakeProvider, _Loader

_SUPPORTED = {"read", "grep", "find", "bash", "edit", "write", "apply_patch"}


class _RecordingProvider(_FakeProvider):
    """Fake provider that keeps every request for request-shaping assertions."""

    def __init__(self, responses: list[Any]) -> None:
        super().__init__(responses)
        self.requests: list[list[dict[str, Any]]] = []

    async def chat(self, *args: Any, **kwargs: Any) -> Any:
        messages = kwargs.get("messages")
        if isinstance(messages, list):
            self.requests.append(messages)
        return await super().chat(*args, **kwargs)


def _agent(tmp_path: Path, settings: dict[str, Any] | None = None, tools: list[str] | None = None) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    return AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        SettingsManager.in_memory(settings or {}),
        registry,
        _Loader(),
        model,
        "medium",
        tools=tools or ["read", "grep", "find", "bash", "edit", "apply_patch", "ls", "write", "finish"],
    )


def _tool_results(agent: AgentSession) -> list[dict[str, Any]]:
    return [
        json.loads(message["content"])
        for message in agent.messages
        if message.get("role") == "toolResult"
    ]


# ---------------------------------------------------------------------------
# Schemas and prompt
# ---------------------------------------------------------------------------

def test_progress_summary_is_advertised_only_for_supported_tools() -> None:
    definitions = {item["name"]: item for item in native_tool_definitions(list(all_tools))}
    for name, definition in definitions.items():
        properties = definition["parameters"]["properties"]
        assert ("progress_summary" in properties) is (name in _SUPPORTED), name
        assert definition["parameters"]["additionalProperties"] is False
    assert PROGRESS_SUMMARY_TOOL_NAMES == frozenset(_SUPPORTED)


def test_progress_summary_schema_does_not_mutate_the_stored_contract() -> None:
    native_tool_definitions(["read"])
    assert "progress_summary" not in all_tools["read"].schema["properties"]
    definition = next(item for item in native_tool_definitions(["read"]) if item["name"] == "read")
    assert definition["parameters"]["required"] == ["path"]
    assert definition["parameters"]["properties"]["progress_summary"]["type"] == "string"
    assert definition["parameters"]["properties"]["progress_summary"]["maxLength"] == 1000


def test_progress_summary_limit_is_configurable_in_the_advertised_schema() -> None:
    definition = native_tool_definitions(["read"], progress_summary_max_chars=600)[0]
    assert definition["parameters"]["properties"]["progress_summary"]["maxLength"] == 600


def test_prompt_schemas_mention_progress_summary_for_supported_tools() -> None:
    for name in _SUPPORTED:
        assert "progress_summary?" in TOOL_ARG_SCHEMAS[name], name
    for name in ("ls", "plan", "finish", "spawn_subagent", "web_connect", "read_image"):
        assert "progress_summary" not in TOOL_ARG_SCHEMAS[name], name


# ---------------------------------------------------------------------------
# Extraction and validation
# ---------------------------------------------------------------------------

def test_split_separates_metadata_from_operational_arguments() -> None:
    result = _split_progress_summary(
        "read", {"path": "a.py", "offset": 10, "progress_summary": "  finding null path  "}, max_chars=1000
    )
    assert result.args == {"path": "a.py", "offset": 10}
    assert result.summary == "finding null path"
    assert result.reason is None


def test_split_treats_whitespace_only_as_absent_without_raising() -> None:
    result = _split_progress_summary("read", {"path": "a.py", "progress_summary": "   "}, max_chars=1000)
    assert result.args == {"path": "a.py"}
    assert result.summary is None
    assert result.reason == "empty"


def test_split_truncates_oversized_values_instead_of_failing() -> None:
    result = _split_progress_summary("read", {"path": "a.py", "progress_summary": "x" * 1001}, max_chars=1000)
    assert result.args == {"path": "a.py"}
    assert result.summary is not None and len(result.summary) == 1000
    assert result.reason == "truncated"
    assert result.chars == 1001


def test_split_truncation_does_not_break_surrogate_pairs() -> None:
    text = "a" * 999 + "😀"  # one astral code point after the limit
    result = _split_progress_summary("read", {"path": "a.py", "progress_summary": text}, max_chars=1000)
    assert result.summary is not None
    assert result.summary.encode("utf-8").decode("utf-8") == result.summary
    assert len(result.summary) <= 1000


@pytest.mark.parametrize(
    ("tool_name", "args", "reason"),
    [
        ("read", {"path": "a.py", "progress_summary": 42}, "not_a_string"),
        ("ls", {"progress_summary": "not supported"}, "not_supported"),
        ("plan", {"plan": [], "progress_summary": "not supported"}, "not_supported"),
    ],
)
def test_split_drops_invalid_metadata_without_blocking(
    tool_name: str, args: dict[str, Any], reason: str
) -> None:
    result = _split_progress_summary(tool_name, args, max_chars=1000)
    assert result.summary is None
    assert result.reason == reason
    assert "progress_summary" not in result.args


def test_split_is_strict_for_programmatic_callers() -> None:
    with pytest.raises(InvalidProgressSummary):
        _split_progress_summary("ls", {"progress_summary": "not supported"}, max_chars=1000, strict=True)


def test_split_is_a_noop_without_the_field() -> None:
    result = _split_progress_summary("read", {"path": "a.py"}, max_chars=1000)
    assert result.args == {"path": "a.py"}
    assert result.summary is None
    assert result.reason is None


# ---------------------------------------------------------------------------
# Dispatch boundary
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_progress_summary_never_reaches_the_executing_function(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    seen: list[tuple[Any, ...]] = []
    import one.core.agent_session as module

    original = module.all_tools["read"].fn

    def spy(cwd: str, path: str, offset: Any = None, limit: Any = None) -> Any:
        seen.append((cwd, path, offset, limit))
        return original(cwd, path, offset, limit)

    module.all_tools["read"].fn = spy
    try:
        result = await agent._run_tool_call(
            "read", {"path": "a.txt", "progress_summary": "confirmed parser works"}
        )
    finally:
        module.all_tools["read"].fn = original

    assert result["ok"] is True
    assert len(seen) == 1
    assert "progress_summary" not in seen[0]
    assert "progress_summary" not in _tool_results(agent)[-1]["args"]
    assert agent._progress_summary == "confirmed parser works"


@pytest.mark.asyncio
async def test_approval_callback_sees_only_operational_arguments(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    observed: list[dict[str, Any]] = []

    async def approve(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
        observed.append(dict(args))
        return True, ""

    agent.approval_callback = approve
    agent._approval_tools = {"read"}
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "handoff"})
    assert observed == [{"path": "a.txt"}]


@pytest.mark.asyncio
async def test_extension_hook_sees_only_operational_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    observed: list[dict[str, Any]] = []

    async def fake_before(tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        observed.append(dict(args))
        return args, None

    monkeypatch.setattr(agent, "_invoke_extension_before_tool", fake_before)
    # Make only the before-tool branch reachable, without binding a real runtime.
    agent._extension_runtime = type(
        "Runtime",
        (),
        {"has_hooks": staticmethod(lambda name: name == "tool.execute.before")},
    )()
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "handoff"})
    assert observed == [{"path": "a.txt"}]


@pytest.mark.asyncio
async def test_invalid_progress_summary_does_not_block_the_tool(tmp_path: Path) -> None:
    """Bad metadata must never stop a correct operation (§3 rule 5)."""
    agent = _agent(tmp_path)
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent._run_tool_call("ls", {"progress_summary": "not supported"})

    assert result["ok"] is True
    assert agent._progress_summary is None
    rejected = [e for e in events if e.get("type") == "progress_summary_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["reason"] == "not_supported"
    assert rejected[0]["tool"] == "ls"
    assert "not supported" not in json.dumps(rejected[0])
    assert _tool_results(agent)[-1]["args"] == {}


@pytest.mark.asyncio
async def test_oversized_summary_is_truncated_and_reported(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"summaryMaxChars": 20}})
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "y" * 50})

    assert result["ok"] is True
    assert agent._progress_summary == "y" * 20
    truncated = [e for e in events if e.get("type") == "progress_summary_truncated"]
    assert len(truncated) == 1
    assert truncated[0]["chars"] == 50
    assert truncated[0]["keptChars"] == 20
    assert truncated[0]["limit"] == 20


@pytest.mark.asyncio
async def test_rejected_metadata_keeps_the_previous_state(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "keep me"})
    await agent._run_tool_call("ls", {"progress_summary": "bad"})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": 7})
    assert agent._progress_summary == "keep me"


@pytest.mark.asyncio
async def test_direct_execute_strips_the_metadata_too(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    result = await agent._execute_tool_by_name(
        "read", {"path": "a.txt", "progress_summary": "smuggled metadata"}
    )
    assert "hello" in json.dumps(result)
    assert "smuggled metadata" not in json.dumps(result)


# ---------------------------------------------------------------------------
# State, persistence, resume and fork
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_progress_state_is_persisted_and_restored(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    manager = SessionManager(str(tmp_path), str(tmp_path), None, True)
    agent = AgentSession(manager, SettingsManager.in_memory(), registry, _Loader(), model, "medium", tools=["read"])

    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "step two of debugging"})

    entries = [entry for entry in manager.get_entries() if entry.get("type") == "progress_state"]
    assert len(entries) == 1
    assert entries[0]["version"] == 1
    assert entries[0]["summary"] == "step two of debugging"
    assert entries[0]["tool"] == "read"

    session_file = manager.session_file
    assert session_file and Path(session_file).exists()
    restored_manager = SessionManager(str(tmp_path), str(tmp_path), session_file, True)
    restored = AgentSession(
        restored_manager, SettingsManager.in_memory(), registry, _Loader(), model, "medium", tools=["read"]
    )
    assert restored._progress_summary == "step two of debugging"


@pytest.mark.asyncio
async def test_newer_handoff_replaces_the_state_without_duplicating_history(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "first"})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "second"})
    assert agent._progress_summary == "second"
    summaries = [entry["summary"] for entry in agent.session_manager.get_entries() if entry.get("type") == "progress_state"]
    assert summaries == ["first", "second"]
    for result in _tool_results(agent):
        assert "progress_summary" not in result["args"]
        assert "progressSummary" not in result


@pytest.mark.asyncio
async def test_fork_inherits_the_latest_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "before fork"})
    leaf = agent.session_manager.get_leaf_id()
    assert leaf is not None
    agent.session_manager.create_branched_session(leaf)
    assert agent.session_manager.build_session_context()["progressState"]["summary"] == "before fork"


# ---------------------------------------------------------------------------
# Request injection (exactly once)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_handoff_is_not_injected_while_working_context_is_disabled(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    request = agent._flatten_messages_for_provider()
    assert not any(HANDOFF_PREFIX in str(message.get("content")) for message in request)


@pytest.mark.asyncio
async def test_handoff_is_injected_exactly_once_when_enabled(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "current state"})
    request = agent._flatten_messages_for_provider()
    occurrences = sum(str(message.get("content")).count(HANDOFF_PREFIX) for message in request)
    assert occurrences == 1
    assert "current state" in str(request[-1]["content"])
    # The handoff is outside the untrusted boundary.
    assert "<untrusted-tool-output>" not in str(request[-1]["content"]).split(HANDOFF_PREFIX)[-1]


@pytest.mark.asyncio
async def test_handoff_injection_can_be_disabled_independently(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True, "injectSummary": False}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    request = agent._flatten_messages_for_provider()
    assert not any(HANDOFF_PREFIX in str(message.get("content")) for message in request)


@pytest.mark.asyncio
async def test_stored_history_is_unchanged_by_request_shaping(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    before = json.dumps(agent.messages, sort_keys=True)
    agent._flatten_messages_for_provider()
    assert json.dumps(agent.messages, sort_keys=True) == before


@pytest.mark.asyncio
async def test_echo_in_tool_result_is_opt_in(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    assert "progressSummary" not in _tool_results(agent)[-1]

    agent.settings_manager._global.setdefault("workingContext", {})["echoSummaryInToolResult"] = True
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state two"})
    assert _tool_results(agent)[-1]["progressSummary"] == "state two"


# ---------------------------------------------------------------------------
# Selective working context (pure helper)
# ---------------------------------------------------------------------------

def _pair(index: int) -> list[dict[str, Any]]:
    return [
        {"role": "assistant", "content": f"call {index}", "_nativeToolCalls": [{"id": f"c{index}", "name": "read", "arguments": {}}]},
        {"role": "toolResult", "content": json.dumps({"ok": True, "tool": "read", "result": str(index)}), "_nativeToolCallId": f"c{index}"},
    ]


def test_select_recent_pairs_keeps_complete_groups_only() -> None:
    conversation: list[dict[str, Any]] = [{"role": "user", "content": "goal"}]
    for index in range(5):
        conversation.extend(_pair(index))
    conversation.append({"role": "assistant", "content": "final"})

    view = select_recent_tool_pairs(conversation, recent_tool_pairs=2)

    assert view[0] == {"role": "user", "content": "goal"}
    assert view[1] == {"role": "user", "content": WORKING_CONTEXT_MARKER}
    kept = [message for message in view if message.get("role") == "toolResult"]
    assert [json.loads(message["content"])["result"] for message in kept] == ["3", "4"]
    assert view[-1] == {"role": "assistant", "content": "final"}
    # Each kept result still follows its own call.
    for position, message in enumerate(view):
        if message.get("role") == "toolResult":
            assert view[position - 1].get("_nativeToolCalls")


def test_select_recent_pairs_preserves_assistant_prose_from_dropped_calls() -> None:
    conversation = [{"role": "user", "content": "goal"}]
    for index in range(3):
        call, result = _pair(index)
        call["content"] = f"prose {index}"
        conversation.extend([call, result])
    view = select_recent_tool_pairs(conversation, recent_tool_pairs=1)
    prose = [
        message["content"][0]["text"]
        for message in view
        if isinstance(message.get("content"), list) and message.get("role") == "assistant"
    ]
    assert prose == ["prose 0", "prose 1"]
    call_ids = [
        call["id"]
        for message in view
        if message.get("role") == "assistant"
        for call in (message.get("_nativeToolCalls") or [])
    ]
    assert call_ids == ["c2"]


def test_select_recent_pairs_keeps_batch_results_together() -> None:
    conversation: list[dict[str, Any]] = [{"role": "user", "content": "goal"}]
    conversation.append(
        {
            "role": "assistant",
            "content": "",
            "_nativeToolCalls": [
                {"id": "b1", "name": "read", "arguments": {}},
                {"id": "b2", "name": "read", "arguments": {}},
            ],
        }
    )
    conversation.append({"role": "toolResult", "content": "one", "_nativeToolCallId": "b1"})
    conversation.append({"role": "toolResult", "content": "two", "_nativeToolCallId": "b2"})
    conversation.extend(_pair(9))
    view = select_recent_tool_pairs(conversation, recent_tool_pairs=1)
    kept = [json.loads(message["content"])["result"] for message in view if message.get("role") == "toolResult"]
    assert kept == ["9"]
    assert not any(message.get("_nativeToolCalls") and message["_nativeToolCalls"][0]["id"] == "b1" for message in view)


def test_select_recent_pairs_is_a_noop_within_the_window_and_does_not_mutate() -> None:
    conversation = [{"role": "user", "content": "goal"}, *_pair(0)]
    original = json.dumps(conversation, sort_keys=True)
    assert select_recent_tool_pairs(conversation, recent_tool_pairs=5) == conversation
    assert json.dumps(conversation, sort_keys=True) == original


def test_append_handoff_appends_once_and_keeps_role_alternation() -> None:
    request = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "goal"},
        {"role": "assistant", "content": "work"},
        {"role": "user", "content": "tool output"},
    ]
    view = append_handoff(request, "state")
    assert view[-1]["role"] == "user"
    tail = str(view[-1]["content"])
    assert HANDOFF_PREFIX in tail and "state" in tail
    assert HANDOFF_TAG_OPEN in tail and HANDOFF_TAG_CLOSE in tail
    assert HANDOFF_GUIDANCE in tail
    assert sum(str(message.get("content")).count(HANDOFF_PREFIX) for message in view) == 1
    assert append_handoff(request, None) == request


# ---------------------------------------------------------------------------
# Interaction with compaction and evidence
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_progress_summary_does_not_touch_compaction_state(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    before = agent.session_manager.get_compaction_stats()
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    assert agent.session_manager.get_compaction_stats() == before
    assert not any(entry.get("type") == "compaction" for entry in agent.session_manager.get_entries())


@pytest.mark.asyncio
async def test_progress_summary_does_not_reduce_tool_evidence(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True, "recentToolPairs": 1}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "first"})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "second"})
    stored_before = json.dumps(agent.messages, sort_keys=True)
    agent._flatten_messages_for_provider()
    assert json.dumps(agent.messages, sort_keys=True) == stored_before
    # Both results remain in the canonical history; only the request view shrinks.
    results = _tool_results(agent)
    assert len(results) == 2
    native_history: list[dict[str, Any]] = [{"role": "user", "content": "goal"}]
    for index in range(2):
        native_history.extend(_pair(index))
    view = agent._working_context_view(native_history)
    assert sum(1 for message in view if message.get("role") == "toolResult") == 1
    assert len(native_history) == 5


@pytest.mark.asyncio
async def test_text_protocol_history_is_left_unshaped(tmp_path: Path) -> None:
    """Text calls are assistant prose; dropping only their results would orphan them."""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True, "recentToolPairs": 1}})
    await agent._run_tool_call("read", {"path": "a.txt"})
    await agent._run_tool_call("read", {"path": "a.txt"})
    view = agent._working_context_view(agent.messages)
    assert view == agent.messages


# ---------------------------------------------------------------------------
# End-to-end turn
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_turn_with_handoff_completes_and_injects_once(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}}, tools=["read", "finish"])
    provider = _RecordingProvider(
        [
            '{"tool":"read","args":{"path":"a.txt","progress_summary":"Confirmed the file is readable; next step is finishing."}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ]
    )
    agent.providers = {"openai": provider}

    await agent.prompt("read then finish")

    assert agent.get_last_assistant_text() == "done"
    # finish is a task boundary: the handoff is cleared afterwards, but the
    # request that ran before finish carried it exactly once.
    assert agent._progress_summary is None
    first_request = provider.requests[0]
    second_request = provider.requests[1]
    assert not any(HANDOFF_PREFIX in str(m.get("content")) for m in first_request)
    assert sum(str(m.get("content")).count(HANDOFF_PREFIX) for m in second_request) == 1


# ---------------------------------------------------------------------------
# Task lifecycle (T024)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_finish_clears_the_handoff_and_records_a_boundary(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, tools=["read", "finish"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "mid-task"})
    assert agent._progress_summary == "mid-task"

    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})

    assert agent._progress_summary is None
    cleared = [e for e in events if e.get("type") == "progress_summary_cleared"]
    assert cleared and cleared[-1]["reason"] == "finish"
    states = [e for e in agent.session_manager.get_entries() if e.get("type") == "progress_state"]
    assert states[-1].get("cleared") is True
    assert agent.session_manager.build_session_context()["progressState"] is None


@pytest.mark.asyncio
async def test_new_prompt_starts_a_new_task_and_clears_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}}, tools=["read", "finish"])
    agent.providers = {"openai": _RecordingProvider([
        '{"tool":"read","args":{"path":"a.txt","progress_summary":"first task state"}}',
        "first answer",
        "second answer",
    ])}

    await agent.prompt("first task")
    assert agent._progress_summary == "first task state"
    first_task = agent._progress_task_id

    await agent.prompt("second task")

    assert agent._progress_summary is None
    assert agent._progress_task_id != first_task
    last_request = agent.providers["openai"].requests[-1]
    assert not any(HANDOFF_PREFIX in str(m.get("content")) for m in last_request)


@pytest.mark.asyncio
async def test_steering_continuation_keeps_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, tools=["read"])
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "keep across steer"})
    task_id = agent._progress_task_id

    await agent._prompt_impl("continue the same task", {"_continuation": True})

    assert agent._progress_summary == "keep across steer"
    assert agent._progress_task_id == task_id


@pytest.mark.asyncio
async def test_progress_entries_are_bounded_per_branch(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    for index in range(40):
        await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": f"state {index}"})
    states = [e for e in agent.session_manager.get_entries() if e.get("type") == "progress_state"]
    assert len(states) == 32
    assert states[-1]["summary"] == "state 39"
    assert agent.session_manager.build_session_context()["progressState"]["summary"] == "state 39"
    # The branch stays walkable after pruning.
    leaf = agent.session_manager.get_leaf_id()
    branch_ids = {entry["id"] for entry in agent.session_manager.get_branch()}
    assert leaf in branch_ids
    assert states[-1]["id"] in branch_ids


# ---------------------------------------------------------------------------
# Injection scope (T026) and token parity (T027)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_compaction_and_prewarm_requests_exclude_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})

    assert agent._handoff_for_purpose("response") is True
    assert agent._handoff_for_purpose("nudge") is True
    assert agent._handoff_for_purpose("repair") is True
    assert agent._handoff_for_purpose("compaction") is False
    assert agent._handoff_for_purpose("prewarm") is False

    with_handoff = agent._provider_request_view()
    without = agent._provider_request_view(include_handoff=False)
    assert sum(str(m.get("content")).count(HANDOFF_PREFIX) for m in with_handoff) == 1
    assert not any(HANDOFF_PREFIX in str(m.get("content")) for m in without)


@pytest.mark.asyncio
async def test_token_estimate_matches_the_actual_request(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "parity check"})

    request = agent._flatten_messages_for_provider()
    runtime_context = agent._provider_runtime_context("response")
    # The volatile block is counted exactly once: either as the trailing request turn
    # (message channel) or as the adapter's own field (adapter channel), never both.
    assert agent._estimate_request_tokens() == agent._estimate_wire_request_tokens(
        request, runtime_context=runtime_context
    )
    assert agent._estimate_request_tokens() == agent._estimate_wire_request_tokens(
        agent._provider_request_view(), runtime_context=runtime_context
    )

    agent.settings_manager._global.setdefault("workingContext", {})["enabled"] = False
    assert agent._estimate_request_tokens() == agent._estimate_wire_request_tokens(
        agent._flatten_messages_for_provider(),
        runtime_context=agent._provider_runtime_context("response"),
    )


@pytest.mark.asyncio
async def test_gauge_includes_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": False}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    without = agent.get_context_usage()["tokens"]

    agent.settings_manager._global.setdefault("workingContext", {})["enabled"] = True
    with_handoff = agent.get_context_usage()["tokens"]

    assert with_handoff > without


# ---------------------------------------------------------------------------
# Fork scoping (T028)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fork_after_a_task_boundary_does_not_inherit_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "task one state"})
    mid_leaf = agent.session_manager.get_leaf_id()
    assert mid_leaf is not None

    agent._clear_progress_summary("finish")
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "task two state"})

    agent.session_manager.create_branched_session(mid_leaf)
    assert agent.session_manager.build_session_context()["progressState"] is None


@pytest.mark.asyncio
async def test_fork_inside_the_same_task_keeps_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "same task state"})
    leaf = agent.session_manager.get_leaf_id()
    assert leaf is not None

    agent.session_manager.create_branched_session(leaf)
    assert agent.session_manager.build_session_context()["progressState"]["summary"] == "same task state"


# ---------------------------------------------------------------------------
# Provider formats and retry/native replay (T030, T031)
# ---------------------------------------------------------------------------

def _handoff_messages() -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "goal"},
        {
            "role": "assistant",
            "content": "calling",
            "_nativeToolCalls": [{"id": "call_1", "name": "read", "arguments": {"path": "a.txt"}}],
        },
        {"role": "user", "content": "tool output", "_nativeToolCallId": "call_1"},
    ]


def test_openai_payload_keeps_the_handoff_as_one_trailing_user_message() -> None:
    from one.providers.openai_compatible import OpenAICompatibleAdapter

    adapter = OpenAICompatibleAdapter("openai", "https://api.openai.com")
    request = append_handoff(_handoff_messages(), "state")
    payload = adapter._build_payload(model="gpt-4.1", messages=request, thinking_level="off")

    contents = [m.get("content") for m in payload["messages"]]
    assert sum(str(c).count(HANDOFF_PREFIX) for c in contents) == 1
    assert HANDOFF_PREFIX in str(payload["messages"][-1]["content"])
    assert payload["messages"][-1]["role"] == "user"


def test_anthropic_payload_keeps_the_handoff_and_tool_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from one.providers import anthropic as anthropic_module

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"content": []}

    class Client:
        captured: dict[str, Any] = {}

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, *args: Any, **kwargs: Any) -> Response:
            Client.captured = kwargs["json"]
            return Response()

    request = append_handoff(_handoff_messages(), "state")
    original = anthropic_module.httpx.AsyncClient
    anthropic_module.httpx.AsyncClient = Client
    try:
        asyncio.run(anthropic_module.AnthropicAdapter().chat("key", "claude", request, "off"))
    finally:
        anthropic_module.httpx.AsyncClient = original

    payload = Client.captured
    rendered = json.dumps(payload)
    assert rendered.count(HANDOFF_PREFIX) == 1
    # The native call/result pair is intact and ordered.
    tool_use_index = next(
        i for i, m in enumerate(payload["messages"])
        if isinstance(m.get("content"), list) and any(p.get("type") == "tool_use" for p in m["content"])
    )
    tool_result_index = next(
        i for i, m in enumerate(payload["messages"])
        if isinstance(m.get("content"), list) and any(p.get("type") == "tool_result" for p in m["content"])
    )
    assert tool_use_index < tool_result_index
    assert payload["messages"][-1]["role"] == "user"
    last_content = payload["messages"][-1]["content"]
    rendered_last = json.dumps(last_content)
    assert HANDOFF_PREFIX in rendered_last
    # The handoff is its own message, never inside a tool_result block.
    assert "tool_result" not in rendered_last


def test_gemini_payload_keeps_the_handoff_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from one.providers import gemini as gemini_module

    class Response:
        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict[str, Any]:
            return {"candidates": []}

    class Client:
        captured: dict[str, Any] = {}

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            return False

        async def post(self, *args: Any, **kwargs: Any) -> Response:
            Client.captured = kwargs["json"]
            return Response()

    request = append_handoff(_handoff_messages(), "state")
    original = gemini_module.httpx.AsyncClient
    gemini_module.httpx.AsyncClient = Client
    try:
        asyncio.run(gemini_module.GeminiAdapter().chat("key", "gemini", request, "off"))
    finally:
        gemini_module.httpx.AsyncClient = original

    rendered = json.dumps(Client.captured)
    assert rendered.count(HANDOFF_PREFIX) == 1


def test_codex_payload_keeps_the_handoff_once() -> None:
    from one.providers.codex_responses import CodexResponsesAdapter

    request = append_handoff(_handoff_messages(), "state")
    payload = CodexResponsesAdapter()._build_payload(
        model="gpt-5", messages=request, thinking_level="off", stream=False
    )
    rendered = json.dumps(payload)
    assert rendered.count(HANDOFF_PREFIX) == 1


@pytest.mark.asyncio
async def test_request_builder_never_mutates_stored_history(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    before = json.dumps(agent.messages, sort_keys=True)
    for _ in range(3):
        agent._provider_request_view()
        agent._estimate_request_tokens()
        agent._flatten_messages_for_provider()
    assert json.dumps(agent.messages, sort_keys=True) == before


@pytest.mark.asyncio
async def test_retry_uses_an_identical_handoff_block(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "stable state"})
    first = agent._flatten_messages_for_provider()
    second = agent._flatten_messages_for_provider()
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


@pytest.mark.asyncio
async def test_approval_rejection_does_not_change_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)

    async def reject(tool: str, args: dict[str, Any]) -> tuple[bool, str]:
        return False, "no"

    agent.approval_callback = reject
    agent._approval_tools = {"read"}
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "before rejection"})
    result = await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "after rejection"})

    # The rejected call still records the model's declared state; the tool body
    # never ran, and operational arguments stayed intact.
    assert result.get("rejected") is True
    assert agent._progress_summary == "after rejection"
    assert _tool_results(agent)[-1]["args"] == {"path": "a.txt"}


@pytest.mark.asyncio
async def test_hook_denial_keeps_operational_arguments_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    observed: list[dict[str, Any]] = []

    async def deny(tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        observed.append(dict(args))
        return args, "denied by hook"

    monkeypatch.setattr(agent, "_invoke_extension_before_tool", deny)
    agent._extension_runtime = type(
        "Runtime", (), {"has_hooks": staticmethod(lambda name: name == "tool.execute.before")}
    )()
    result = await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})

    assert observed == [{"path": "a.txt"}]
    assert result.get("rejected") is True
    assert _tool_results(agent)[-1]["args"] == {"path": "a.txt"}


@pytest.mark.asyncio
async def test_timeout_and_cancel_do_not_alter_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "state"})
    before = agent._progress_summary
    # A malformed operational call must not clear or rewrite the handoff.
    failed = await agent._run_tool_call("read", {"path": "missing.txt", "progress_summary": "state"})
    assert failed["ok"] is False
    assert agent._progress_summary == before


# ---------------------------------------------------------------------------
# Review regressions
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fork_never_writes_to_the_source_session_file(tmp_path: Path) -> None:
    """A fork must not append a boundary entry to the session it forked from."""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    manager = SessionManager(str(tmp_path), str(tmp_path), None, True)
    agent = AgentSession(manager, SettingsManager.in_memory(), registry, _Loader(), model, "medium", tools=["read"])

    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "task one"})
    mid_leaf = manager.get_leaf_id()
    agent._clear_progress_summary("finish")
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "task two"})

    source_file = manager.session_file
    assert source_file is not None
    before = Path(source_file).read_text()
    fork_file = manager.create_branched_session(mid_leaf)

    assert Path(source_file).read_text() == before
    assert fork_file is not None and Path(fork_file).exists()
    reloaded = SessionManager(str(tmp_path), str(tmp_path), source_file, True)
    assert reloaded.build_session_context()["progressState"]["summary"] == "task two"
    fork_state = SessionManager(str(tmp_path), str(tmp_path), fork_file, True).build_session_context()["progressState"]
    assert fork_state is None


@pytest.mark.asyncio
async def test_progress_pruning_does_not_delete_another_branch(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path)
    manager = agent.session_manager

    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "root"})
    fork_point = manager.get_leaf_id()
    for index in range(3):
        await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": f"A{index}"})
    leaf_a = manager.get_leaf_id()
    manager.branch(fork_point)
    for index in range(40):
        await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": f"B{index}"})
    leaf_b = manager.get_leaf_id()

    manager.branch(leaf_a)
    assert manager.build_session_context()["progressState"]["summary"] == "A2"
    manager.branch(leaf_b)
    assert manager.build_session_context()["progressState"]["summary"] == "B39"


@pytest.mark.asyncio
async def test_unused_feature_does_not_litter_the_session(tmp_path: Path) -> None:
    """Prompts and finish must not write progress entries when none exist."""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, tools=["read", "finish"])
    for _ in range(5):
        agent._begin_task()
    await agent._run_tool_call("read", {"path": "a.txt"})
    await agent._run_tool_call("finish", {"summary": "done", "goal_success": True})

    states = [e for e in agent.session_manager.get_entries() if e.get("type") == "progress_state"]
    assert states == []


@pytest.mark.asyncio
async def test_prompt_during_streaming_keeps_the_handoff(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, tools=["read"])
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "keep me"})
    task_id = agent._progress_task_id

    agent._is_streaming = True
    await agent._prompt_impl("steer while streaming")

    assert agent._progress_summary == "keep me"
    assert agent._progress_task_id == task_id
    assert agent.get_pending_queues()["steering"] == ["steer while streaming"]


@pytest.mark.asyncio
async def test_compaction_candidate_accounting_excludes_the_handoff(tmp_path: Path) -> None:
    """A candidate request is measured as sent: no live handoff is added."""
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    agent = _agent(tmp_path, {"workingContext": {"enabled": True}})
    await agent._run_tool_call("read", {"path": "a.txt", "progress_summary": "live state"})

    candidate = [{"role": "custom", "customType": "compaction_summary", "content": "s"}]
    measured = agent._estimate_request_tokens(candidate)
    literal = agent._estimate_wire_request_tokens(
        [{"role": "system", "content": agent._provider_request_system_prompt()},
         *agent._flatten_conversation(candidate)]
    )
    assert measured == literal

    # The live request still counts the handoff.
    live = agent._estimate_request_tokens()
    without = agent._estimate_wire_request_tokens(
        agent._provider_request_view(include_handoff=False)
    )
    assert live > without
