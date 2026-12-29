"""Bounded parallel execution of concurrency-safe native tool batches (Issue #98).

The overlap tests use real threads with explicit synchronization points instead
of timing assertions: a shared ``threading.Barrier`` can only be crossed when
the calls really run at the same time, and it raises ``BrokenBarrierError`` when
the dispatch stayed sequential.  A bounded test therefore proves the bound, not
the wall clock.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
import threading
import time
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
from one.providers.codex_responses import CodexResponsesAdapter
from one.tools.index import (
    CONTROL_TOOL_NAMES,
    EXECUTION_CONTROL,
    EXECUTION_PARALLEL_SAFE,
    EXECUTION_SERIAL,
    PARALLEL_SAFE_TOOL_NAMES,
    all_tools,
    tool_execution_policy,
)
from tests.support.agents import _Loader


class _RecordingCodex(CodexResponsesAdapter):
    """Fake transport retaining the exact native payload passed between turns."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.payloads: list[dict[str, Any]] = []

    async def chat(
        self, api_key: str, model: str, messages: list[dict[str, Any]], thinking_level: str,
        headers: dict[str, str] | None = None, on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None, max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None, storage_dir: str = "",
        tools: list[dict[str, Any]] | None = None,
        stream_transport_timeout: float | None = None,
    ) -> ChatResult:
        self.payloads.append(
            self._build_payload(model, messages, thinking_level, True, tools=tools, max_tokens=max_tokens)
        )
        return self.responses.pop(0)


class _RecordingText:
    """Text provider whose DSML output is normalized into a native batch."""

    supports_native_tools = True

    def __init__(self, responses: list[Any]) -> None:
        self.responses = responses
        self.requests: list[list[dict[str, Any]]] = []
        self.calls = 0

    async def chat(self, api_key: str, model: str, messages: list[dict[str, Any]], thinking_level: str,
                   **kwargs: Any) -> ChatResult:
        self.requests.append(list(messages))
        index = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        response = self.responses[index]
        if isinstance(response, ChatResult):
            return response
        return ChatResult(text=str(response), raw={}, usage={}, stop_reason="stop")


def _codex_agent(
    tmp_path: Path, responses: list[Any], *, tools: list[str], **tool_settings: Any,
) -> tuple[AgentSession, _RecordingCodex]:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("chatgpt", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("chatgpt", "gpt-5.6-sol")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        SettingsManager.in_memory({"tools": {"maxSteps": 3, "timeoutSec": 20, **tool_settings}}),
        registry, _Loader(), model, "medium", tools=tools,
    )
    provider = _RecordingCodex(responses)
    agent.providers = {"chatgpt": provider}  # type: ignore[assignment]
    return agent, provider


class _BarrierProbe:
    """Replacement for the built-in ``grep`` body with an explicit sync point.

    ``grep`` runs its body in a worker thread, so several calls really can share
    the barrier.  Crossing it requires the calls to be in flight together; a
    sequential batch times out on the barrier and records ``broken`` instead.
    """

    def __init__(self, parties: int, timeout: float) -> None:
        self.barrier = threading.Barrier(parties, timeout=timeout)
        self.log: list[str] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def run(self, cwd: str, pattern: str, path: str) -> dict[str, Any]:
        with self._lock:
            self.log.append(f"start-{pattern}")
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        overlapped = True
        try:
            self.barrier.wait()
        except threading.BrokenBarrierError:
            overlapped = False
        with self._lock:
            self.active -= 1
            self.log.append(f"end-{pattern}" if overlapped else f"broken-{pattern}")
        return {"content": [{"type": "text", "text": f"grep {pattern}"}], "details": None}

    @property
    def overlapped(self) -> bool:
        return not any(entry.startswith("broken-") for entry in self.log)


def _use_probe(monkeypatch: pytest.MonkeyPatch, probe: _BarrierProbe) -> None:
    monkeypatch.setattr(all_tools["grep"], "fn", probe.run)


def _tool_results(agent: AgentSession) -> list[dict[str, Any]]:
    return [json.loads(message["content"]) for message in agent.messages if message.get("role") == "toolResult"]


def _native_call_ids(agent: AgentSession) -> list[str]:
    assistant = next(message for message in agent.messages if message.get("_nativeToolCalls"))
    return [call["id"] for call in assistant["_nativeToolCalls"]]


def _replayed_outputs(provider: _RecordingCodex) -> list[tuple[str, str]]:
    return [
        (item["type"], item["call_id"])
        for item in provider.payloads[1]["input"]
        if item["type"] != "message"
    ]


# --- Metadata: the safety declaration is explicit and defaults to serial -----


def test_execution_policy_allowlist_is_the_declared_set() -> None:
    assert PARALLEL_SAFE_TOOL_NAMES == frozenset({"read", "read_image", "grep", "find", "ls", "evidence_read"})
    assert {name for name, tool in all_tools.items() if tool.execution_policy == EXECUTION_PARALLEL_SAFE} == PARALLEL_SAFE_TOOL_NAMES


def test_mutating_and_orchestration_tools_stay_serial() -> None:
    for name in ("bash", "write", "edit", "apply_patch", "web_connect", "spawn_subagent", "plan",
                 "task_graph_create", "task_graph_status", "task_graph_replan", "task_graph_resolve",
                 "task_graph_resume"):
        assert tool_execution_policy(name) == EXECUTION_SERIAL, name


def test_control_tools_are_classified_separately() -> None:
    assert CONTROL_TOOL_NAMES == frozenset({"finish", "ask_user", "request_parent_input"})
    for name in CONTROL_TOOL_NAMES:
        assert tool_execution_policy(name) == EXECUTION_CONTROL


def test_undeclared_tool_is_serial() -> None:
    # MCP and extension tools have no built-in declaration at all.
    assert tool_execution_policy("mcp__server__query") == EXECUTION_SERIAL
    assert tool_execution_policy("") == EXECUTION_SERIAL


def test_max_parallel_calls_setting_is_bounded_and_defaults_to_four() -> None:
    assert SettingsManager.in_memory({}).get_tool_max_parallel_calls() == 4
    assert SettingsManager.in_memory({"tools": {"maxParallelCalls": 1}}).get_tool_max_parallel_calls() == 1
    assert SettingsManager.in_memory({"tools": {"maxParallelCalls": 8}}).get_tool_max_parallel_calls() == 8
    # Zero and garbage never become "unbounded" or "no limit".
    assert SettingsManager.in_memory({"tools": {"maxParallelCalls": 0}}).get_tool_max_parallel_calls() == 1
    assert SettingsManager.in_memory({"tools": {"maxParallelCalls": "many"}}).get_tool_max_parallel_calls() == 4


# --- A parallel-safe batch really overlaps, bounded by the configured limit ---


@pytest.mark.asyncio
async def test_parallel_safe_batch_overlaps_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    probe = _BarrierProbe(parties=3, timeout=5.0)
    _use_probe(monkeypatch, probe)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
                {"id": "call-b", "name": "grep", "arguments": {"pattern": "b"}},
                {"id": "call-c", "name": "grep", "arguments": {"pattern": "c"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep", "bash"],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("search")

    # The barrier is only crossed when all three calls are in flight together.
    assert probe.overlapped, probe.log
    assert probe.max_active == 3
    assert all(result["ok"] is True for result in _tool_results(agent))
    assert [event["toolCallId"] for event in events if event["type"] == "tool_call_start"] == ["call-a", "call-b", "call-c"]
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call", "call-b"), ("function_call", "call-c"),
        ("function_call_output", "call-a"), ("function_call_output", "call-b"), ("function_call_output", "call-c"),
    ]
    assert agent._tool_result_window is None


@pytest.mark.asyncio
async def test_concurrency_stays_below_max_parallel_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A three-party barrier cannot be crossed while only two calls may run.  The
    # generous timeout is only a safety valve: the bound itself is proven by the
    # barrier never being crossable, and by the observed concurrency counter.
    probe = _BarrierProbe(parties=3, timeout=3.0)
    _use_probe(monkeypatch, probe)
    agent, _ = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
                {"id": "call-b", "name": "grep", "arguments": {"pattern": "b"}},
                {"id": "call-c", "name": "grep", "arguments": {"pattern": "c"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep"],
        maxParallelCalls=2,
    )

    await agent.prompt("search")

    assert probe.max_active == 2
    assert not probe.overlapped, probe.log
    assert len(_tool_results(agent)) == 3


@pytest.mark.asyncio
async def test_max_parallel_calls_one_reproduces_sequential_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _BarrierProbe(parties=2, timeout=1.0)
    _use_probe(monkeypatch, probe)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
                {"id": "call-b", "name": "grep", "arguments": {"pattern": "b"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep"],
        maxParallelCalls=1,
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("search")

    # Strict pairing: each call finished before the next one began.
    assert probe.log == ["start-a", "broken-a", "start-b", "broken-b"]
    assert [(event["type"], event["toolCallId"]) for event in events
            if event["type"] in {"tool_call_start", "tool_call_end"}] == [
        ("tool_call_start", "call-a"), ("tool_call_end", "call-a"),
        ("tool_call_start", "call-b"), ("tool_call_end", "call-b"),
    ]
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call", "call-b"),
        ("function_call_output", "call-a"), ("function_call_output", "call-b"),
    ]


# --- Replay order is the provider's order, not the completion order ----------


class _ReverseCompletionProbe:
    """Makes the second call finish first, so replay order is observable."""

    def __init__(self) -> None:
        self.barrier = threading.Barrier(2, timeout=5.0)
        self.second_finished = threading.Event()
        self.completions: list[str] = []
        self._lock = threading.Lock()

    def run(self, cwd: str, pattern: str, path: str) -> dict[str, Any]:
        self.barrier.wait()
        if pattern == "second":
            self.second_finished.set()
        else:
            assert self.second_finished.wait(5.0)
        with self._lock:
            self.completions.append(pattern)
        return {"content": [{"type": "text", "text": f"grep {pattern}"}], "details": None}


@pytest.mark.asyncio
async def test_results_replay_in_call_order_despite_completion_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _ReverseCompletionProbe()
    monkeypatch.setattr(all_tools["grep"], "fn", probe.run)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-first", "name": "grep", "arguments": {"pattern": "first"}},
                {"id": "call-second", "name": "grep", "arguments": {"pattern": "second"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep"],
    )

    await agent.prompt("search")

    assert probe.completions == ["second", "first"]
    tool_results = [message for message in agent.messages if message.get("role") == "toolResult"]
    assert [message["_nativeToolCallId"] for message in tool_results] == ["call-first", "call-second"]
    assert json.loads(tool_results[0]["content"])["result"] == "grep first"
    assert json.loads(tool_results[1]["content"])["result"] == "grep second"
    assert _replayed_outputs(provider) == [
        ("function_call", "call-first"), ("function_call", "call-second"),
        ("function_call_output", "call-first"), ("function_call_output", "call-second"),
    ]
    assert _native_call_ids(agent) == ["call-first", "call-second"]


@pytest.mark.asyncio
async def test_long_provider_call_ids_keep_call_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A supplied call id is truncated for events but kept whole for the replay
    # correlation; the ordering window must key on the same normalization.
    probe = _ReverseCompletionProbe()
    monkeypatch.setattr(all_tools["grep"], "fn", probe.run)
    long_first = "call-" + "f" * 200
    long_second = "call-" + "s" * 200
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": long_first, "name": "grep", "arguments": {"pattern": "first"}},
                {"id": long_second, "name": "grep", "arguments": {"pattern": "second"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep"],
    )

    await agent.prompt("search")

    assert probe.completions == ["second", "first"]
    tool_results = [message for message in agent.messages if message.get("role") == "toolResult"]
    assert [message["_nativeToolCallId"] for message in tool_results] == [long_first, long_second]
    assert _replayed_outputs(provider) == [
        ("function_call", long_first), ("function_call", long_second),
        ("function_call_output", long_first), ("function_call_output", long_second),
    ]


# --- A mixed batch is never partially parallelized ----------------------------


@pytest.mark.asyncio
async def test_batch_with_one_serial_tool_runs_entirely_in_call_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _BarrierProbe(parties=3, timeout=1.0)
    _use_probe(monkeypatch, probe)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
                {"id": "call-b", "name": "bash", "arguments": {"command": "printf ok"}},
                {"id": "call-c", "name": "grep", "arguments": {"pattern": "c"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep", "bash"],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("mixed")

    assert not probe.overlapped, probe.log
    assert [(event["type"], event["toolCallId"]) for event in events
            if event["type"] in {"tool_call_start", "tool_call_end"}] == [
        ("tool_call_start", "call-a"), ("tool_call_end", "call-a"),
        ("tool_call_start", "call-b"), ("tool_call_end", "call-b"),
        ("tool_call_start", "call-c"), ("tool_call_end", "call-c"),
    ]
    results = _tool_results(agent)
    assert [result["tool"] for result in results] == ["grep", "bash", "grep"]
    assert results[1]["ok"] is True
    assert "ok" in results[1]["result"]
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call", "call-b"), ("function_call", "call-c"),
        ("function_call_output", "call-a"), ("function_call_output", "call-b"), ("function_call_output", "call-c"),
    ]


# --- Partial failure keeps one result per accepted call ----------------------


@pytest.mark.asyncio
async def test_partial_failure_keeps_sibling_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def flaky_grep(cwd: str, pattern: str, path: str) -> dict[str, Any]:
        if pattern == "boom":
            raise RuntimeError("simulated read failure")
        return {"content": [{"type": "text", "text": f"grep {pattern}"}], "details": None}

    monkeypatch.setattr(all_tools["grep"], "fn", flaky_grep)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
                {"id": "call-b", "name": "grep", "arguments": {"pattern": "boom"}},
                {"id": "call-c", "name": "grep", "arguments": {"pattern": "c"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["grep"],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("three reads")

    results = _tool_results(agent)
    assert [result.get("result") for result in results] == ["grep a", None, "grep c"]
    assert results[0]["ok"] is True and results[2]["ok"] is True
    assert results[1]["ok"] is False
    assert results[1]["errorType"] == "RuntimeError"
    assert results[1]["error"] == "simulated read failure"
    # The provider still gets exactly one output per call, in call order.
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call", "call-b"), ("function_call", "call-c"),
        ("function_call_output", "call-a"), ("function_call_output", "call-b"), ("function_call_output", "call-c"),
    ]
    assert any(event["type"] == "tool_call_error" and event["toolCallId"] == "call-b" for event in events)


# --- Boundaries stay enforced: nothing starts after abort --------------------


class _AbortProbe:
    """Records what each call really did, relative to the abort boundary."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.started_after_abort: list[str] = []
        self.admitted = threading.Event()
        self.hold = threading.Event()
        self.abort_requested = threading.Event()
        self.second_admitted_before_abort = False
        self._lock = threading.Lock()

    def run(self, cwd: str, pattern: str, path: str) -> dict[str, Any]:
        with self._lock:
            self.started.append(pattern)
            if self.abort_requested.is_set():
                self.started_after_abort.append(pattern)
            if pattern == "in-flight":
                self.admitted.set()
        if pattern == "in-flight":
            # Blocked until the batch releases it, so this call is genuinely in
            # flight when the abort arrives rather than an imagined one.
            self.hold.wait(5.0)
        return {"content": [{"type": "text", "text": f"grep {pattern}"}], "details": None}


@pytest.mark.asyncio
async def test_abort_boundary_cancels_queued_calls_without_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _AbortProbe()
    monkeypatch.setattr(all_tools["grep"], "fn", probe.run)
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "grep", "arguments": {"pattern": "aborts"}},
                {"id": "call-b", "name": "grep", "arguments": {"pattern": "in-flight"}},
                {"id": "call-c", "name": "grep", "arguments": {"pattern": "queued"}},
            ]),
        ],
        tools=["grep"],
        maxParallelCalls=2,
    )
    execute = agent._execute_tool_by_name

    async def abort_after_second_call_started(
        name: str, args: dict[str, Any], timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        result = await execute(name, args, timeout_sec=timeout_sec)
        if args.get("pattern") == "aborts":
            # A data dependency, not a sleep: the abort is requested only after the
            # second admitted call has really begun, so no assertion here depends on
            # which call happens to win a scheduling race.
            probe.second_admitted_before_abort = await asyncio.to_thread(probe.admitted.wait, 5.0)
            probe.abort_requested.set()
            await agent.abort()
            probe.hold.set()
        return result

    agent._execute_tool_by_name = abort_after_second_call_started  # type: ignore[method-assign]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    try:
        await agent.prompt("search")
    finally:
        probe.hold.set()

    assert probe.second_admitted_before_abort, "the second admitted call never began before the abort"
    # The boundary is enforced: no call began work after the abort was requested,
    # and the call queued behind the semaphore never started at all.
    assert probe.started_after_abort == []
    assert sorted(probe.started) == ["aborts", "in-flight"]

    # The committed batch still holds exactly one result per accepted call: the
    # in-flight call is drained to its own result, the queued one is recorded as
    # cancelled, and neither is silently dropped.
    results = _tool_results(agent)
    assert len(results) == 3
    assert results[0]["ok"] is True
    # The message payload keeps the projection the provider sees: `cancelled` for a
    # call that never started; the drained call keeps its own successful result.
    assert results[1].get("cancelled") is not True
    assert results[1]["ok"] is True
    assert results[2]["cancelled"] is True
    assert results[2]["error"] == "aborted before execution"
    tool_results = [message for message in agent.messages if message.get("role") == "toolResult"]
    assert [message["_nativeToolCallId"] for message in tool_results] == ["call-a", "call-b", "call-c"]
    cancelled_starts = [event for event in events if event.get("cancelled") is True]
    assert [event["toolCallId"] for event in cancelled_starts] == ["call-c"]
    cancelled_end = next(event for event in events if event["type"] == "tool_call_end" and event["toolCallId"] == "call-c")
    assert cancelled_end["aborted"] is True
    assert cancelled_end["result"]["cancelled"] is True
    final = [message for message in agent.messages if message.get("role") == "assistant"][-1]
    assert final["stopReason"] == "abort"
    # No second provider request, and no background task outlived the batch.
    assert len(provider.payloads) == 1
    assert agent._tool_result_window is None
    assert agent._active_tool_tasks == set()


@pytest.mark.asyncio
async def test_budget_boundary_stops_queued_calls_in_the_batch(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b\n", encoding="utf-8")
    (tmp_path / "c.txt").write_text("c\n", encoding="utf-8")
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "read", "arguments": {"path": "a.txt"}},
                {"id": "call-b", "name": "read", "arguments": {"path": "b.txt"}},
                {"id": "call-c", "name": "read", "arguments": {"path": "c.txt"}},
            ]),
        ],
        tools=["read"],
        maxParallelCalls=2,
    )
    agent.settings_manager = SettingsManager.in_memory({
        "tools": {"maxSteps": 3, "timeoutSec": 20, "maxParallelCalls": 2},
        "budget": {"maxTimeSec": 1},
    })
    admitted = threading.Event()
    boundary_crossed = threading.Event()
    admitted_before_boundary = False
    execute = agent._execute_tool_by_name

    async def exhaust_time_after_second_call_started(
        name: str, args: dict[str, Any], timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        nonlocal admitted_before_boundary
        path = args.get("path")
        if path == "b.txt":
            # b is admitted, then stays in flight until the budget has really been
            # crossed, so the call queued behind the semaphore is the one that
            # meets the boundary.
            admitted.set()
            await asyncio.to_thread(boundary_crossed.wait, 5.0)
        result = await execute(name, args, timeout_sec=timeout_sec)
        if path == "a.txt":
            # Same rule as the abort test: wait for the observed fact instead of
            # assuming the second admitted call had started.
            admitted_before_boundary = await asyncio.to_thread(admitted.wait, 5.0)
            agent._session_started_at = time.monotonic() - 2
            boundary_crossed.set()
        return result

    agent._execute_tool_by_name = exhaust_time_after_second_call_started  # type: ignore[method-assign]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    try:
        await agent.prompt("read all three")
    finally:
        boundary_crossed.set()

    assert admitted_before_boundary, "the second admitted call never began before the budget boundary"
    results = _tool_results(agent)
    # The two admitted calls each keep their own result; the queued one is recorded
    # as a budget cancellation instead of disappearing from the replay.
    assert [result["ok"] for result in results] == [True, True, False]
    assert results[2]["cancelled"] is True
    assert results[2]["error"] == "budget exceeded before execution"
    tool_results = [message for message in agent.messages if message.get("role") == "toolResult"]
    assert [message["_nativeToolCallId"] for message in tool_results] == ["call-a", "call-b", "call-c"]
    budget_events = [event for event in events if event["type"] == "budget_exceeded"]
    assert len(budget_events) == 1
    assert budget_events[0]["kind"] == "time_budget"
    budget_end = next(event for event in events
                      if event["type"] == "tool_call_end" and event["toolCallId"] == "call-c")
    assert budget_end["budgetExceeded"] is True
    final = [message for message in agent.messages if message.get("role") == "assistant"][-1]
    assert final["stopReason"] == "budget_exceeded"
    assert len(provider.payloads) == 1
    assert agent._tool_result_window is None
    assert agent._active_tool_tasks == set()


# --- Control tools and the DSML path ----------------------------------------


@pytest.mark.asyncio
async def test_control_tool_cannot_join_a_parallel_batch(tmp_path: Path) -> None:
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "read", "arguments": {"path": "a.txt"}},
                {"id": "call-finish", "name": "finish", "arguments": {"summary": "done"}},
            ]),
            ChatResult(text="repaired", raw={}, usage={}, stop_reason="stop"),
        ],
        tools=["read", "finish"],
    )
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("read and finish")

    assert any(event.get("reason") == "control_tool_in_native_batch" for event in events)
    assert not [event for event in events if event["type"] == "tool_call_start"]
    assert len(provider.payloads) == 2


@pytest.mark.asyncio
async def test_single_control_tool_call_still_finishes_the_turn(tmp_path: Path) -> None:
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-finish", "name": "finish", "arguments": {"summary": "DONE", "goal_success": True}},
            ]),
        ],
        tools=["read", "finish"],
    )

    await agent.prompt("finish")

    assert agent.get_last_finish_result()["goalSuccess"] is True
    assert len(provider.payloads) == 1


@pytest.mark.asyncio
async def test_dsml_batch_is_dispatched_concurrently_and_replayed_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _BarrierProbe(parties=2, timeout=5.0)
    _use_probe(monkeypatch, probe)
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        SettingsManager.in_memory({"tools": {"maxSteps": 3, "timeoutSec": 20}}),
        registry, _Loader(), model, "medium", tools=["grep", "finish"],
    )
    dsml = (
        "<｜DSML｜tool_calls>\n"
        '<｜DSML｜invoke name="grep">\n'
        '<｜DSML｜parameter name="pattern" string="true">a</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>\n"
        '<｜DSML｜invoke name="grep">\n'
        '<｜DSML｜parameter name="pattern" string="true">b</｜DSML｜parameter>\n'
        "</｜DSML｜invoke>\n"
        "</｜DSML｜tool_calls>"
    )
    provider = _RecordingText([
        ChatResult(text=dsml, raw={}, usage={}),
        ChatResult(text="done", raw={}, usage={}, stop_reason="stop"),
    ])
    agent.providers = {"openai": provider}  # type: ignore[assignment]

    await agent.prompt("search both")

    # DSML is normalized into a native batch, so it gets the same treatment.
    assert probe.overlapped, probe.log
    call_ids = _native_call_ids(agent)
    assert len(call_ids) == 2 and all(call_id.startswith("native-") for call_id in call_ids)
    tool_results = [message for message in agent.messages if message.get("role") == "toolResult"]
    assert [json.loads(message["content"])["result"] for message in tool_results] == ["grep a", "grep b"]
    replay = provider.requests[1]
    replay_assistant = next(message for message in replay if message.get("_nativeToolCalls"))
    assert [call["id"] for call in replay_assistant["_nativeToolCalls"]] == call_ids
    assert [message["_nativeToolCallId"] for message in replay if message.get("_nativeToolCallId")] == call_ids


# --- Gates around the batch that are not the tool declaration ---------------


class _HookRuntime:
    """Stand-in for the extension runtime with exactly one installed hook."""

    def __init__(self, hook: str) -> None:
        self.hook = hook
        self.calls: list[str] = []

    def has_hooks(self, name: str) -> bool:
        return name == self.hook

    async def call_before_tool(
        self, tool_name: str, args: dict[str, Any], on_error: Any
    ) -> tuple[dict[str, Any], str | None]:
        self.calls.append(f"before-{tool_name}")
        return args, None

    async def call_after_tool(
        self, tool_name: str, ok: bool, text: str, metadata: dict[str, Any] | None, on_error: Any
    ) -> None:
        self.calls.append(f"after-{tool_name}")


class _UnanswerableRuntime:
    """Extension runtime that cannot say whether hooks exist."""

    def has_hooks(self, name: str) -> bool:
        raise RuntimeError("runtime unavailable")


def _two_grep_calls() -> list[dict[str, Any]]:
    return [
        {"tool": "grep", "args": {"pattern": "a"}, "toolCallId": "call-a"},
        {"tool": "grep", "args": {"pattern": "b"}, "toolCallId": "call-b"},
    ]


def _two_grep_response() -> list[Any]:
    return [
        ChatResult(text="", raw={}, usage={}, native_tool_calls=[
            {"id": "call-a", "name": "grep", "arguments": {"pattern": "a"}},
            {"id": "call-b", "name": "grep", "arguments": {"pattern": "b"}},
        ]),
        ChatResult(text="done", raw={}, usage={}),
        ChatResult(text="nothing more", raw={}, usage={}),
    ]


def test_renderer_capability_decides_whether_a_batch_may_overlap(tmp_path: Path) -> None:
    agent, _provider = _codex_agent(tmp_path, [], tools=["grep"])
    calls = _two_grep_calls()
    # Both tools are declared parallel_safe, so the declaration alone allows it.
    assert agent._batch_may_run_concurrently(calls) is True
    # A consumer that tracks one active tool block forbids it, exactly like
    # tools.maxParallelCalls: 1.
    agent.set_tool_batch_concurrency_supported(False)
    assert agent._batch_may_run_concurrently(calls) is False
    agent.set_tool_batch_concurrency_supported(True)
    assert agent._batch_may_run_concurrently(calls) is True


@pytest.mark.asyncio
async def test_renderer_without_interleaved_events_keeps_the_batch_sequential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _BarrierProbe(parties=2, timeout=1.0)
    _use_probe(monkeypatch, probe)
    agent, provider = _codex_agent(tmp_path, _two_grep_response(), tools=["grep"])
    agent.set_tool_batch_concurrency_supported(False)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("read twice")

    assert probe.max_active == 1, probe.log
    assert not probe.overlapped, probe.log
    assert [(event["type"], event["toolCallId"]) for event in events
            if event["type"] in {"tool_call_start", "tool_call_end"}] == [
        ("tool_call_start", "call-a"), ("tool_call_end", "call-a"),
        ("tool_call_start", "call-b"), ("tool_call_end", "call-b"),
    ]
    assert [result["args"]["pattern"] for result in _tool_results(agent)] == ["a", "b"]
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call", "call-b"),
        ("function_call_output", "call-a"), ("function_call_output", "call-b"),
    ]


def test_installed_extension_tool_hook_forbids_overlap(tmp_path: Path) -> None:
    agent, _provider = _codex_agent(tmp_path, [], tools=["grep"])
    agent._extension_runtime = _HookRuntime("tool.execute.before")  # type: ignore[assignment]
    assert agent._batch_may_run_concurrently(_two_grep_calls()) is False
    agent._extension_runtime = _HookRuntime("tool.execute.after")  # type: ignore[assignment]
    assert agent._batch_may_run_concurrently(_two_grep_calls()) is False
    # No hook installed: the declaration is enough again.
    agent._extension_runtime = _HookRuntime("")  # type: ignore[assignment]
    assert agent._batch_may_run_concurrently(_two_grep_calls()) is True


def test_unanswerable_hook_query_forbids_overlap(tmp_path: Path) -> None:
    # Serial dispatch is the cheaper failure mode when the question cannot be
    # answered; an unknown hook state is never treated as "no hooks".
    agent, _provider = _codex_agent(tmp_path, [], tools=["grep"])
    agent._extension_runtime = _UnanswerableRuntime()  # type: ignore[assignment]
    assert agent._batch_may_run_concurrently(_two_grep_calls()) is False


@pytest.mark.asyncio
async def test_extension_tool_hook_runs_and_keeps_the_batch_serial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _BarrierProbe(parties=2, timeout=1.0)
    _use_probe(monkeypatch, probe)
    agent, _provider = _codex_agent(tmp_path, _two_grep_response(), tools=["grep"])
    hooks = _HookRuntime("tool.execute.before")
    agent._extension_runtime = hooks  # type: ignore[assignment]
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("read twice")

    # The hook really ran for both calls, so the restriction is about real hook
    # execution, not an unused runtime object.
    assert hooks.calls == ["before-grep", "before-grep"]
    assert probe.max_active == 1, probe.log
    assert not probe.overlapped, probe.log
    assert not [event for event in events if event["type"] == "extension_load_error"]
    assert [result["args"]["pattern"] for result in _tool_results(agent)] == ["a", "b"]


@pytest.mark.asyncio
async def test_request_parent_input_cannot_join_a_native_batch(tmp_path: Path) -> None:
    # The control restriction reads CONTROL_TOOL_NAMES, so the third control tool
    # is covered too: a turn that pauses for input cannot mix with other work.
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-parent", "name": "request_parent_input", "arguments": {"question": "Continue?"}},
                {"id": "call-a", "name": "read", "arguments": {"path": "a.txt"}},
            ]),
            ChatResult(text="repaired", raw={}, usage={}, stop_reason="stop"),
        ],
        tools=["read", "request_parent_input"],
    )
    (tmp_path / "a.txt").write_text("a\n", encoding="utf-8")
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("ask and read")

    assert any(event.get("reason") == "control_tool_in_native_batch" for event in events)
    assert not [event for event in events if event["type"] == "tool_call_start"]
    assert not _tool_results(agent)
    assert len(provider.payloads) == 2


# --- Single-call and text-only behaviour is unchanged ------------------------


@pytest.mark.asyncio
async def test_single_parallel_safe_call_is_untouched(tmp_path: Path) -> None:
    agent, provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-a", "name": "read", "arguments": {"path": "a.txt"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["read"],
    )
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("read a.txt")

    assert [(event["type"], event["toolCallId"]) for event in events
            if event["type"] in {"tool_call_start", "tool_call_end"}] == [
        ("tool_call_start", "call-a"), ("tool_call_end", "call-a"),
    ]
    assert "hello" in _tool_results(agent)[0]["result"]
    assert agent._tool_result_window is None
    assert _replayed_outputs(provider) == [
        ("function_call", "call-a"), ("function_call_output", "call-a"),
    ]


@pytest.mark.asyncio
async def test_agent_without_the_setting_falls_back_to_sequential(tmp_path: Path) -> None:
    agent, _ = _codex_agent(tmp_path, [ChatResult(text="done", raw={}, usage={}, stop_reason="stop")], tools=["read"])

    class _LegacySettings:
        pass

    agent.settings_manager = _LegacySettings()  # type: ignore[assignment]
    assert agent._max_parallel_tool_calls() == 1
    assert agent._batch_may_run_concurrently([
        {"tool": "read", "args": {"path": "a.txt"}, "toolCallId": "call-a"},
        {"tool": "read", "args": {"path": "b.txt"}, "toolCallId": "call-b"},
    ]) is False


# --- Enriched read-only tools keep their concurrency (#107) ------------------


class _ReadOnlyProbe:
    """Shared barrier body for the `ls` and `find` built-ins.

    The replacement accepts the same call shape the dispatcher uses (positional
    root/pattern plus the bounded-scan keyword arguments) so a regression in the
    dispatch mapping cannot silently drop the new options.
    """

    def __init__(self, parties: int, timeout: float) -> None:
        self.barrier = threading.Barrier(parties, timeout=timeout)
        self.log: list[str] = []
        self.active = 0
        self.max_active = 0
        self.kwargs: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def run(self, cwd: str, first: str = "*", second: str = ".", **options: Any) -> dict[str, Any]:
        name = "ls" if first in {".", ""} else "find"
        with self._lock:
            self.kwargs.append(dict(options))
            self.log.append(f"start-{name}")
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        overlapped = True
        try:
            self.barrier.wait()
        except threading.BrokenBarrierError:
            overlapped = False
        with self._lock:
            self.active -= 1
            self.log.append(f"end-{name}" if overlapped else f"broken-{name}")
        return {"content": [{"type": "text", "text": f"{name} probe"}], "details": {"resultCount": 0, "truncated": False}}

    @property
    def overlapped(self) -> bool:
        return not any(entry.startswith("broken-") for entry in self.log)


def _use_read_only_probe(monkeypatch: pytest.MonkeyPatch, probe: _ReadOnlyProbe) -> None:
    monkeypatch.setattr(all_tools["ls"], "fn", probe.run)
    monkeypatch.setattr(all_tools["find"], "fn", probe.run)


@pytest.mark.asyncio
async def test_ls_find_read_grep_batch_still_overlaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The enriched read-only tools keep their batch concurrent (Issue #107)."""
    probe = _ReadOnlyProbe(parties=2, timeout=5.0)
    _use_read_only_probe(monkeypatch, probe)
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    agent, _provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-ls", "name": "ls", "arguments": {"path": ".", "long": True}},
                {"id": "call-find", "name": "find", "arguments": {"pattern": "*.txt", "type": "file"}},
                {"id": "call-read", "name": "read", "arguments": {"path": "a.txt"}},
                {"id": "call-grep", "name": "grep", "arguments": {"pattern": "needle"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["ls", "find", "read", "grep", "bash"],
    )

    await agent.prompt("inspect the directory")

    assert probe.overlapped, probe.log
    assert probe.max_active == 2
    results = {result["tool"]: result for result in _tool_results(agent)}
    assert set(results) == {"ls", "find", "read", "grep"}
    assert all(result["ok"] is True for result in results.values())
    assert "needle" in results["read"]["result"]
    # The new options really reach the tool body through the dispatcher, and the
    # orchestration metadata never leaks into a tool signature.
    assert any(options.get("long") is True for options in probe.kwargs)
    assert any(options.get("entry_type") == "file" for options in probe.kwargs)
    assert all("progress_summary" not in options for options in probe.kwargs)


@pytest.mark.asyncio
async def test_adding_bash_to_an_ls_find_batch_forces_serial_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _ReadOnlyProbe(parties=2, timeout=1.0)
    _use_read_only_probe(monkeypatch, probe)
    agent, _provider = _codex_agent(
        tmp_path,
        [
            ChatResult(text="", raw={}, usage={}, native_tool_calls=[
                {"id": "call-ls", "name": "ls", "arguments": {"path": "."}},
                {"id": "call-bash", "name": "bash", "arguments": {"command": "printf ok"}},
                {"id": "call-find", "name": "find", "arguments": {"pattern": "*"}},
            ]),
            ChatResult(text="done", raw={}, usage={}),
            ChatResult(text="nothing more", raw={}, usage={}),
        ],
        tools=["ls", "find", "bash"],
    )
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("inspect then run")

    # One serial call in the batch serializes all of it: the barrier cannot be crossed.
    assert not probe.overlapped, probe.log
    assert [(event["type"], event["toolCallId"]) for event in events
            if event["type"] in {"tool_call_start", "tool_call_end"}] == [
        ("tool_call_start", "call-ls"), ("tool_call_end", "call-ls"),
        ("tool_call_start", "call-bash"), ("tool_call_end", "call-bash"),
        ("tool_call_start", "call-find"), ("tool_call_end", "call-find"),
    ]
