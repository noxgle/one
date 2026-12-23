"""Unit tests: deterministic DAG validator and replan rules."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest

from one.core.task_graph import TaskAttempt, TaskDependency, TaskGraph, TaskNode, TaskStatus
from one.core.task_graph_validator import (
    GraphValidationError,
    derived_states,
    validate_graph,
    validate_replan,
)


def _graph(tasks: list[TaskNode], deps: list[TaskDependency], *, revision: int = 1) -> TaskGraph:
    return TaskGraph("g", "s", revision=revision, tasks=tuple(tasks), dependencies=tuple(deps))


def test_valid_graph_passes_without_mutation() -> None:
    graph = _graph([TaskNode("a", "A"), TaskNode("b", "B")], [TaskDependency("b", "a")])
    before = graph.to_dict()
    validate_graph(graph)
    assert graph.to_dict() == before


@pytest.mark.parametrize("deps", [
    [TaskDependency("a", "b"), TaskDependency("b", "a")],
    [TaskDependency("a", "b"), TaskDependency("b", "c"), TaskDependency("c", "a")],
])
def test_direct_and_indirect_cycles_rejected(deps: list[TaskDependency]) -> None:
    ids = {task for dep in deps for task in (dep.task_id, dep.depends_on)}
    graph = _graph([TaskNode(name, name) for name in sorted(ids)], deps)
    with pytest.raises(GraphValidationError, match="cycle"):
        validate_graph(graph)


def test_unknown_and_self_reference_and_duplicate_edges_rejected() -> None:
    with pytest.raises(ValueError, match="self-dependency"):
        TaskDependency("a", "a")
    with pytest.raises(GraphValidationError, match="unknown"):
        validate_graph(_graph([TaskNode("a", "A")], [TaskDependency("b", "a")]))
    with pytest.raises(GraphValidationError, match="duplicate"):
        validate_graph(_graph([TaskNode("a", "A"), TaskNode("b", "B")],
                              [TaskDependency("b", "a"), TaskDependency("b", "a")]))


def test_limits_and_no_terminal_rejected() -> None:
    with pytest.raises(GraphValidationError, match="at least one task"):
        validate_graph(_graph([], []))
    with pytest.raises(GraphValidationError, match="maximum"):
        validate_graph(_graph([TaskNode("a", "A"), TaskNode("b", "B")], []), max_tasks=1)
    with pytest.raises(GraphValidationError, match="max_ready_parallelism"):
        validate_graph(_graph([TaskNode("a", "A"), TaskNode("b", "B")], []), max_ready_parallelism=1)


def test_derived_states_reflect_failures_and_independent_branches() -> None:
    graph = _graph(
        [TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("b", "B"),
         TaskNode("c", "C"), TaskNode("root", "R")],
        [TaskDependency("b", "a"), TaskDependency("root", "b"), TaskDependency("root", "c")],
    )
    states = derived_states(graph)
    assert states["a"]["derived"] == "failed"
    assert states["b"]["derived"] == "blocked_by_failure"
    assert states["c"]["derived"] == "ready"
    # Failure propagates transitively through the dependency chain.
    assert states["root"]["derived"] == "blocked_by_failure"


def test_failure_chain_propagates_blocked_by_failure_transitively() -> None:
    graph = _graph(
        [TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("b", "B"), TaskNode("c", "C")],
        [TaskDependency("b", "a"), TaskDependency("c", "b")],
    )
    states = derived_states(graph)
    assert states["b"]["derived"] == "blocked_by_failure"
    assert states["c"]["derived"] == "blocked_by_failure"


def test_replan_rejects_changes_to_running_or_completed_tasks() -> None:
    before = _graph([
        TaskNode("done", "Done", status=TaskStatus.COMPLETED),
        TaskNode("run", "Run", status=TaskStatus.RUNNING),
        TaskNode("tail", "Tail"),
    ], [TaskDependency("run", "done"), TaskDependency("tail", "run")], revision=1)
    # Legal replan appends a new task without touching active nodes.
    after = _graph([
        TaskNode("done", "Done", status=TaskStatus.COMPLETED),
        TaskNode("run", "Run", status=TaskStatus.RUNNING),
        TaskNode("tail", "Tail"),
        TaskNode("extra", "Extra"),
    ], [TaskDependency("run", "done"), TaskDependency("tail", "run"),
        TaskDependency("extra", "tail")], revision=2)
    validate_replan(before, after)
    # Cannot change dependencies of running/completed.
    bad = _graph([
        TaskNode("done", "Done", status=TaskStatus.COMPLETED),
        TaskNode("run", "Run", status=TaskStatus.RUNNING),
        TaskNode("tail", "Tail"),
    ], [], revision=2)
    with pytest.raises(GraphValidationError, match="dependencies"):
        validate_replan(before, bad)
    # Cannot remove completed task.
    removed = _graph([
        TaskNode("run", "Run", status=TaskStatus.RUNNING),
        TaskNode("tail", "Tail"),
    ], [], revision=2)
    with pytest.raises(GraphValidationError, match="remove"):
        validate_replan(before, removed)
    # Cannot rewrite attempt trace.
    before_attempt = TaskGraph("g", "s", revision=1, tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),),
                               attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.COMPLETED),))
    rewritten = TaskGraph("g", "s", revision=2, tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),),
                          attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.FAILED),))
    with pytest.raises(GraphValidationError, match="rewrite"):
        validate_replan(before_attempt, rewritten)
    # Revision must increase.
    with pytest.raises(GraphValidationError, match="revision"):
        validate_replan(after, after)
