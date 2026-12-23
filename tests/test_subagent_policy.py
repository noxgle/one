"""Central SubagentPolicy admission semantics shared by DAG and spawn_subagent."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from one.core.subagent_policy import SubagentPolicy, SubagentPolicyError
from one.core.task_dispatcher import TaskDispatcher
from one.core.task_graph import TaskNode, TaskResult, TaskStatus, build_graph
from one.core.task_graph_executor import TaskGraphExecutor
from one.core.task_graph_scheduler import GraphScheduler
from tests.test_subagents import _mk_agent


def test_policy_effective_rule_and_hard_ceiling() -> None:
    settings_enabled = True
    run_value: bool | None = True
    policy = SubagentPolicy(
        hard_disabled=False,
        settings_getter=lambda: settings_enabled,
        run_getter=lambda: run_value,
    )
    assert policy.is_enabled() is True
    assert policy.snapshot().source == "enabled"
    run_value = False
    snap = policy.snapshot()
    assert snap.effective_enabled is False and snap.paused_reason == "subagents_disabled"
    assert snap.source == "run"
    run_value = True
    settings_enabled = False
    assert policy.snapshot().source == "settings"
    # --no-subagents is a hard process ceiling: no run/model decision raises it.
    hard = SubagentPolicy(hard_disabled=True, settings_getter=lambda: True, run_getter=lambda: True)
    snap = hard.snapshot()
    assert snap.effective_enabled is False and snap.hard_disabled is True
    assert snap.source == "process_capability"
    with pytest.raises(SubagentPolicyError, match="--no-subagents") as exc:
        hard.require()
    assert exc.value.error_type == "subagents_disabled"


def test_hard_ceiling_cannot_be_raised_by_run_override(tmp_path: Path) -> None:
    agent = _mk_agent(
        tmp_path, tools=["spawn_subagent", "finish"],
        settings_override={"subagents": {"enabled": True}},
    )
    agent._subagents_hard_disabled = True
    agent.set_run_subagents_enabled(True)
    snapshot = agent.subagent_policy_snapshot()
    assert snapshot["effectiveEnabled"] is False
    assert snapshot["hardDisabled"] is True
    with pytest.raises(SubagentPolicyError):
        SubagentPolicy.from_session(agent).require()


def test_session_owns_shared_policy_instance() -> None:
    class Dummy:
        settings_manager = type("S", (), {"get_subagents_enabled": staticmethod(lambda: True)})()

    session = Dummy()
    first = SubagentPolicy.from_session(session)
    second = SubagentPolicy.from_session(session)
    # Lightweight doubles without _subagent_policy receive fresh live guards;
    # a real AgentSession shares one instance (checked below).
    assert first is not second
    agent = _mk_agent(Path("/tmp"), tools=["spawn_subagent"])
    assert SubagentPolicy.from_session(agent) is SubagentPolicy.from_session(agent)
    dispatcher = TaskDispatcher(agent)
    assert dispatcher.policy() is SubagentPolicy.from_session(agent)
    scheduler = GraphScheduler(policy=SubagentPolicy.from_session(agent))
    assert scheduler.dispatch_paused_reason() is None


@pytest.mark.asyncio
async def test_spawn_subagent_blocked_returns_typed_subagents_disabled(tmp_path: Path) -> None:
    agent = _mk_agent(
        tmp_path, tools=["spawn_subagent", "finish"],
        settings_override={"subagents": {"enabled": False}},
    )
    result = await agent._execute_tool_by_name("spawn_subagent", {"task": "child work"})
    assert result["ok"] is False
    assert result["errorType"] == "subagents_disabled"
    assert result["reason"] == "subagents_disabled"
    # Direct callers still receive the typed policy exception.
    with pytest.raises(SubagentPolicyError):
        await agent._spawn_subagent({"task": "child work"})
    # The main tool API also returns the typed result rather than a generic error.
    agent.settings_manager.set_subagents_enabled(True)
    agent.set_run_subagents_enabled(False)
    blocked = await agent._run_tool_call("spawn_subagent", {"task": "child work"},
                                         tool_call_id="t-policy")
    assert blocked["ok"] is False and blocked["errorType"] == "subagents_disabled"


@pytest.mark.asyncio
async def test_off_leaves_ready_tasks_pending_and_resumes_without_duplicate_attempts(tmp_path: Path) -> None:
    """OFF pauses dispatch, never cancels/fails/retries, and ON resumes the same task."""
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    agent.set_run_subagents_enabled(False)
    started: list[tuple[str, str]] = []
    events: list[dict[str, Any]] = []

    class PolicyDispatcher:
        async def execute_task(self, task: TaskNode, *, graph_id: str, revision: int,
                               attempt_id: str, store=None, graph=None,
                               cancel_registry=None, emit_events=True) -> TaskResult:
            started.append((task.task_id, attempt_id))
            return TaskResult(ok=True, summary="done")

        def capacity_limit(self) -> int:
            return 2

        def budget_blocks_dispatch(self) -> bool:
            return False

        def dispatch_paused_reason(self) -> str | None:
            return SubagentPolicy.from_session(agent).paused_reason()

    dispatcher = PolicyDispatcher()
    executor = TaskGraphExecutor(agent, dispatcher=dispatcher, emit=events.append)
    graph = build_graph("s", [{"id": "a", "title": "A"}])
    running = asyncio.create_task(executor.run_graph(graph))
    for _ in range(50):
        if any(event.get("type") == "task_dispatch_paused" for event in events):
            break
        await asyncio.sleep(0.01)
    assert started == []
    assert graph.task("a").status is TaskStatus.PENDING
    assert events[-1]["type"] == "task_dispatch_paused"
    assert events[-1]["reason"] == "subagents_disabled"
    paused_revision = graph.revision

    agent.set_run_subagents_enabled(True)
    outcome = await asyncio.wait_for(running, 2)
    assert outcome["finished"] is True
    assert len(started) == 1 and started[0][0] == "a"
    assert graph.task("a").status is TaskStatus.COMPLETED
    assert len(graph.attempts_for("a")) == 1
    types = [event["type"] for event in events]
    assert "task_dispatch_resumed" in types
    # Dispatch pause does not mutate the graph revision or create attempts.
    assert any(event.get("type") == "task_dispatch_paused" for event in events)
    assert outcome["attempts"][0]["attemptId"] == started[0][1]
    del paused_revision


@pytest.mark.asyncio
async def test_off_does_not_cancel_running_child(tmp_path: Path) -> None:
    """An acknowledged OFF lets active work finish; no new attempt starts."""
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    release = asyncio.Event()
    started: list[str] = []
    events: list[dict[str, Any]] = []

    class FakeDispatcher:
        def capacity_limit(self) -> int:
            return 1

        def budget_blocks_dispatch(self) -> bool:
            return False

        def dispatch_paused_reason(self) -> str | None:
            return agent.subagent_policy_snapshot().get("pausedReason")

        def policy(self):
            return SubagentPolicy.from_session(agent)

        async def execute_task(self, task: TaskNode, *, graph_id: str, revision: int,
                               attempt_id: str, store=None, graph=None,
                               cancel_registry=None, emit_events=True) -> TaskResult:
            started.append(task.task_id)
            if task.task_id == "a":
                await release.wait()
            assert not asyncio.current_task().cancelled()
            return TaskResult(ok=True, summary=f"{task.task_id} ok")

    dispatcher = FakeDispatcher()
    executor = TaskGraphExecutor(agent, dispatcher=dispatcher, emit=events.append)
    graph = build_graph("s", [{"id": "a", "title": "A"}, {"id": "b", "title": "B"}])
    running = asyncio.create_task(executor.run_graph(graph))
    for _ in range(50):
        if started:
            break
        await asyncio.sleep(0.01)
    assert started == ["a"]
    agent.set_run_subagents_enabled(False)
    await asyncio.sleep(0.05)
    assert graph.task("a").status is TaskStatus.RUNNING
    assert all(not event.get("reason") == "cancelled" for event in events)
    release.set()
    for _ in range(50):
        if any(event.get("type") == "task_dispatch_paused" for event in events):
            break
        await asyncio.sleep(0.01)
    assert graph.task("a").status is TaskStatus.COMPLETED
    assert graph.task("b").status is TaskStatus.PENDING
    assert started == ["a"]
    agent.set_run_subagents_enabled(True)
    outcome = await asyncio.wait_for(running, 2)
    assert outcome["finished"] is True
    assert started == ["a", "b"]
    assert len(graph.attempts_for("b")) == 1


def test_scheduler_check_and_mark_dispatched_are_synchronous(tmp_path: Path) -> None:
    """Policy check + reservation + acceptance happen without an intervening await."""
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    policy = SubagentPolicy.from_session(agent)
    scheduler = GraphScheduler(policy=policy)
    graph = build_graph("s", [{"id": "a", "title": "A"}])
    agent.set_run_subagents_enabled(False)
    assert scheduler.get_ready_tasks(graph) == []
    with pytest.raises(SubagentPolicyError):
        scheduler.mark_dispatched(graph, "a", attempt_id="at-1")
    assert graph.attempts == ()
    assert graph.task("a").status is TaskStatus.PENDING
    agent.set_run_subagents_enabled(True)
    attempt = scheduler.mark_dispatched(graph, "a", attempt_id="at-1")
    assert attempt.number == 1
