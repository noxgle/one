"""Event-driven Task DAG execution, retries, replan and RunContext mapping."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from one.core.run_context import NodeState, RunContext, RunLimits
from one.core.task_dispatcher import TaskDispatcher
from one.core.task_graph import (
    TaskNode,
    TaskResult,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_executor import TaskGraphExecutor, apply_replan
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import GraphValidationError
from tests.test_subagents import _mk_agent, _Provider


class _FakeDispatcher:
    """Deterministic scripted dispatcher: each task maps to a factory."""

    def __init__(self, parent: Any, behavior: dict[str, Any]) -> None:
        self.parent = parent
        self.behavior = behavior
        self.started: list[tuple[str, str]] = []
        self.active = 0
        self.max_active = 0
        self.gates: dict[str, asyncio.Event] = {}

    async def execute_task(self, task: TaskNode, *, graph_id: str, revision: int,
                           attempt_id: str, store=None, graph=None, cancel_registry=None,
                           emit_events=True) -> TaskResult:
        self.started.append((task.task_id, attempt_id))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            gate = self.behavior.get(task.task_id)
            if callable(gate):
                candidate = gate(task, attempt_id)
                result = await candidate if inspect.isawaitable(candidate) else candidate
            else:
                result = gate if isinstance(gate, TaskResult) else TaskResult(ok=True, summary=f"{task.task_id} done")
            return result
        finally:
            self.active -= 1

    def capacity_limit(self) -> int:
        return 2

    def budget_blocks_dispatch(self) -> bool:
        return False

    def dispatch_paused_reason(self) -> str | None:
        return None


@pytest.mark.asyncio
async def test_event_driven_parallel_fanout_and_dependency_order() -> None:
    parent = object()
    started_order: list[str] = []
    gates: dict[str, asyncio.Event] = {name: asyncio.Event() for name in ("t1", "t2")}
    finished: dict[str, TaskResult] = {}

    async def run(task: TaskNode, attempt_id: str) -> TaskResult:
        started_order.append(task.task_id)
        if task.task_id in gates:
            await gates[task.task_id].wait()
        return TaskResult(ok=True, summary=f"{task.task_id} ok")

    dispatcher = _FakeDispatcher(parent, {"t1": run, "t2": run, "t3": run, "t4": run})
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher)
    graph = build_graph("s1", [
        {"id": "t1", "title": "T1", "description": "t1"},
        {"id": "t2", "title": "T2", "description": "t2"},
        {"id": "t3", "title": "T3", "description": "t3", "dependsOn": ["t1", "t2"]},
        {"id": "t4", "title": "T4", "description": "t4", "dependsOn": ["t3"]},
    ])
    task = asyncio.create_task(executor.run_graph(graph, max_concurrent=2))
    for _ in range(20):
        if len(started_order) >= 2:
            break
        await asyncio.sleep(0.01)
    assert sorted(started_order) == ["t1", "t2"]
    # Only t1 finishes: t3 must NOT start before t2 completes.
    gates["t1"].set()
    await asyncio.sleep(0.05)
    assert "t3" not in started_order
    # t3 must start as soon as t2 finishes, without waiting for anything else.
    gates["t2"].set()
    await asyncio.sleep(0.05)
    assert "t3" in started_order
    result = await asyncio.wait_for(task, 2)
    assert started_order == ["t1", "t2", "t3", "t4"]
    assert result["finished"] is True
    assert result["statusCounts"] == {"completed": 4}
    assert len(result["attempts"]) == 4
    assert all(a["status"] == "completed" for a in result["attempts"])
    assert dispatcher.max_active <= 2


@pytest.mark.asyncio
async def test_independent_branch_does_not_wait_for_slow_branch() -> None:
    parent = object()
    release_slow = asyncio.Event()
    started: list[str] = []

    async def run(task: TaskNode, attempt_id: str) -> TaskResult:
        started.append(task.task_id)
        if task.task_id == "slow":
            await release_slow.wait()
        return TaskResult(ok=True, summary=task.task_id)

    dispatcher = _FakeDispatcher(parent, {name: run for name in ("slow", "fast", "after_fast")})
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher)
    graph = build_graph("s", [
        {"id": "slow", "title": "Slow", "description": "slow"},
        {"id": "fast", "title": "Fast", "description": "fast"},
        {"id": "after_fast", "title": "After", "description": "after_fast", "dependsOn": ["fast"]},
    ])
    running = asyncio.create_task(executor.run_graph(graph))
    for _ in range(50):
        if "after_fast" in started:
            break
        await asyncio.sleep(0.01)
    assert "after_fast" in started, "fast branch must not wait for the slow independent branch"
    assert graph.task("after_fast").status is TaskStatus.COMPLETED
    assert graph.task("slow").status is TaskStatus.RUNNING
    release_slow.set()
    outcome = await asyncio.wait_for(running, 2)
    assert outcome["finished"] is True


@pytest.mark.asyncio
async def test_failure_blocks_dependents_and_retry_uses_new_attempt_id() -> None:
    parent = object()
    attempts_seen: list[str] = []
    calls = 0

    async def flaky(task: TaskNode, attempt_id: str) -> TaskResult:
        nonlocal calls
        attempts_seen.append(attempt_id)
        calls += 1
        if calls == 1:
            return TaskResult(ok=False, error_summary="transient", external_state="known")
        return TaskResult(ok=True, summary="recovered")

    async def failing(task: TaskNode, attempt_id: str) -> TaskResult:
        return TaskResult(ok=False, error_summary="permanent", external_state="known")

    dispatcher = _FakeDispatcher(parent, {"flaky": flaky, "down": failing,
                                          "after": lambda t, a: None})
    dispatcher.behavior["after"] = lambda t, a: TaskResult(ok=True, summary="after")
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher)
    graph = build_graph("s", [
        {"id": "flaky", "title": "Flaky", "description": "flaky", "maxAttempts": 2},
        {"id": "down", "title": "Down", "description": "down"},
        {"id": "after", "title": "After", "description": "after", "dependsOn": ["down"]},
        {"id": "independent", "title": "Independent", "description": "independent", "dependsOn": ["flaky"]},
    ])
    outcome = await executor.run_graph(graph)
    assert len(attempts_seen) == 2
    assert attempts_seen[0] != attempts_seen[1]
    assert graph.task("flaky").status is TaskStatus.COMPLETED
    assert graph.task("down").status is TaskStatus.FAILED
    assert graph.task("after").status is TaskStatus.PENDING
    assert outcome["states"]["after"]["derived"] == "blocked_by_failure"
    assert graph.task("independent").status is TaskStatus.COMPLETED
    assert len(graph.attempts_for("flaky")) == 2
    assert graph.attempts_for("flaky")[0].attempt_id != graph.attempts_for("flaky")[1].attempt_id


@pytest.mark.asyncio
async def test_unknown_external_state_not_retried_and_persisted(tmp_path: Path) -> None:
    parent = object()
    calls = 0

    async def unknown(task: TaskNode, attempt_id: str) -> TaskResult:
        nonlocal calls
        calls += 1
        return TaskResult(ok=False, error_summary="lost", external_state="unknown", timed_out=True)

    dispatcher = _FakeDispatcher(parent, {"lost": unknown})
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    graph = build_graph("s", [{"id": "lost", "title": "Lost", "description": "lost", "maxAttempts": 3}])
    executor = TaskGraphExecutor(parent, store=store, dispatcher=dispatcher)
    outcome = await executor.run_graph(graph)
    assert calls == 1
    assert graph.task("lost").status is TaskStatus.INTERRUPTED
    assert graph.attempts_for("lost")[0].external_state == "unknown"
    loaded = store.load_graph(graph.graph_id)
    assert loaded is not None
    assert loaded.task("lost").status is TaskStatus.INTERRUPTED
    assert outcome["finished"] is True


@pytest.mark.asyncio
async def test_replan_adds_task_and_rejects_active_changes(tmp_path: Path) -> None:
    parent = object()
    release = asyncio.Event()
    started: list[str] = []

    async def run(task: TaskNode, attempt_id: str) -> TaskResult:
        started.append(task.task_id)
        if task.task_id == "a":
            await release.wait()
        return TaskResult(ok=True, summary=task.task_id)

    dispatcher = _FakeDispatcher(parent, {"a": run, "b": run, "c": run})
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])
    executor = TaskGraphExecutor(parent, store=store, dispatcher=dispatcher)
    running = asyncio.create_task(executor.run_graph(graph, max_concurrent=1))
    for _ in range(50):
        if started:
            break
        await asyncio.sleep(0.01)
    running_graph = store.load_graph(graph.graph_id)
    assert running_graph is not None
    assert running_graph.task("a").status is TaskStatus.RUNNING
    # Active task cannot be changed or removed by replan.
    with pytest.raises(GraphValidationError, match="active|completed"):
        apply_replan(running_graph, remove_tasks=["a"])
    with pytest.raises(GraphValidationError, match="active|completed"):
        apply_replan(running_graph, update_tasks=[{"id": "a", "title": "Changed", "description": "a"}])
    release.set()
    await asyncio.wait_for(running, 2)
    completed_graph = store.load_graph(graph.graph_id)
    assert completed_graph is not None
    assert completed_graph.task("a").status is TaskStatus.COMPLETED
    # Completed task cannot be changed or removed by replan.
    with pytest.raises(GraphValidationError, match="active|completed"):
        apply_replan(completed_graph, remove_tasks=["a"])
    # A new task depending on the pending tail is a legal replan; completed tasks are kept.
    replanned = apply_replan(completed_graph, add_tasks=[
        {"id": "c", "title": "C", "description": "c", "dependsOn": ["b"]},
    ])
    assert replanned.revision == completed_graph.revision + 1
    store.save_graph(replanned)
    assert store.load_graph(graph.graph_id).revision == replanned.revision
    # Resume the replanned graph from the store: completed tasks are not rerun.
    resumed = store.load_graph(graph.graph_id)
    dispatcher.started.clear()
    dispatcher.behavior["c"] = lambda t, a: TaskResult(ok=True, summary="c done")
    result = await TaskGraphExecutor(parent, store=store, dispatcher=dispatcher).run_graph(resumed)
    assert [item[0] for item in dispatcher.started] == ["c"]
    assert result["statusCounts"] == {"completed": 3}


@pytest.mark.asyncio
async def test_dispatcher_maps_attempt_to_run_context_node_and_session(tmp_path: Path) -> None:
    """T010: attempt -> run_node_id -> session_id through the real subagent lifecycle."""
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([
        json.dumps({"tool": "finish", "args": {"summary": "task done", "goal_success": True}}),
    ])}
    context = RunContext(agent.session_id, RunLimits(max_active_subagents=2))
    context.start(context.root_id)
    agent._run_context = context
    agent._run_node_id = context.root_id
    graph = build_graph(agent.session_id, [{"id": "t1", "title": "Task 1", "description": "t1", "maxAttempts": 1}])
    dispatcher = TaskDispatcher(agent)
    node = graph.task("t1")
    attempt_id = "attempt-1"
    attempt = dispatcher.scheduler.mark_dispatched(graph, "t1", attempt_id=attempt_id)
    result = await dispatcher.execute_task(node, graph_id=graph.graph_id, revision=graph.revision,
                                           attempt_id=attempt_id)
    outcome = dispatcher.scheduler.apply_result(graph, attempt_id, result)
    assert outcome["applied"] is True and outcome["status"] == "completed"
    finalized = graph.attempt(attempt_id)
    assert finalized.run_node_id is not None
    assert finalized.session_id is not None
    assert finalized.run_node_id != finalized.session_id
    run_node = context.node(finalized.run_node_id)
    assert run_node.parent_node_id == context.root_id
    assert run_node.session_id == finalized.session_id
    assert run_node.state is NodeState.COMPLETED
    assert finalized.summary == "task done"
    assert attempt.attempt_id == finalized.attempt_id
    # No task-to-task edges in RunContext.
    assert len(context._nodes) == 2


@pytest.mark.asyncio
async def test_failure_chain_finishes_without_internal_error() -> None:
    parent = object()
    dispatcher = _FakeDispatcher(parent, {
        "a": lambda t, a: TaskResult(ok=False, error_summary="boom", external_state="known"),
        "b": lambda t, a: TaskResult(ok=True, summary="b"),
        "c": lambda t, a: TaskResult(ok=True, summary="c"),
    })
    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "description": "c", "dependsOn": ["b"]},
    ])
    outcome = await TaskGraphExecutor(parent, dispatcher=dispatcher).run_graph(graph)
    assert outcome["finished"] is True
    assert outcome["states"]["b"]["derived"] == "blocked_by_failure"
    assert outcome["states"]["c"]["derived"] == "blocked_by_failure"
    assert outcome["statusCounts"] == {"failed": 1, "pending": 2}
    assert [item[0] for item in dispatcher.started] == ["a"]


@pytest.mark.asyncio
async def test_run_graph_timeout_marks_active_tasks_terminal() -> None:
    """M5: timeout cancels active work and leaves no RUNNING task/attempt."""
    parent = object()
    started = asyncio.Event()

    async def hang(task: TaskNode, attempt_id: str) -> TaskResult:
        started.set()
        await asyncio.sleep(60)
        return TaskResult(ok=True)

    dispatcher = _FakeDispatcher(parent, {"a": hang, "b": lambda t, a: TaskResult(ok=True)})
    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])
    outcome = await asyncio.wait_for(
        TaskGraphExecutor(parent, dispatcher=dispatcher).run_graph(graph, timeout=0.05), 2,
    )
    assert outcome["finished"] is True
    assert outcome["statusCounts"].get("running") is None
    assert graph.task("a").status is TaskStatus.INTERRUPTED
    assert graph.task("b").status is TaskStatus.CANCELLED
    assert all(attempt.status is not TaskStatus.RUNNING for attempt in graph.attempts)


@pytest.mark.asyncio
async def test_dispatcher_cancel_joins_child_and_emits_terminal_event(tmp_path: Path) -> None:
    """M3/M4: cancellation cancels and joins the child task, with one terminal event."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    events: list[dict[str, Any]] = []
    cancelled_seen = asyncio.Event()
    started = asyncio.Event()

    async def hanging_run_subagent(*args: Any, **kwargs: Any) -> dict[str, Any]:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled_seen.set()
            raise
        return {"ok": True, "finished": True, "goalSuccess": True, "summary": "late"}

    agent._run_subagent = hanging_run_subagent  # type: ignore[method-assign]
    dispatcher = TaskDispatcher(agent, emit=events.append)
    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a"}])
    dispatcher.scheduler.mark_dispatched(graph, "a", attempt_id="at-1")
    registry: dict[str, asyncio.Task[Any]] = {}
    handle = asyncio.create_task(dispatcher.execute_task(
        graph.task("a"), graph_id=graph.graph_id, revision=graph.revision,
        attempt_id="at-1", graph=graph, cancel_registry=registry,
    ))
    for _ in range(50):
        if "at-1" in registry and started.is_set():
            break
        await asyncio.sleep(0.01)
    assert "at-1" in registry
    registry["at-1"].cancel()
    result = await asyncio.wait_for(handle, 2)
    assert result.cancelled is True
    assert cancelled_seen.is_set()
    types = [event["type"] for event in events if event.get("attemptId") == "at-1"]
    assert types == ["task_started", "task_interrupted"]
    assert events[-1]["reason"] == "cancelled"


def test_replan_add_task_keeps_all_dependencies_and_validates_update_fields() -> None:
    """M6: every dependsOn edge survives; unsupported update fields/taskId changes fail."""
    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a"}, {"id": "b", "title": "B", "description": "b"}])
    replanned = apply_replan(graph, add_tasks=[
        {"id": "c", "title": "C", "description": "c", "dependsOn": ["a", "b"]},
    ])
    edges = {(dep.task_id, dep.depends_on) for dep in replanned.dependencies}
    assert ("c", "a") in edges and ("c", "b") in edges
    with pytest.raises(GraphValidationError, match="unsupported fields"):
        apply_replan(graph, update_tasks=[{"id": "a", "status": "completed"}])
    with pytest.raises(GraphValidationError, match="taskId"):
        apply_replan(graph, update_tasks=[{"id": "a", "taskId": "b", "title": "X"}])


@pytest.mark.asyncio
async def test_failed_dependency_runs_compensation_task_and_skips_success_dependents() -> None:
    """T028: `failed` condition drives cleanup/compensation; success dependents stay blocked."""
    parent = object()
    dispatcher = _FakeDispatcher(parent, {
        "deploy": TaskResult(ok=False, error_summary="deploy failed"),
        "cleanup": TaskResult(ok=True, summary="rolled back"),
        "notify": TaskResult(ok=True, summary="should not run"),
    })
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher)
    graph = build_graph("s1", [
        {"id": "deploy", "title": "Deploy", "description": "deploy"},
        {"id": "cleanup", "title": "Cleanup", "description": "cleanup",
         "dependsOn": [{"dependsOn": "deploy", "condition": "failed"}]},
        {"id": "notify", "title": "Notify", "description": "notify", "dependsOn": ["deploy"]},
    ])
    events: list[dict[str, Any]] = []
    executor.emit = events.append
    result = await asyncio.wait_for(executor.run_graph(graph), 3)
    started = [task_id for task_id, _attempt in dispatcher.started]
    assert started == ["deploy", "cleanup"]
    assert result["finished"] is True
    assert result["states"]["deploy"]["derived"] == "failed"
    assert result["states"]["cleanup"]["status"] == "completed"
    assert result["states"]["notify"]["derived"] == "blocked_by_failure"
    assert any(event["type"] == "task_completed" and event["taskId"] == "cleanup" for event in events)


@pytest.mark.asyncio
async def test_retry_backoff_waits_before_redispatch() -> None:
    """T028: a failed attempt with retryBackoffSec is not dispatched until the deadline."""
    parent = object()
    dispatcher = _FakeDispatcher(parent, {})
    attempts: list[str] = []

    def flaky(task: TaskNode, attempt_id: str) -> TaskResult:
        attempts.append(attempt_id)
        if len(attempts) == 1:
            return TaskResult(ok=False, error_summary="transient")
        return TaskResult(ok=True, summary="recovered")

    dispatcher.behavior = {"flaky": flaky}
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher)
    graph = build_graph("s1", [
        {"id": "flaky", "title": "Flaky", "description": "flaky", "maxAttempts": 2, "retryBackoffSec": 1},
    ])
    result = await asyncio.wait_for(executor.run_graph(graph), 5)
    assert result["finished"] is True
    assert result["statusCounts"] == {"completed": 1}
    assert len(attempts) == 2 and attempts[0] != attempts[1]
    attempt1, attempt2 = graph.attempts_for("flaky")
    assert attempt1.status is TaskStatus.FAILED
    assert attempt2.started_at - attempt1.ended_at >= 0.9


@pytest.mark.asyncio
async def test_failed_condition_successor_is_finished_without_deadlock(tmp_path: Path) -> None:
    """T041/T048: a condition-blocked chain ends the executor run without RuntimeError."""
    parent = object()
    dispatcher = _FakeDispatcher(parent, {})
    events: list[dict[str, Any]] = []
    executor = TaskGraphExecutor(parent, dispatcher=dispatcher, emit=events.append)
    graph = build_graph("s1", [
        {"id": "main", "title": "Main", "description": "main"},
        {"id": "cleanup", "title": "Cleanup", "description": "cleanup", "dependsOn": [{"dependsOn": "main", "condition": "failed"}]},
        {"id": "after", "title": "After", "description": "after", "dependsOn": ["cleanup"]},
    ])
    result = await asyncio.wait_for(executor.run_graph(graph), 3)
    assert result["finished"] is True
    assert result["states"]["main"]["status"] == "completed"
    assert result["states"]["cleanup"]["derived"] == "blocked_by_condition"
    assert result["states"]["after"]["derived"] == "blocked_by_condition"
    assert result["statusCounts"] == {"completed": 1, "pending": 2}
    assert [item[0] for item in dispatcher.started] == ["main"]
    assert any(event["type"] == "task_blocked" and event["taskId"] == "cleanup" for event in events)


@pytest.mark.asyncio
async def test_resume_after_run_graph_ends_creates_new_attempt(tmp_path: Path) -> None:
    """T041 / P9-001: resume_task after the original run must really dispatch a new attempt.

    Today the service persists the pending status and reports willDispatch=True while
    no executor is alive, so no TaskAttempt is created and no subagent runs.
    """

    from one.core.agent_session import AgentSession
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph, resume_task
    from tests.test_subagents import _mk_agent, _Provider

    agent: AgentSession = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "hello"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([
        json.dumps({"tool": "finish", "args": {"summary": "deploy recovered", "goal_success": True}}),
    ])}
    graph = create_task_graph(agent, [
        {"id": "deploy", "title": "Deploy", "description": "Run deploy", "maxAttempts": 1},
    ])
    store = manager.task_graph_store()
    task = graph.task("deploy")
    failed = type(graph).from_dict({
        **graph.to_dict(),
        "tasks": [{**task.to_dict(), "status": "failed", "externalState": "known",
                   "errorSummary": "previous deploy failed"}],
        "attempts": [{"attemptId": "at-old", "taskId": "deploy", "number": 1,
                      "status": "failed", "externalState": "known",
                      "summary": "", "errorSummary": "previous deploy failed",
                      "errorType": "ProviderError"}],
    })
    store.save_graph(failed)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    outcome = await resume_task(agent, graph.graph_id, "deploy", resume_id="resume-1")
    assert outcome["accepted"] is True
    # T050 contract: scheduled/dispatched are explicit booleans and must be true
    # because a real new attempt is dispatched after the run ended.
    assert outcome.get("scheduled") is True, outcome
    assert outcome.get("dispatched") is True, outcome
    # The resumed task gets a brand-new attempt and the old trace is preserved.
    for _ in range(200):
        stored = load_task_graph(agent, graph.graph_id)
        assert stored is not None
        if stored.task("deploy").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    assert stored.task("deploy").status is TaskStatus.COMPLETED
    attempts = stored.attempts_for("deploy")
    assert len(attempts) == 2
    assert attempts[0].attempt_id == "at-old" and attempts[0].status is TaskStatus.FAILED
    assert attempts[1].status is TaskStatus.COMPLETED and attempts[1].attempt_id != "at-old"
    assert any(event.get("type") == "task_resumed" for event in events)
    assert any(event.get("type") == "task_started" and event.get("taskId") == "deploy" for event in events)


@pytest.mark.asyncio
async def test_resume_under_disabled_policy_never_claims_dispatch(tmp_path: Path) -> None:
    """T054: SubagentPolicy OFF accepts the resume but never fakes a dispatch."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph, resume_task
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "hello"})
    manager.ensure_run_session()
    agent.session_manager = manager
    graph = create_task_graph(agent, [{"id": "deploy", "title": "Deploy", "description": "deploy", "maxAttempts": 1}])
    store = manager.task_graph_store()
    task = graph.task("deploy")
    store.save_graph(type(graph).from_dict({
        **graph.to_dict(),
        "tasks": [{**task.to_dict(), "status": "failed", "externalState": "known"}],
        "attempts": [{"attemptId": "at-old", "taskId": "deploy", "number": 1,
                      "status": "failed", "externalState": "known",
                      "summary": "", "errorSummary": "boom", "errorType": "ProviderError"}],
    }))
    agent.settings_manager.set_subagents_enabled(False)
    agent.notify_subagent_policy_changed()

    outcome = await resume_task(agent, graph.graph_id, "deploy", resume_id="off-1")
    assert outcome["accepted"] is True
    assert outcome["scheduled"] is False
    assert outcome["dispatched"] is False
    assert outcome["willDispatch"] is False
    assert outcome["reason"] == "subagents_disabled"
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    # The request was persisted, but no attempt was created while OFF.
    assert stored.task("deploy").status is TaskStatus.PENDING
    assert len(stored.attempts_for("deploy")) == 1


@pytest.mark.asyncio
async def test_resume_after_restart_uses_manager_and_same_key_is_not_duplicated(tmp_path: Path) -> None:
    """T053: resume needs no previous executor; same resumeId never creates two attempts."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph, resume_task
    from tests.test_subagents import _mk_agent, _Provider

    def _agent(provider: Any):
        agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
        manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
        manager.append_message({"role": "user", "content": "hello"})
        manager.ensure_run_session()
        agent.session_manager = manager
        agent.providers = {"openai": provider}
        return agent, manager

    first, manager = _agent(_Provider([]))
    graph = create_task_graph(first, [{"id": "deploy", "title": "Deploy", "description": "deploy", "maxAttempts": 1}])
    store = manager.task_graph_store()
    task = graph.task("deploy")
    # Simulate a crash: leftover running attempt recovered as interrupted/unknown.
    store.save_graph(type(graph).from_dict({
        **graph.to_dict(),
        "tasks": [{**task.to_dict(), "status": "running"}],
        "attempts": [{"attemptId": "at-crash", "taskId": "deploy", "number": 1,
                      "status": "running", "externalState": "none",
                      "summary": "", "errorSummary": ""}],
    }))
    store.recover_interrupted(graph.graph_id)

    # "Restart": same persisted sidecar, but no previous executor/manager
    # instance survives the process restart.
    second = first
    manager2 = manager
    first._task_graph_executor = None  # noqa: SLF001
    first._task_graph_execution_manager = None  # noqa: SLF001
    first.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "recovered", "goal_success": True}}),
    ])}
    recovered = load_task_graph(second, graph.graph_id)
    assert recovered is not None
    assert recovered.task("deploy").status is TaskStatus.INTERRUPTED
    assert recovered.task("deploy").external_state == "unknown"

    # Unknown external state is still refused after a restart.
    refused = await resume_task(second, graph.graph_id, "deploy", resume_id="after-restart")
    assert refused["accepted"] is False
    assert refused["reason"] == "external_state_unknown"

    # A safely terminated task resumes through the fresh manager, without any
    # previous executor instance.
    safe = load_task_graph(second, graph.graph_id)
    assert safe is not None
    safe = type(safe).from_dict({
        **safe.to_dict(),
        "tasks": [{**safe.task("deploy").to_dict(), "status": "failed", "externalState": "known"}],
        "attempts": [{"attemptId": "at-crash", "taskId": "deploy", "number": 1,
                      "status": "failed", "externalState": "known",
                      "summary": "", "errorSummary": "known failure"}],
    })
    manager2.task_graph_store().save_graph(safe)
    outcome = await resume_task(second, graph.graph_id, "deploy", resume_id="retry-1")
    assert outcome["accepted"] is True and outcome["scheduled"] is True
    assert outcome["dispatched"] is True
    for _ in range(100):
        stored = load_task_graph(second, graph.graph_id)
        if stored is not None and stored.task("deploy").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    stored = load_task_graph(second, graph.graph_id)
    assert stored is not None and stored.task("deploy").status is TaskStatus.COMPLETED
    attempts = stored.attempts_for("deploy")
    assert [a.attempt_id for a in attempts][0] == "at-crash"
    assert len({a.attempt_id for a in attempts}) == len(attempts) == 2

    # Replaying the same resumeId is idempotent and creates no third attempt.
    again = await resume_task(second, graph.graph_id, "deploy", resume_id="retry-1")
    assert again["accepted"] is True and again["idempotent"] is True
    assert again["dispatched"] is False
    await asyncio.sleep(0.1)
    final = load_task_graph(second, graph.graph_id)
    assert final is not None
    assert len(final.attempts_for("deploy")) == 2


# ── Runda 2 / ADR-012: dispatched correlated with the resumed task_id ─────


def _failed_graph(agent: Any, tasks: list[dict[str, Any]], attempts: list[dict[str, Any]],
                  dependencies: list[dict[str, Any]] | None = None) -> Any:
    """Persist a graph whose tasks already carry terminal/pending states.

    ``tasks`` are stored-shape dicts (``taskId``/``status``/...); the creation
    call gets the minimal plan shape so limits/validation still apply.
    """
    from one.core.task_graph import TaskGraph
    from one.core.task_graph_service import create_task_graph

    specs = [{"id": task.get("taskId") or task.get("id"),
              "title": task.get("title") or task.get("taskId") or task.get("id"),
              "description": task.get("description") or task.get("title") or "task"}
             for task in tasks]
    stored = [{**task, "taskId": task.get("taskId") or task.get("id")} for task in tasks]
    graph = create_task_graph(agent, specs, dependencies=dependencies)
    store = agent.session_manager.task_graph_store()
    store.save_graph(TaskGraph.from_dict({
        **graph.to_dict(), "tasks": stored, "attempts": attempts,
    }))
    return graph


def _deploy_session(tmp_path: Path, provider_calls: int = 0, *,
                    graph_tools: bool = False) -> Any:
    import json as _json

    from one.core.session_manager import SessionManager
    from tests.test_subagents import _mk_agent, _Provider

    tools = ["spawn_subagent", "finish"]
    if graph_tools:
        tools += ["task_graph_create", "task_graph_status", "task_graph_replan"]
    agent = _mk_agent(tmp_path, tools=tools)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "hello"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "ok", "goal_success": True}})
    ] * max(1, provider_calls))}
    return agent


@pytest.mark.asyncio
async def test_resume_dispatched_ignores_dispatch_of_other_task(tmp_path: Path) -> None:
    """T066/T067: dispatching another task must not report B as dispatched."""
    from one.core.task_graph import TaskGraph, build_graph
    from one.core.task_graph_execution_manager import TaskGraphExecutionManager

    agent = _deploy_session(tmp_path)
    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a"}, {"id": "b", "title": "B", "description": "b"}])
    store = agent.session_manager.task_graph_store()
    store.save_graph(TaskGraph.from_dict({
        **graph.to_dict(),
        "tasks": [{"taskId": "a", "title": "A", "status": "failed", "externalState": "known"},
                  {"taskId": "b", "title": "B", "status": "failed", "externalState": "known"}],
        "attempts": [{"attemptId": "old-a", "taskId": "a", "number": 1, "status": "failed",
                      "externalState": "known", "summary": "", "errorSummary": "x"},
                     {"attemptId": "old-b", "taskId": "b", "number": 1, "status": "failed",
                      "externalState": "known", "summary": "", "errorSummary": "x"}],
    }))
    manager = TaskGraphExecutionManager(agent)
    persisted = store.load_graph(graph.graph_id)
    assert persisted is not None

    async def fake_run(g: Any, *, on_dispatch: Any = None,
                       on_task_result: Any = None) -> dict[str, Any]:
        # Only task A is (re)dispatched; B never gets a new attempt.
        if on_dispatch is not None:
            on_dispatch(g.graph_id, "a", "new-a")
        return {}

    agent._run_graph_lifecycle = fake_run  # type: ignore[method-assign]
    outcome = await manager.start(persisted, target_task_id="b",
                                  baseline={"old-b"}, resume_id="r-b")
    assert outcome["scheduled"] is True
    assert outcome["dispatched"] is False
    assert outcome["reason"] == "no_dispatch"
    assert not any(a.attempt_id == "new-a" for a in [])  # no phantom attempt for B
    final = store.load_graph(graph.graph_id)
    assert final is not None
    assert [a.attempt_id for a in final.attempts_for("b")] == ["old-b"]


@pytest.mark.asyncio
async def test_resume_reports_no_dispatch_when_graph_ends_blocked(tmp_path: Path) -> None:
    """T066/T067: a run that ends without dispatching B reports dispatched=false."""
    from one.core.task_graph_service import resume_task

    agent = _deploy_session(tmp_path)
    graph = _failed_graph(
        agent,
        [{"id": "a", "title": "A", "description": "a", "status": "interrupted", "externalState": "unknown"},
         {"id": "b", "title": "B", "description": "b", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old-a", "taskId": "a", "number": 1, "status": "interrupted",
          "externalState": "unknown", "summary": "", "errorSummary": "timeout"},
         {"attemptId": "old-b", "taskId": "b", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
        dependencies=[{"taskId": "b", "dependsOn": "a"}],
    )
    outcome = await resume_task(agent, graph.graph_id, "b", resume_id="blocked-1")
    assert outcome["accepted"] is True
    assert outcome["scheduled"] is True
    assert outcome["dispatched"] is False
    assert outcome["reason"] in {"no_dispatch", "dispatch_pending"}
    stored = agent.session_manager.task_graph_store().load_graph(graph.graph_id)
    assert stored is not None
    assert [a.attempt_id for a in stored.attempts_for("b")] == ["old-b"]


@pytest.mark.asyncio
async def test_resume_reports_executor_error_without_dispatch(tmp_path: Path) -> None:
    """T066/T067: an executor error resolves the wait as dispatched=false."""
    from one.core.task_graph_service import resume_task

    agent = _deploy_session(tmp_path)
    graph = _failed_graph(
        agent,
        [{"id": "deploy", "title": "Deploy", "description": "deploy", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old", "taskId": "deploy", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
    )

    async def boom(g: Any, *, on_dispatch: Any = None,
                   on_task_result: Any = None) -> dict[str, Any]:
        raise RuntimeError("executor exploded")

    agent._run_graph_lifecycle = boom  # type: ignore[method-assign]
    outcome = await resume_task(agent, graph.graph_id, "deploy", resume_id="err-1")
    assert outcome["accepted"] is True
    assert outcome["scheduled"] is True
    assert outcome["dispatched"] is False
    assert outcome["reason"] == "executor_error"


@pytest.mark.asyncio
async def test_resume_dispatched_when_live_executor_creates_new_attempt(tmp_path: Path) -> None:
    """T068: the live-executor path reports dispatched only after a new attempt."""
    import json as _json
    from types import SimpleNamespace

    from one.core.task_graph_service import load_task_graph, resume_task
    from tests.test_subagents import _Provider

    agent = _deploy_session(tmp_path)
    graph = _failed_graph(
        agent,
        [{"id": "a", "title": "A", "description": "a", "status": "running"},
         {"id": "b", "title": "B", "description": "b", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old-b", "taskId": "b", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
    )
    live = agent.session_manager.task_graph_store().load_graph(graph.graph_id)
    assert live is not None
    # A live executor exists for this graph and dispatches B shortly after.
    agent._task_graph_executor = SimpleNamespace(graph=live)

    async def dispatch_b() -> None:
        await asyncio.sleep(0.05)
        agent.providers = {"openai": _Provider([
            _json.dumps({"tool": "finish", "args": {"summary": "b done", "goal_success": True}}),
        ])}
        from one.core.task_graph_executor import TaskGraphExecutor

        executor = TaskGraphExecutor(agent, store=agent.session_manager.task_graph_store())
        executor.graph = live
        executor.on_dispatch = lambda gid, tid, aid: agent._task_graph_execution_manager and None
        # Simulate the executor creating the attempt for B.
        attempt_id = f"{live.graph_id}-b-live"
        executor.scheduler.mark_dispatched(live, "b", attempt_id=attempt_id)
        agent._task_graph_execution_manager.notify_dispatch(live.graph_id, "b", attempt_id)

    asyncio.create_task(dispatch_b())
    outcome = await resume_task(agent, graph.graph_id, "b", resume_id="live-1")
    assert outcome["accepted"] is True
    assert outcome["scheduled"] is True
    assert outcome["dispatched"] is True
    assert "dispatch" not in str(outcome.get("reason") or "")
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    assert "old-b" in [a.attempt_id for a in stored.attempts_for("b")]


@pytest.mark.asyncio
async def test_resume_policy_read_error_fails_closed(tmp_path: Path) -> None:
    """T069: a SubagentPolicy read error never becomes scheduled/dispatched."""

    from one.core.subagent_policy import SubagentPolicy
    from one.core.task_graph_service import resume_task

    agent = _deploy_session(tmp_path)
    graph = _failed_graph(
        agent,
        [{"id": "deploy", "title": "Deploy", "description": "deploy", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old", "taskId": "deploy", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
    )
    import inspect

    original = inspect.getattr_static(SubagentPolicy, "from_session")

    def broken(cls, session):  # noqa: ANN001, ARG001
        raise RuntimeError("policy store unavailable")

    SubagentPolicy.from_session = classmethod(broken)  # type: ignore[method-assign]
    try:
        outcome = await resume_task(agent, graph.graph_id, "deploy", resume_id="p-1")
    finally:
        # Restore the descriptor exactly as it was (bound classmethod).
        SubagentPolicy.from_session = original  # type: ignore[method-assign]
    assert outcome["accepted"] is True
    assert outcome["scheduled"] is False
    assert outcome["dispatched"] is False
    assert outcome["reason"] == "policy_read_error"
    stored = agent.session_manager.task_graph_store().load_graph(graph.graph_id)
    assert stored is not None
    assert [a.attempt_id for a in stored.attempts_for("deploy")] == ["old"]


@pytest.mark.asyncio
async def test_two_concurrent_resumes_of_different_tasks_are_correlated(tmp_path: Path) -> None:
    """T067: concurrent resumes produce separate, correctly correlated results."""
    from one.core.task_graph_service import resume_task

    agent = _deploy_session(tmp_path, provider_calls=4)
    graph = _failed_graph(
        agent,
        [{"id": "a", "title": "A", "description": "a", "status": "failed", "externalState": "known"},
         {"id": "b", "title": "B", "description": "b", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old-a", "taskId": "a", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"},
         {"attemptId": "old-b", "taskId": "b", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
    )
    first, second = await asyncio.gather(
        resume_task(agent, graph.graph_id, "a", resume_id="ra"),
        resume_task(agent, graph.graph_id, "b", resume_id="rb"),
    )
    # Each result is bound to its own task and its own truthful dispatch flag.
    assert first["taskId"] == "a" and first["graphId"] == graph.graph_id
    assert second["taskId"] == "b" and second["graphId"] == graph.graph_id
    stored = agent.session_manager.task_graph_store().load_graph(graph.graph_id)
    assert stored is not None
    for outcome, task_id in ((first, "a"), (second, "b")):
        new_attempts = [a.attempt_id for a in stored.attempts_for(task_id)
                        if a.attempt_id != f"old-{task_id}"]
        assert bool(new_attempts) is bool(outcome["dispatched"]), outcome
    # At least one concurrent resume really ran and both keys are recorded.
    assert first["dispatched"] or second["dispatched"]
    assert stored is not None
    assert agent.session_manager.task_graph_store().get_resume(graph.graph_id, "ra")
    assert agent.session_manager.task_graph_store().get_resume(graph.graph_id, "rb")


@pytest.mark.asyncio
async def test_replan_executes_new_ready_work(tmp_path: Path) -> None:
    """T078/T079: a replan on a finished graph starts a new attempt and child session."""
    import json as _json

    from one.core.task_graph_execution_manager import execution_manager
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _Provider

    agent = _deploy_session(tmp_path, graph_tools=True)
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "a done", "goal_success": True}}),
        _json.dumps({"tool": "finish", "args": {"summary": "b done", "goal_success": True}}),
    ])}
    first = await agent._execute_tool_by_name("task_graph_create", {
        "execute": True, "tasks": [{"id": "a", "title": "A", "description": "a"}]})
    assert first["ok"] is True
    graph_id = first["graphId"]
    # create(execute=true) schedules the run and returns immediately. Join the
    # manager-owned run before asserting on its eventual completed state.
    background = execution_manager(agent)._tasks.get(graph_id)
    assert background is not None
    await background
    before = load_task_graph(agent, graph_id)
    assert before is not None and before.task("a").status is TaskStatus.COMPLETED
    assert len(before.attempts_for("a")) == 1

    # Replan adds B without dependencies: it must actually run.
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id,
        "addTasks": [{"id": "b", "title": "B", "description": "b"}],
    })
    assert outcome["ok"] is True
    assert outcome["scheduled"] is True
    assert outcome["dispatched"] is True
    assert outcome["executionState"] == "running"
    for _ in range(100):
        after = load_task_graph(agent, graph_id)
        if after is not None and after.task("b").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    after = load_task_graph(agent, graph_id)
    assert after is not None
    assert after.task("b").status is TaskStatus.COMPLETED
    assert len(after.attempts_for("b")) == 1
    assert after.attempts_for("b")[0].session_id is not None


@pytest.mark.asyncio
async def test_replan_without_ready_work_does_not_start_empty_run(tmp_path: Path) -> None:
    """T079: a replan with no ready work reports waiting instead of scheduling."""
    from one.core.task_graph_service import create_task_graph, load_task_graph

    agent = _deploy_session(tmp_path, graph_tools=True)
    graph = create_task_graph(agent, [
        {"id": "a", "title": "A", "description": "a", "status": "running"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])
    store = agent.session_manager.task_graph_store()
    from one.core.task_graph import TaskGraph

    store.save_graph(TaskGraph.from_dict({
        **graph.to_dict(),
        "tasks": [{"taskId": "a", "title": "A", "status": "running"},
                  {"taskId": "b", "title": "B", "status": "pending"}],
    }))
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph.graph_id,
        "addTasks": [{"id": "c", "title": "C", "description": "c", "dependsOn": ["b"]}],
    })
    assert outcome["ok"] is True
    assert outcome["readyCount"] == 0
    assert outcome["scheduled"] is False and outcome["dispatched"] is False
    assert outcome["reason"] == "no_ready_tasks"
    assert outcome["executionState"] == "waiting_dependencies"
    assert outcome["finished"] is False
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None and stored.task("c").status is TaskStatus.PENDING


@pytest.mark.asyncio
async def test_replan_execute_false_never_runs_work(tmp_path: Path) -> None:
    """T079: `execute: false` persists the change and reports no execution."""
    from one.core.task_graph_service import create_task_graph

    agent = _deploy_session(tmp_path, graph_tools=True)
    graph = create_task_graph(agent, [{"id": "a", "title": "A", "description": "a"}])
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph.graph_id,
        "execute": False,
        "addTasks": [{"id": "b", "title": "B", "description": "b"}],
    })
    assert outcome["ok"] is True
    assert outcome["scheduled"] is False and outcome["dispatched"] is False
    assert outcome["reason"] == "execute_false"
    assert outcome["executionState"] == "idle_with_ready_tasks"
    assert outcome["finished"] is False


@pytest.mark.asyncio
async def test_replan_rewire_moves_which_predecessor_gates_the_task() -> None:
    """Scheduler contract of ``updateTasks.dependsOn``: the new predecessor gates the
    task and the old predecessor - even a failed one - stops affecting readiness.

    A fails, so B is failure-blocked and never starts.  The replan gives B a new
    predecessor C.  B must then wait for C, must not be dispatched before C
    finishes, and must stop being blocked by A.  A keeps its attempt history.
    """
    from one.core.task_graph_scheduler import GraphScheduler
    from one.core.task_graph_validator import derived_states

    started: list[str] = []

    class _Dispatcher:
        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 4

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            started.append(task.task_id)
            if task.task_id == "a":
                return TaskResult(ok=False, error_summary="a failed")
            return TaskResult(ok=True, summary=f"{task.task_id} done")

    executor = TaskGraphExecutor(object(), store=None, dispatcher=_Dispatcher())  # type: ignore[arg-type]
    graph = build_graph("rewire-session", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])
    first = await executor.run_graph(graph)
    assert first["finished"] is True
    assert started == ["a"]
    assert graph.task("a").status is TaskStatus.FAILED
    assert graph.task("b").status is TaskStatus.PENDING
    states = derived_states(graph)
    assert states["b"]["derived"] == "blocked_by_failure"
    assert states["b"]["dependencies"] == ["a"]
    assert GraphScheduler().get_ready_tasks(graph) == []

    # The rewire replaces only B's own predecessor edges.
    replanned = apply_replan(
        graph,
        add_tasks=[{"id": "c", "title": "C", "description": "c"}],
        update_tasks=[{"id": "b", "dependsOn": ["c"]}],
    )
    assert [(dep.task_id, dep.depends_on) for dep in replanned.dependencies] == [("b", "c")]
    assert replanned.revision == graph.revision + 1
    states = derived_states(replanned)
    # A's recorded failure no longer blocks B; the new predecessor does.
    assert states["b"]["derived"] == "blocked" and states["b"]["reason"] == "waiting_for:c"
    assert states["b"]["dependencies"] == ["c"]
    assert [task.task_id for task in GraphScheduler().get_ready_tasks(replanned)] == ["c"]

    second = await executor.run_graph(replanned)
    assert second["finished"] is True
    # B is dispatched only after C completed; A is never dispatched again.
    assert started == ["a", "c", "b"]
    assert replanned.task("c").status is TaskStatus.COMPLETED
    assert replanned.task("b").status is TaskStatus.COMPLETED
    assert replanned.task("a").status is TaskStatus.FAILED
    assert len(replanned.attempts_for("a")) == 1
    assert len(replanned.attempts_for("b")) == 1


@pytest.mark.asyncio
async def test_manager_keeps_one_run_per_graph(tmp_path: Path) -> None:
    """T080: a second start reuses the live run instead of starting another."""
    from one.core.task_graph_execution_manager import TaskGraphExecutionManager

    agent = _deploy_session(tmp_path, graph_tools=True)
    graph = _failed_graph(
        agent,
        [{"id": "a", "title": "A", "description": "a", "status": "failed", "externalState": "known"}],
        [{"attemptId": "old", "taskId": "a", "number": 1, "status": "failed",
          "externalState": "known", "summary": "", "errorSummary": "x"}],
    )
    persisted = agent.session_manager.task_graph_store().load_graph(graph.graph_id)
    assert persisted is not None
    started = asyncio.Event()
    release = asyncio.Event()
    runs = {"count": 0}

    async def slow_run(g: Any, *, on_dispatch: Any = None, on_task_result: Any = None) -> dict[str, Any]:
        runs["count"] += 1
        started.set()
        await release.wait()
        return {}

    agent._run_graph_lifecycle = slow_run  # type: ignore[method-assign]
    manager = TaskGraphExecutionManager(agent)
    first = asyncio.create_task(manager.start(persisted, target_task_id="a",
                                              baseline={"old"}, await_dispatch=False))
    await asyncio.wait_for(started.wait(), 2)
    second = await manager.start(persisted, target_task_id="a",
                                 baseline={"old"}, await_dispatch=False)
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    release.set()
    assert runs["count"] == 1
    assert second["scheduled"] is True
    assert second["reason"] == "already_running"


@pytest.mark.asyncio
async def test_manifest_captures_files_written_by_child_and_persists_manifest(tmp_path: Path) -> None:
    """T085: runtime observes a file written by the child and stores sha256/task/attempt."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "spawn_subagent", "write", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "seed"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "write", "args": {"path": "out/result.txt", "content": "manifest"}}),
        _json.dumps({"tool": "finish", "args": {"summary": "written", "goal_success": True}}),
    ])}
    graph = create_task_graph(agent, [
        {"id": "writer", "title": "Write file", "description": "write out/result.txt",
         "tools": ["write", "finish"], "maxAttempts": 1},
    ])
    from one.core.task_graph_executor import TaskGraphExecutor

    executor = TaskGraphExecutor(agent, store=manager.task_graph_store())
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempt = stored.latest_attempt_for("writer")
    assert attempt is not None and attempt.artifacts
    artifact = attempt.artifacts[0]
    assert artifact.ref == "out/result.txt"
    assert artifact.sha256 is not None and len(artifact.sha256) == 64
    assert artifact.task_id == "writer"
    assert artifact.attempt_id == attempt.attempt_id
    assert artifact.size_bytes == len(b"manifest")


@pytest.mark.asyncio
async def test_t094_goal_failure_is_retryable_and_consumes_attempt_budget(tmp_path: Path) -> None:
    """L3/T094: a clean goal-failure is retryable and external state is known."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "seed"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "first not done", "goal_success": False}}),
        _json.dumps({"tool": "finish", "args": {"summary": "second done", "goal_success": True}}),
    ])}
    graph = create_task_graph(agent, [
        {"id": "goal", "title": "Goal", "description": "do goal", "maxAttempts": 2},
    ])
    executor = TaskGraphExecutor(agent, store=manager.task_graph_store())
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempts = stored.attempts_for("goal")
    assert len(attempts) == 2
    assert attempts[0].error_type == "GoalNotSatisfied"
    assert attempts[0].external_state == "known"
    assert attempts[0].retry_disposition == "retryable"
    assert attempts[1].retry_disposition == "not_applicable"
    assert stored.task("goal").status is TaskStatus.COMPLETED
    page = await agent._execute_tool_by_name("task_graph_status", {"graphId": graph.graph_id})
    row = page["page"]["tasks"][0]
    assert row["attemptsUsed"] == 2 and row["attemptsRemaining"] == 0
    assert row["maxAttempts"] == 2
    assert row["retryDisposition"] == "not_applicable"


@pytest.mark.asyncio
async def test_t094_permanent_admission_failure_fails_fast_with_counters(tmp_path: Path) -> None:
    """T094: SubagentProviderUnavailable is permanent: 1 attempt, 1 remaining."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "seed"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([])}
    graph = create_task_graph(agent, [
        {"id": "bad", "title": "Bad", "description": "do bad", "maxAttempts": 2,
         "model": "missing-provider/model"},
    ])
    executor = TaskGraphExecutor(agent, store=manager.task_graph_store())
    await executor.run_graph(graph)
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempts = stored.attempts_for("bad")
    assert len(attempts) == 1
    assert attempts[0].error_type == "SubagentProviderUnavailable"
    assert attempts[0].external_state == "none"
    assert attempts[0].retry_disposition == "permanent"
    assert stored.task("bad").status is TaskStatus.FAILED
    # The real SQLite snapshot and task_graph_status agree on the counters.
    row = (await agent._execute_tool_by_name("task_graph_status", {"graphId": graph.graph_id}))["page"]["tasks"][0]
    assert (row["attemptsUsed"], row["attemptsRemaining"], row["maxAttempts"]) == (1, 1, 2)
    assert row["retryDisposition"] == "permanent"


@pytest.mark.asyncio
async def test_t094_transient_provider_error_retries_with_backoff(tmp_path: Path) -> None:
    """T094: a transient provider error is retryable under maxAttempts/backoff."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "seed"})
    manager.ensure_run_session()
    agent.session_manager = manager
    agent.providers = {"openai": _Provider([])}
    graph = create_task_graph(agent, [
        {"id": "t", "title": "T", "description": "do t", "maxAttempts": 2, "retryBackoffSec": 1},
    ])
    store = manager.task_graph_store()

    class _FakeDispatcher:
        def __init__(self) -> None:
            self.calls = 0

        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 2

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            from one.core.task_graph import TaskResult

            self.calls += 1
            if self.calls == 1:
                return TaskResult(ok=False, error_summary="503 down",
                                  error_type="SubagentTransientError", external_state="known")
            return TaskResult(ok=True, summary="recovered")

    dispatcher = _FakeDispatcher()
    executor = TaskGraphExecutor(agent, store=store, dispatcher=dispatcher)
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    assert dispatcher.calls == 2
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempts = stored.attempts_for("t")
    assert len(attempts) == 2
    assert attempts[0].retry_disposition == "retryable"
    assert stored.task("t").status is TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_t094_capacity_refusal_does_not_consume_attempt_budget() -> None:
    """T094: a full RunContext capacity pauses dispatch instead of failing a task."""
    from one.core.subagent_policy import SubagentPolicy
    from one.core.task_graph import TaskResult, attempt_counters, build_graph
    from one.core.task_graph_executor import TaskGraphExecutor

    policy = SubagentPolicy(hard_disabled=False, settings_getter=lambda: True,
                            run_getter=lambda: None)

    class _Agent:
        _run_context = None
        _run_node_id = None
        _emit = None

        @staticmethod
        def _subagent_depth() -> int:
            return 0

    agent = _Agent()
    agent.policy = policy  # pragma: no cover - attached dynamically for the executor

    class _CapacityDispatcher:
        def __init__(self) -> None:
            self.first = True

        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 2

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            if self.first:
                self.first = False
                return TaskResult(ok=False, error_summary="run active subagent limit exceeded",
                                  error_type="RunCapacityExceeded", external_state="none")
            return TaskResult(ok=True, summary="done")

    policy_factory = SubagentPolicy.from_session
    SubagentPolicy.from_session = staticmethod(lambda _session: policy)  # type: ignore[method-assign]
    try:
        executor = TaskGraphExecutor(agent, dispatcher=_CapacityDispatcher())  # type: ignore[arg-type]
        graph = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 1}])
        outcome = await asyncio.wait_for(executor.run_graph(graph), timeout=5)
        assert outcome["finished"] is True
        assert graph.task("a").status is TaskStatus.COMPLETED
        # Refusal is recorded but never counts as a logical attempt.
        attempts = graph.attempts_for("a")
        assert len(attempts) == 2
        assert attempts[0].error_type == "RunCapacityExceeded"
        assert attempts[0].retry_disposition == "not_applicable"
        assert attempt_counters(graph, "a")["attemptsUsed"] == 1
    finally:
        SubagentPolicy.from_session = policy_factory  # type: ignore[method-assign]


# ── T102/T100: dependency integrity + deterministic fixture (no provider) ──


def _fixture_graph():
    """Deterministic DAG matching the live-test topology (7 nodes, 9 edges)."""
    from one.core.task_graph import build_graph

    return build_graph("fixture-session", [
        {"id": "spec", "title": "Spec", "description": "spec", "maxAttempts": 2},
        {"id": "impl-sieve", "title": "Sieve", "description": "sieve", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "impl-seg", "title": "Seg", "description": "seg", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "tests", "title": "Tests", "description": "tests", "maxAttempts": 2,
         "dependsOn": ["impl-sieve", "impl-seg"]},
        {"id": "audit", "title": "Audit", "description": "audit", "maxAttempts": 2, "dependsOn": ["impl-sieve"]},
        {"id": "bench", "title": "Bench", "description": "bench", "maxAttempts": 1, "dependsOn": ["tests"]},
        {"id": "report", "title": "Report", "description": "report", "maxAttempts": 2,
         "dependsOn": ["tests", "bench", "audit"]},
    ])


def test_t102_dependency_integrity_input_build_store_load(tmp_path: Path) -> None:
    """T102: edges are identical through input -> build -> SQLite -> load."""
    from one.core.task_graph_scheduler import GraphScheduler
    from one.core.task_graph_store import TaskGraphStore
    from one.core.task_graph_validator import derived_states

    graph = _fixture_graph()
    expected = sorted((d.task_id, d.depends_on) for d in graph.dependencies)
    assert len(expected) == 9
    store = TaskGraphStore(tmp_path / "fixture.tasks")
    store.save_graph(graph)
    loaded = store.load_graph(graph.graph_id)
    assert loaded is not None
    assert sorted((d.task_id, d.depends_on) for d in loaded.dependencies) == expected
    assert sorted(loaded.to_dict()["dependencies"], key=lambda d: (d["taskId"], d["dependsOn"])) == \
        sorted(graph.to_dict()["dependencies"], key=lambda d: (d["taskId"], d["dependsOn"]))
    assert loaded.to_dict()["tasks"] == graph.to_dict()["tasks"]

    states = derived_states(loaded)
    assert states["spec"]["derived"] == "ready"
    for tid in ("impl-sieve", "impl-seg", "tests", "audit", "bench", "report"):
        assert states[tid]["derived"] == "blocked", tid
    ready = GraphScheduler().get_ready_tasks(loaded)
    assert [t.task_id for t in ready] == ["spec"]


@pytest.mark.asyncio
async def test_t102_no_node_starts_before_predecessors_finish(tmp_path: Path) -> None:
    """T102: dispatch order follows edges; fan-in runs only after all deps."""
    from one.core.task_graph import TaskResult, TaskStatus
    from one.core.task_graph_executor import TaskGraphExecutor

    started: list[str] = []

    class _Dispatcher:
        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 4

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            started.append(task.task_id)
            return TaskResult(ok=True, summary=f"{task.task_id} done")

    executor = TaskGraphExecutor(object(), store=None, dispatcher=_Dispatcher())  # type: ignore[arg-type]
    graph = _fixture_graph()
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    assert graph.task("report").status is TaskStatus.COMPLETED
    index = {name: i for i, name in enumerate(started)}
    assert index["spec"] == 0
    assert index["impl-sieve"] > index["spec"] and index["impl-seg"] > index["spec"]
    assert index["tests"] > max(index["impl-sieve"], index["impl-seg"])
    assert index["audit"] > index["impl-sieve"]
    assert index["bench"] > index["tests"]
    assert index["report"] > max(index["tests"], index["bench"], index["audit"])
    assert len(started) == 7


@pytest.mark.asyncio
async def test_t108_task_timeout_sec_is_a_hard_deadline(tmp_path: Path) -> None:
    """T108: a task's timeoutSec bounds the whole attempt even with steady activity."""
    import time as _time

    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _mk_agent, _StreamingSubagentProvider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"], settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"idleTimeoutSec": 30, "maxDurationSec": 0},
    })
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "seed"})
    manager.ensure_run_session()
    agent.session_manager = manager
    # Steady streaming activity would never idle-timeout; only the hard
    # per-task timeoutSec can stop it.
    agent.providers = {"openai": _StreamingSubagentProvider(chunks=400, delay=0.05)}
    graph = create_task_graph(agent, [
        {"id": "stream", "title": "Stream", "description": "stream", "timeoutSec": 1, "maxAttempts": 2},
    ])
    started = _time.monotonic()
    await TaskGraphExecutor(agent, store=manager.task_graph_store()).run_graph(graph)
    elapsed = _time.monotonic() - started
    assert elapsed < 15, f"attempt outlived timeoutSec: {elapsed:.1f}s"
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempt = stored.latest_attempt_for("stream")
    assert attempt is not None
    assert attempt.timed_out is True
    assert attempt.error_type in {"SubagentMaxDuration", "SubagentTimeout", "SubagentIdleTimeout"}
    # T116/D-004: no effecting tool started -> external state is known and the
    # timeout is retryable up to maxAttempts (both attempts timed out here).
    assert attempt.retry_disposition == "retryable"
    assert len(stored.attempts_for("stream")) == 2
    assert all(item.timed_out for item in stored.attempts_for("stream"))
    assert stored.task("stream").status is TaskStatus.INTERRUPTED


@pytest.mark.asyncio
async def test_t120_task_without_model_reports_session_default_provenance(tmp_path: Path) -> None:
    """T120/D-009: task without `model` records effectiveModel and session_default."""
    import json as _json

    from one.core.task_graph import TaskStatus
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _Provider

    agent = _deploy_session(tmp_path, graph_tools=True)
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "a done", "goal_success": True}}),
    ])}
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": True, "tasks": [{"id": "a", "title": "A", "description": "a"}]})
    assert created["ok"] is True
    graph_id = created["graphId"]
    for _ in range(100):
        stored = load_task_graph(agent, graph_id)
        if stored is not None and stored.task("a").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    attempt = stored.latest_attempt_for("a")
    assert attempt is not None
    assert attempt.model_source == "session_default"
    assert attempt.requested_model is None
    assert attempt.effective_model == f"{agent.model.provider}/{agent.model.id}"
    # Persisted in SQLite and exposed through status/page rows.
    page = await agent._execute_tool_by_name("task_graph_status", {"graphId": graph_id})
    assert page["ok"] is True
    row = page["page"]["tasks"][0]
    latest = row["attempts"][-1]
    assert latest["modelSource"] == "session_default"
    assert latest["effectiveModel"] == attempt.effective_model


def _init_git_repo(path: Path) -> str:
    import subprocess

    def run(*args: str) -> str:
        result = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    run("init", "-q")
    run("config", "user.email", "test@example.invalid")
    run("config", "user.name", "ONE Test")
    (path / "README.txt").write_text("base\n", encoding="utf-8")
    run("add", "README.txt")
    run("commit", "-q", "-m", "base")
    return run("rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_t119_worktree_isolation_is_optin_and_records_base_commit(tmp_path: Path) -> None:
    """T119/D-008 (OQ-03): worktree=true isolates a graph and reports start state."""
    import subprocess

    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph, load_task_graph
    from one.core.task_graph_worktree import WorktreeError, create_graph_worktree, resolve_base_commit

    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    agent = _mk_agent(repo, tools=["task_graph_create", "finish"])
    agent.session_manager = SessionManager.create(str(repo), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()

    # Default: no worktree is created (opt-in).
    plain = create_task_graph(agent, [
        {"id": "a", "title": "A", "description": "a"}], execute=False, graph_id="graph-plain")
    assert plain.worktree_path is None and plain.base_commit is None

    graph = create_task_graph(agent, [
        {"id": "a", "title": "A", "description": "a"}], execute=False, graph_id="graph-wt", worktree=True)
    assert graph.base_commit == head
    assert graph.worktree_id == "wt-graph-wt"
    assert graph.worktree_path and Path(graph.worktree_path).is_dir()
    assert graph.worktree_path != str(repo)
    # A clean start tree succeeds; nothing dirty is recorded.
    assert list(graph.start_dirty) == []
    stored = load_task_graph(agent, "graph-wt")
    assert stored is not None
    assert stored.base_commit == head
    assert stored.worktree_path == graph.worktree_path
    assert stored.worktree_id == "wt-graph-wt"
    assert list(stored.start_dirty) == []
    # The new worktree starts clean from the base commit.
    status = subprocess.run(
        ["git", "-C", graph.worktree_path, "status", "--porcelain"],
        capture_output=True, text=True,
    )
    assert status.returncode == 0 and status.stdout.strip() == ""
    # Two graphs get separate directories: one cannot see the other's artifacts.
    other = create_graph_worktree(str(repo), "graph-other")
    (Path(graph.worktree_path) / "artifact.txt").write_text("x", encoding="utf-8")
    assert not (Path(other["worktreePath"]) / "artifact.txt").exists()
    # A dirty start tree aborts creation and is never stashed/cleaned/copied.
    (repo / "dirty.txt").write_text("leftover\n", encoding="utf-8")
    with pytest.raises(WorktreeError, match="dirty"):
        create_graph_worktree(str(repo), "graph-dirty")
    assert (repo / "dirty.txt").read_text(encoding="utf-8") == "leftover\n"
    assert not (tmp_path / "repo.one-worktrees" / "graph-dirty").exists()
    # Non-repository directories fail explicitly instead of silently sharing cwd.
    not_repo = tmp_path / "plain-dir"
    not_repo.mkdir()
    with pytest.raises(WorktreeError):
        resolve_base_commit(str(not_repo))


@pytest.mark.asyncio
async def test_t119_children_execute_in_graph_worktree(tmp_path: Path) -> None:
    """T119: child sessions of a worktree graph resolve cwd to the worktree path."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskStatus
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _Provider

    repo = tmp_path / "repo"
    repo.mkdir()
    head = _init_git_repo(repo)
    agent = _mk_agent(repo, tools=["task_graph_create", "write", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(repo), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "write", "args": {"path": "out/a.txt", "content": "hello"}}),
        _json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}}),
    ])}
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": True, "worktree": True,
        "tasks": [{"id": "a", "title": "A", "description": "write out/a.txt",
                   "tools": ["write", "bash"]}],
    })
    assert created["ok"] is True, created
    graph_id = created["graphId"]
    for _ in range(150):
        stored = load_task_graph(agent, graph_id)
        if stored is not None and stored.task("a").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    stored = load_task_graph(agent, graph_id)
    assert stored is not None and stored.task("a").status is TaskStatus.COMPLETED
    assert stored.base_commit == head
    assert stored.worktree_path is not None
    # Artifact is inside the graph worktree, never in the caller's main tree.
    assert (Path(stored.worktree_path) / "out" / "a.txt").read_text(encoding="utf-8") == "hello"
    assert not (repo / "out" / "a.txt").exists()


@pytest.mark.asyncio
async def test_t105_artifact_without_finish_is_partial_not_confirmed_success(tmp_path: Path) -> None:
    """T105: a file written without finish() stays an incomplete attempt (not success)."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskStatus
    from one.core.task_graph_metrics import graph_diagnostics
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "write", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    # The child writes a file but never calls finish -> IncompleteExecution.
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "write", "args": {"path": "out/06-audit.md", "content": "partial audit"}}),
        "I am done now.",
    ])}
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": True, "maxConcurrent": 1,
        "tasks": [{"id": "audit", "title": "Audit", "description": "write out/06-audit.md",
                   "tools": ["write"], "maxAttempts": 2}],
    })
    assert created["graphId"], created
    graph_id = created["graphId"]
    prior = 0
    for _ in range(200):
        stored = load_task_graph(agent, graph_id)
        if stored is not None and len(stored.attempts_for("audit")) > prior:
            # Wait for the second attempt to finish as well (maxAttempts=2).
            if stored.task("audit").status in (
                TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED
            ):
                break
        await asyncio.sleep(0.02)
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    attempts = stored.attempts_for("audit")
    assert attempts, "attempt history must exist"
    # Artifact exists on disk and is recorded in the attempt manifest.
    artifact_file = tmp_path / "out" / "06-audit.md"
    assert artifact_file.exists()
    first = attempts[0]
    assert any(item.ref.endswith("out/06-audit.md") for item in first.artifacts)
    assert first.artifacts[0].attempt_id == first.attempt_id
    # The task did not become a confirmed success because finish() never ran.
    assert stored.task("audit").status is not TaskStatus.COMPLETED
    assert first.status is not TaskStatus.COMPLETED
    # T116: a started write is unknown external state (never auto-retried).
    assert first.external_state == "unknown"
    assert first.retry_disposition == "unknown_external_state"
    assert first.external_effects
    # Diagnostics report the partial artifacts and never hide them.
    metrics = graph_diagnostics(stored)
    partial_ids = {item["attemptId"] for item in metrics["attemptsWithSideEffects"]}
    assert first.attempt_id in partial_ids
    assert metrics["partialArtifactCount"] >= 1
    # Status text marks the incomplete attempt with side effects.
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": graph_id})
    text = status["content"][0]["text"]
    assert "sideEffects" in text or "sideEffects" in json.dumps(status["page"])


@pytest.mark.asyncio
async def test_t124_gate2_controlled_end_to_end_contracts(tmp_path: Path) -> None:
    """T124 gate 2: resolve -> resume -> event order, outcome, execute=false,
    side effects, model provenance, status/SQLite/event agreement (fake provider)."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskAttempt, TaskGraph, TaskNode, TaskStatus
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _mk_agent, _Provider

    # (1) resolve -> resume -> task_resumed before task_dispatch_attempt_started
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "task_graph_replan",
                                       "task_graph_resolve", "task_graph_resume", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "finish", "args": {"summary": "a done", "goal_success": True}}),
    ])}
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "do a"}],
    })
    gid = created["graphId"]
    store = agent.session_manager.task_graph_store()
    graph = store.load_graph(gid)
    graph = TaskGraph.from_dict({
        **graph.to_dict(),
        "tasks": [TaskNode.from_dict({**graph.task("a").to_dict(), "status": "failed",
                                      "externalState": "unknown"}).to_dict()],
        "attempts": [TaskAttempt("at-u", "a", 1, status=TaskStatus.FAILED,
                                 external_state="unknown", retry_disposition="unknown_external_state").to_dict()],
    })
    store.save_graph(graph)
    # Resolve does not dispatch and does not consume attempts.
    resolved = await agent._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-u",
        "decision": "confirmed_no_effects", "evidence": "no writes observed",
    })
    assert resolved["ok"] is True and resolved["applied"] is True
    assert load_task_graph(agent, gid).latest_attempt_for("a").attempt_id == "at-u"
    assert [a.attempt_id for a in load_task_graph(agent, gid).attempts] == ["at-u"]
    events: list[dict] = []
    agent.subscribe(events.append)
    outcome = await agent._execute_tool_by_name("task_graph_resume", {
        "graphId": gid, "taskId": "a", "resumeId": "gate2-r1",
    })
    assert outcome["ok"] is True and outcome["accepted"] is True
    types = [event.get("type") for event in events]
    assert "task_resumed" in types and "task_dispatch_attempt_started" in types
    assert types.index("task_resumed") < types.index("task_dispatch_attempt_started")
    started = [e for e in events if e.get("type") == "task_dispatch_attempt_started"][0]
    assert started["graphId"] == gid and started["taskId"] == "a" and started["resumeId"] == "gate2-r1"

    # (2) status / SQLite / events agree; model provenance; outcome.
    for _ in range(150):
        stored = load_task_graph(agent, gid)
        if stored is not None and stored.task("a").status is TaskStatus.COMPLETED:
            break
        await asyncio.sleep(0.02)
    stored = load_task_graph(agent, gid)
    assert stored is not None and stored.task("a").status is TaskStatus.COMPLETED
    attempt = stored.latest_attempt_for("a")
    assert attempt is not None and attempt.model_source == "session_default"
    assert attempt.effective_model == f"{agent.model.provider}/{agent.model.id}"
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": gid})
    assert status["ok"] is True
    assert status["summary"]["outcome"] == "success"
    assert status["summary"]["finished"] is True
    page_row = status["page"]["tasks"][0]
    assert page_row["status"] == "completed"
    assert page_row["attempts"][-1]["attemptId"] == attempt.attempt_id
    assert page_row["attempts"][-1]["modelSource"] == "session_default"

    # (3) replan of an execute=false graph with addTasks never dispatches silently.
    inert = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "x", "title": "X", "description": "x"}],
    })
    replanned = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": inert["graphId"],
        "addTasks": [{"id": "y", "title": "Y", "description": "y"}],
    })
    assert replanned["ok"] is True
    assert replanned["scheduled"] is False and replanned["dispatched"] is False
    assert replanned["executionState"] != "running"
    assert replanned["reason"] == "execute_false"
