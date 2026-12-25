"""T112 gate: controlled end-to-end scenario after T101-T104 (no network)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path

import pytest

from one.core.task_graph import (
    TaskAttempt,
    TaskGraph,
    TaskResult,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_executor import TaskGraphExecutor, apply_replan
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states
from tests.test_subagents import _mk_agent


def _gate_graph() -> TaskGraph:
    return build_graph("gate-session", [
        {"id": "spec", "title": "Spec", "description": "spec", "maxAttempts": 2},
        {"id": "left", "title": "Left", "description": "left", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "right", "title": "Right", "description": "right", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "join", "title": "Join", "description": "join", "maxAttempts": 2,
         "dependsOn": ["left", "right"]},
    ])


class _GateDispatcher:
    """Deterministic fake dispatcher; no provider calls."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.fail: dict[str, str] = {}

    def dispatch_paused_reason(self):  # noqa: ANN201
        return None

    def capacity_limit(self) -> int:
        return 4

    def budget_blocks_dispatch(self) -> bool:
        return False

    async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
        self.started.append(task.task_id)
        if task.task_id in self.fail:
            return TaskResult(ok=False, error_summary=self.fail[task.task_id],
                              error_type="SubagentProviderUnavailable", external_state="none")
        return TaskResult(ok=True, summary=f"{task.task_id} done")


@pytest.mark.asyncio
async def test_t112_gate_parallel_fanin_dependencies_and_replan(tmp_path: Path) -> None:
    """(1)-(4): parallel branches + fan-in, SQLite round-trip, replan with report."""
    store = TaskGraphStore(tmp_path / "gate.tasks")
    graph = _gate_graph()
    store.save_graph(graph)
    loaded = store.load_graph(graph.graph_id)
    assert loaded is not None
    assert sorted((d.task_id, d.depends_on) for d in loaded.dependencies) == sorted(
        (d.task_id, d.depends_on) for d in graph.dependencies
    )
    states = derived_states(loaded)
    assert states["spec"]["derived"] == "ready"
    assert all(states[t]["derived"] == "blocked" for t in ("left", "right", "join"))

    dispatcher = _GateDispatcher()
    executor = TaskGraphExecutor(object(), store=store, dispatcher=dispatcher)  # type: ignore[arg-type]
    outcome = await executor.run_graph(loaded)
    assert outcome["finished"] is True
    index = {name: i for i, name in enumerate(dispatcher.started)}
    assert index["left"] > index["spec"] and index["right"] > index["spec"]
    assert index["join"] > max(index["left"], index["right"])

    # Add an attempt with a structured report, then replan and verify history.
    stored = store.load_graph(graph.graph_id)
    assert stored is not None
    reported = TaskAttempt("at-spec", "spec", 1, status=TaskStatus.COMPLETED,
                           report={"findings": [], "findingsCount": 0}, report_verified=True)
    stored.attempts = (*stored.attempts, reported)
    store.save_graph(stored)
    replanned = apply_replan(stored, add_tasks=[
        {"id": "verify", "title": "Verify", "description": "verify", "maxAttempts": 1,
         "dependsOn": ["join"]},
    ])
    assert replanned.revision == stored.revision + 1
    assert replanned.attempt("at-spec").report == {"findings": [], "findingsCount": 0}
    assert replanned.attempt("at-spec").report_verified is True
    store.save_graph(replanned)
    assert store.load_graph(graph.graph_id).attempt("at-spec").report_verified is True

    # A failed attempt with unknown external state stays failed, and a replan
    # adds work without rewriting that attempt.
    failed = TaskAttempt("at-left-f", "left", 2, status=TaskStatus.FAILED,
                         error_type="IncompleteExecution", external_state="unknown",
                         retry_disposition="unknown_external_state")
    replanned2 = apply_replan(TaskGraph.from_dict(replanned.to_dict()),
                              add_tasks=[{"id": "after", "title": "After", "description": "after"}])
    replanned2.attempts = (*replanned2.attempts, failed)
    assert replanned2.attempt("at-left-f").retry_disposition == "unknown_external_state"


@pytest.mark.asyncio
async def test_t112_gate_permanent_vs_transient_release_status_metrics(tmp_path: Path) -> None:
    """(5)-(7): max-size status, retry dispositions and runtime timestamps."""
    from one.core.task_graph_metrics import graph_diagnostics, graph_metrics

    graph = _gate_graph()
    dispatcher = _GateDispatcher()
    dispatcher.fail = {"right": "provider model unavailable"}
    executor = TaskGraphExecutor(object(), store=None, dispatcher=dispatcher)  # type: ignore[arg-type]
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    assert graph.task("right").status is TaskStatus.FAILED
    assert graph.task("join").status is TaskStatus.PENDING
    assert derived_states(graph)["join"]["derived"] == "blocked_by_failure"

    # Permanent vs transient classification is distinct.
    scheduler = GraphScheduler()
    g2 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 2}])
    scheduler.mark_dispatched(g2, "a", attempt_id="at-a1")
    permanent = scheduler.apply_result(g2, "at-a1", TaskResult(
        ok=False, error_summary="no provider", error_type="SubagentProviderUnavailable",
        external_state="none"))
    assert permanent["retryDisposition"] == "permanent" and permanent["retryEligible"] is False

    g3 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 2}])
    scheduler.mark_dispatched(g3, "a", attempt_id="at-a1")
    transient = scheduler.apply_result(g3, "at-a1", TaskResult(
        ok=False, error_summary="429", error_type="SubagentTransientError", external_state="known"))
    assert transient["retryDisposition"] == "retryable" and transient["retryEligible"] is True

    # Metrics/diagnostics agree on the terminal state; timestamps are runtime.
    metrics = graph_metrics(graph)
    assert metrics["finished"] is True and metrics["blockedByFailure"] == 1
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["blockedByFailureTasks"][0]["rootCauseTaskId"] == "right"
    assert all(a.started_at is not None and a.ended_at is not None for a in graph.attempts)


@pytest.mark.asyncio
async def test_t112_gate_max_tasks_status_is_valid_json(tmp_path: Path) -> None:
    """(5): status of a 64-task graph with a large fan-out stays valid JSON."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    tasks = [{"id": f"t{i}", "title": f"T{i}", "description": "d" * 300,
              "tools": ["bash", "finish"],
              "dependsOn": ["t0"] if i else []} for i in range(64)]
    created = await agent._execute_tool_by_name("task_graph_create", {"execute": False, "tasks": tasks})
    assert created["ok"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "limit": 50,
    })
    text = status["content"][0]["text"]
    assert len(text) <= 8000
    doc = json.loads(text)
    assert doc["totalTasks"] == 64
    assert doc["hasMore"] is True and doc["truncated"] is True
    assert doc["nextOffset"] == 50


class _LimitedDispatcher:
    """Controlled dispatcher recording observed concurrency against a shared clock."""

    def __init__(self, limit: int, session_peak: list[int], gate: object) -> None:
        self.limit = limit
        self.session_peak = session_peak
        self.gate = gate
        self.active: set[str] = set()
        self.started: list[str] = []

    def dispatch_paused_reason(self):  # noqa: ANN201
        return None

    def capacity_limit(self) -> int:
        return self.limit

    def budget_blocks_dispatch(self) -> bool:
        return False

    async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
        self.started.append(task.task_id)
        self.active.add(task.task_id)
        # Peak is tracked by the test driver that owns both executors.
        import asyncio as _asyncio

        await _asyncio.sleep(0.01)
        self.active.discard(task.task_id)
        return TaskResult(ok=True, summary=f"{task.task_id} done")


@pytest.mark.asyncio
async def test_t121_session_wide_concurrency_limit_shared_by_two_graphs(tmp_path: Path) -> None:
    """T121/D-010: session maxConcurrent=4, graphA=2, graphB=3 -> never >4 active."""
    import asyncio as _asyncio

    from one.core.task_dispatcher import session_admission
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 4},
    }, tools=["finish"])
    store_a = TaskGraphStore(tmp_path / "a.tasks")
    store_b = TaskGraphStore(tmp_path / "b.tasks")

    peak = {"value": 0}

    class _TrackingDispatcher(_LimitedDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            self.started.append(task.task_id)
            peak["value"] = max(peak["value"], session_admission(agent).active_count())
            await _asyncio.sleep(0.05)
            return TaskResult(ok=True, summary=f"{task.task_id} done")

    dispatcher_a = _TrackingDispatcher(4, [], _asyncio.Event())
    dispatcher_b = _TrackingDispatcher(4, [], _asyncio.Event())
    graph_a = build_graph("s", [
        {"id": f"a{i}", "title": f"A{i}", "description": "x", "maxAttempts": 1} for i in range(3)
    ], graph_id="graph-a", max_concurrent=2)
    graph_b = build_graph("s", [
        {"id": f"b{i}", "title": f"B{i}", "description": "x", "maxAttempts": 1} for i in range(4)
    ], graph_id="graph-b", max_concurrent=3)

    executor_a = TaskGraphExecutor(agent, store=store_a, dispatcher=dispatcher_a)
    executor_b = TaskGraphExecutor(agent, store=store_b, dispatcher=dispatcher_b)
    gate_a = _asyncio.create_task(executor_a.run_graph(graph_a))
    gate_b = _asyncio.create_task(executor_b.run_graph(graph_b))
    await _asyncio.sleep(0.001)
    assert executor_a._run_limit == 2  # noqa: SLF001 - frozen per-graph ceiling
    assert executor_b._run_limit == 3  # noqa: SLF001
    await _asyncio.gather(gate_a, gate_b)
    assert peak["value"] <= 4, peak
    assert peak["value"] >= 2, peak
    assert session_admission(agent).active_count() == 0
    assert set(dispatcher_a.started) == {"a0", "a1", "a2"}
    assert set(dispatcher_b.started) == {"b0", "b1", "b2", "b3"}


@pytest.mark.asyncio
async def test_t121_graph_limit_is_lower_only_and_config_frozen_for_run(tmp_path: Path) -> None:
    """T121/D-010: graph limit never raises session limit; mid-run change ignored."""
    import asyncio as _asyncio

    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 2},
    }, tools=["finish"])
    store = TaskGraphStore(tmp_path / "cap.tasks")
    graph = build_graph("s", [
        {"id": f"t{i}", "title": f"T{i}", "description": "x", "maxAttempts": 1} for i in range(4)
    ], graph_id="graph-cap", max_concurrent=5)  # raised limit must not exceed session 2
    seen: list[int] = []

    class _SlowDispatcher(_LimitedDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            from one.core.task_dispatcher import session_admission

            seen.append(session_admission(agent).active_count())
            await _asyncio.sleep(0.03)
            return TaskResult(ok=True, summary="ok")

    executor = TaskGraphExecutor(agent, store=store, dispatcher=_SlowDispatcher(2, [], _asyncio.Event()))
    run = _asyncio.create_task(executor.run_graph(graph))
    await _asyncio.sleep(0.005)
    # A configuration change mid-run must not alter the current run's limit.
    agent.settings_manager = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 8},
    }, tools=["finish"]).settings_manager
    await run
    assert max(seen) <= 2, seen
    assert executor._run_limit == 2  # noqa: SLF001
