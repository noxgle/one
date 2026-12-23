"""Unit tests: deterministic DAG validator and replan rules."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest

from one.core.task_graph import TaskAttempt, TaskDependency, TaskGraph, TaskNode, TaskStatus
from one.core.task_graph_scheduler import GraphScheduler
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


# ── T042 / P9-002: order-independent derived states ────────────────────────


@pytest.mark.parametrize("order", [
    ["a", "b", "c"], ["a", "c", "b"], ["b", "a", "c"],
    ["b", "c", "a"], ["c", "a", "b"], ["c", "b", "a"],
])
def test_derived_states_are_independent_of_graph_tasks_order(order: list[str]) -> None:
    """T042: same topology, any task array order, identical derived mapping."""
    tasks = {
        "a": TaskNode("a", "A", status=TaskStatus.COMPLETED),
        "b": TaskNode("b", "B"),
        "c": TaskNode("c", "C"),
    }
    deps = {
        "a": None,
        "b": TaskDependency("b", "a", "failed"),
        "c": TaskDependency("c", "b", "success"),
    }
    graph = _graph([tasks[name] for name in order],
                   [deps[name] for name in order if deps[name] is not None])
    states = derived_states(graph)
    by_id = {name: {key: states[name][key] for key in ("derived", "reason", "dependencies",
                                                        "dependents", "conditions")}
             for name in ("a", "b", "c")}
    assert by_id == {
        "a": {"derived": "completed", "reason": None, "dependencies": [],
              "dependents": ["b"], "conditions": {}},
        "b": {"derived": "blocked_by_condition", "reason": "condition_not_met:a:failed",
              "dependencies": ["a"], "dependents": ["c"], "conditions": {"a": "failed"}},
        "c": {"derived": "blocked_by_condition", "reason": "condition_not_met:a:failed",
              "dependencies": ["b"], "dependents": [], "conditions": {"b": "success"}},
    }


@pytest.mark.parametrize("order", [
    ["a", "b", "c", "d"], ["d", "c", "b", "a"], ["b", "c", "d", "a"],
    ["c", "d", "a", "b"], ["d", "b", "a", "c"],
])
def test_completed_and_failed_conditions_do_not_deadlock_after_blocked_predecessor(
    order: list[str],
) -> None:
    """T042/T047: completed/failed over a permanently blocked predecessor is unresolvable."""
    # a failed -> b (success) is blocked_by_failure.  c waits for b with
    # condition=failed: b never becomes terminal, so c is blocked_by_condition.
    # d waits for b with condition=completed: also blocked_by_condition.
    # e (failed) on failed predecessor b: condition IS satisfied by a terminal
    # predecessor, so a failed-over-failed chain must stay runnable.
    tasks = {
        "a": TaskNode("a", "A", status=TaskStatus.FAILED),
        "b": TaskNode("b", "B"),
        "c": TaskNode("c", "C"),
        "d": TaskNode("d", "D"),
    }
    deps = [
        TaskDependency("b", "a", "success"),
        TaskDependency("c", "b", "failed"),
        TaskDependency("d", "b", "completed"),
    ]
    graph = _graph([tasks[name] for name in order], deps)
    states = derived_states(graph)
    assert states["b"]["derived"] == "blocked_by_failure"
    assert states["c"]["derived"] == "blocked_by_condition"
    assert "b" in states["c"]["reason"]
    assert states["d"]["derived"] == "blocked_by_condition"
    assert "b" in states["d"]["reason"]


def test_derived_states_healthy_condition_chains_are_ready_or_blocked() -> None:
    """Sanity: normal chains (no permanent block) are unaffected by the fix."""
    graph = _graph(
        [TaskNode("a", "A", status=TaskStatus.COMPLETED),
         TaskNode("b", "B"), TaskNode("c", "C"),
         TaskNode("d", "D")],
        [TaskDependency("b", "a", "failed"),    # a succeeded → b condition unmet
         TaskDependency("c", "a", "completed"),  # a completed → c ready
         TaskDependency("d", "c", "success")],   # c pending → d blocked waiting
    )
    states = derived_states(graph)
    assert states["b"]["derived"] == "blocked_by_condition"
    assert states["c"]["derived"] == "ready"
    assert states["d"]["derived"] == "blocked"
    assert states["d"]["reason"] == "waiting_for:c"


# ── Runda 2 / T072–T073: multi-blocker graphs are order-independent ───────


@pytest.mark.parametrize("order", [
    ["d", "c", "b", "a", "e"], ["b", "d", "c", "a", "e"], ["c", "b", "d", "e", "a"],
    ["e", "a", "d", "b", "c"], ["a", "e", "b", "d", "c"],
])
def test_two_independent_blockers_classify_every_task_deterministically(order: list[str]) -> None:
    """T072/T073: failure and condition blockers never race on task order."""
    tasks = {
        "a": TaskNode("a", "A", status=TaskStatus.COMPLETED),
        "e": TaskNode("e", "E", status=TaskStatus.FAILED),
        "d": TaskNode("d", "D"),
        "b": TaskNode("b", "B"),
        "c": TaskNode("c", "C"),
    }
    deps = [
        TaskDependency("d", "a", "failed"),
        TaskDependency("b", "e", "success"),
        TaskDependency("c", "b", "success"),
        TaskDependency("c", "d", "success"),
    ]
    graph = _graph([tasks[name] for name in order], deps)
    states = derived_states(graph)
    mapping = {name: (states[name]["derived"], states[name]["reason"])
               for name in sorted(tasks)}
    assert mapping["d"] == ("blocked_by_condition", "condition_not_met:a:failed")
    assert mapping["b"] == ("blocked_by_failure", "dependency_failed")
    # Documented precedence: a real upstream failure wins over the condition.
    assert mapping["c"] == ("blocked_by_failure", "dependency_failed")
    assert mapping["a"][0] == "completed" and mapping["e"][0] == "failed"


@pytest.mark.parametrize("order", [["x", "y", "z"], ["z", "y", "x"], ["y", "x", "z"]])
def test_completed_and_failed_conditions_over_condition_blocker(order: list[str]) -> None:
    """T073: `completed`/`failed` over a condition-blocked predecessor is unresolvable."""
    tasks = {
        "x": TaskNode("x", "X", status=TaskStatus.COMPLETED),
        "y": TaskNode("y", "Y"),
        "z": TaskNode("z", "Z"),
    }
    deps = [
        TaskDependency("y", "x", "failed"),      # condition never met
        TaskDependency("z", "y", "completed"),   # y can never be terminal
    ]
    graph = _graph([tasks[name] for name in order], deps)
    states = derived_states(graph)
    assert states["y"]["derived"] == "blocked_by_condition"
    assert states["z"]["derived"] == "blocked_by_condition"
    assert "y" in states["z"]["reason"]


# ── Runda 2 / T073: reason semantics over a permanently blocked predecessor ─


@pytest.mark.parametrize("order", [["a", "b", "c"], ["c", "b", "a"], ["b", "a", "c"]])
def test_success_dependent_of_condition_blocked_is_blocked_by_condition(order: list[str]) -> None:
    """T073: a permanently blocked predecessor makes `success` unsatisfiable too."""
    tasks = {
        "a": TaskNode("a", "A", status=TaskStatus.COMPLETED),
        "b": TaskNode("b", "B"),
        "c": TaskNode("c", "C"),
    }
    deps = [
        TaskDependency("b", "a", "failed"),   # never met: A succeeded
        TaskDependency("c", "b", "success"),  # B can never complete
    ]
    graph = _graph([tasks[name] for name in order], deps)
    states = derived_states(graph)
    assert states["b"]["derived"] == "blocked_by_condition"
    assert states["c"]["derived"] == "blocked_by_condition"
    assert GraphScheduler().is_finished(graph) is True
