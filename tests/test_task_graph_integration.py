"""Event-driven Task DAG execution, retries, replan and RunContext mapping."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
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
        {"id": "t1", "title": "T1"},
        {"id": "t2", "title": "T2"},
        {"id": "t3", "title": "T3", "dependsOn": ["t1", "t2"]},
        {"id": "t4", "title": "T4", "dependsOn": ["t3"]},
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
        {"id": "slow", "title": "Slow"},
        {"id": "fast", "title": "Fast"},
        {"id": "after_fast", "title": "After", "dependsOn": ["fast"]},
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
        {"id": "flaky", "title": "Flaky", "maxAttempts": 2},
        {"id": "down", "title": "Down"},
        {"id": "after", "title": "After", "dependsOn": ["down"]},
        {"id": "independent", "title": "Independent", "dependsOn": ["flaky"]},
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
    graph = build_graph("s", [{"id": "lost", "title": "Lost", "maxAttempts": 3}])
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
        {"id": "a", "title": "A"},
        {"id": "b", "title": "B", "dependsOn": ["a"]},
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
        apply_replan(running_graph, update_tasks=[{"id": "a", "title": "Changed"}])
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
        {"id": "c", "title": "C", "dependsOn": ["b"]},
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
    graph = build_graph(agent.session_id, [{"id": "t1", "title": "Task 1", "maxAttempts": 1}])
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
        {"id": "a", "title": "A"},
        {"id": "b", "title": "B", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "dependsOn": ["b"]},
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
        {"id": "a", "title": "A"},
        {"id": "b", "title": "B", "dependsOn": ["a"]},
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
    graph = build_graph("s", [{"id": "a", "title": "A"}])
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
    graph = build_graph("s", [{"id": "a", "title": "A"}, {"id": "b", "title": "B"}])
    replanned = apply_replan(graph, add_tasks=[
        {"id": "c", "title": "C", "dependsOn": ["a", "b"]},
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
        {"id": "deploy", "title": "Deploy"},
        {"id": "cleanup", "title": "Cleanup",
         "dependsOn": [{"dependsOn": "deploy", "condition": "failed"}]},
        {"id": "notify", "title": "Notify", "dependsOn": ["deploy"]},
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
        {"id": "flaky", "title": "Flaky", "maxAttempts": 2, "retryBackoffSec": 1},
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
        {"id": "main", "title": "Main"},
        {"id": "cleanup", "title": "Cleanup", "dependsOn": [{"dependsOn": "main", "condition": "failed"}]},
        {"id": "after", "title": "After", "dependsOn": ["cleanup"]},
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
    graph = create_task_graph(agent, [{"id": "deploy", "title": "Deploy", "maxAttempts": 1}])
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
    graph = create_task_graph(first, [{"id": "deploy", "title": "Deploy", "maxAttempts": 1}])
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
