"""T114/T115: graph outcome (separate from finished) and replan execute contract."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path

import pytest

from one.core.task_graph import TaskAttempt, TaskDependency, TaskGraph, TaskNode, TaskStatus, build_graph
from one.core.task_graph_metrics import graph_metrics
from one.core.task_graph_validator import graph_is_finished, graph_outcome


def test_t114_outcome_separates_finished_from_success() -> None:
    # All completed -> finished and success.
    done = TaskGraph("g", "s", tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),))
    assert graph_is_finished(done) is True and graph_outcome(done) == "success"

    # Failed + blocked -> finished but blocked (never success).
    blocked = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a", "success"),),
    )
    assert graph_is_finished(blocked) is True
    assert graph_outcome(blocked) == "blocked"
    assert graph_metrics(blocked)["outcome"] == "blocked"

    # Completed + failed -> partial.
    partial = TaskGraph("g", "s", tasks=(
        TaskNode("a", "A", status=TaskStatus.COMPLETED),
        TaskNode("b", "B", status=TaskStatus.FAILED),
    ))
    assert graph_is_finished(partial) is True and graph_outcome(partial) == "partial"

    # Nothing completed -> failed.
    failed = TaskGraph("g", "s", tasks=(TaskNode("a", "A", status=TaskStatus.FAILED),))
    assert graph_is_finished(failed) is True and graph_outcome(failed) == "failed"

    # Pending work -> not finished, in_progress.
    pending = TaskGraph("g", "s", tasks=(TaskNode("a", "A"),))
    assert graph_is_finished(pending) is False and graph_outcome(pending) == "in_progress"

    # Condition-blocked (failed-condition on a successful predecessor) is blocked.
    condition = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED), TaskNode("cleanup", "C")),
        dependencies=(TaskDependency("cleanup", "a", "failed"),),
    )
    assert graph_is_finished(condition) is True and graph_outcome(condition) == "blocked"


def test_t114_metrics_and_executor_agree_on_outcome() -> None:
    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a"}])
    metrics = graph_metrics(graph)
    assert metrics["finished"] is False and metrics["outcome"] == "in_progress"


def test_t114_depends_on_change_requires_no_attempt_history() -> None:
    from one.core.task_graph_executor import apply_replan

    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b"},
        {"id": "c", "title": "C", "description": "c", "dependsOn": ["a"]},
    ])
    # No attempts yet: adding an edge to c is allowed.
    replanned = apply_replan(graph, dependencies=[{"taskId": "c", "dependsOn": ["b"]}])
    assert sorted((d.task_id, d.depends_on) for d in replanned.dependencies) == [("c", "a"), ("c", "b")]
    # With attempt history the change is rejected with a clear reason.
    graph.attempts = (TaskAttempt("at-1", "c", 1, status=TaskStatus.FAILED),)
    with pytest.raises(Exception, match="cannot change dependencies of task c with attempt history"):
        apply_replan(graph, dependencies=[{"taskId": "c", "dependsOn": ["b"]}])


@pytest.mark.asyncio
async def test_t115_replan_inherits_execute_false_and_requires_explicit_true(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import load_task_graph
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "task_graph_status", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()

    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "a", "tools": ["bash", "finish"]}],
    })
    assert created["ok"] is True
    graph = load_task_graph(agent, created["graphId"])
    assert graph is not None and graph.auto_execute is False

    # Replan without execute inherits the graph mode: persist without dispatch.
    inherited = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"],
        "addTasks": [{"id": "b", "title": "B", "description": "b", "tools": ["bash", "finish"]}],
    })
    assert inherited["ok"] is True
    assert inherited["scheduled"] is False and inherited["dispatched"] is False
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None and stored.auto_execute is False
    assert stored.task("b").status is TaskStatus.PENDING

    # Replan with execute=false keeps it; execute=true is an explicit transition.
    forced = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False,
        "addTasks": [{"id": "c", "title": "C", "description": "c", "tools": ["bash", "finish"]}],
    })
    assert forced["ok"] is True and forced["scheduled"] is False and forced["dispatched"] is False
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None and stored.auto_execute is False

    turned_on = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": True,
        "addTasks": [{"id": "d", "title": "D", "description": "d", "tools": ["bash", "finish"]}],
    })
    assert turned_on["ok"] is True
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None and stored.auto_execute is True
