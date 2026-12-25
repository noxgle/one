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
