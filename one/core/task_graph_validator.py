"""Deterministic Task DAG validator: graph invariants, limits and replan rules."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import Any

from one.core.task_graph import MAX_DEPENDENCIES, MAX_TASKS, TaskGraph, TaskNode, TaskStatus

#: Maximum logical tasks allowed to be ready at one time (a sanity bound; the
#: runtime concurrency limit is enforced separately by the scheduler).
MAX_READY_PARALLELISM = MAX_TASKS


class GraphValidationError(ValueError):
    """A TaskGraph violates a structural invariant or a configured limit."""


def _cycle_path(exc: CycleError) -> str:
    cycle = exc.args[1] if len(exc.args) > 1 else ()
    return " -> ".join(str(item) for item in cycle)


def validate_graph(
    graph: TaskGraph,
    *,
    max_tasks: int = MAX_TASKS,
    max_dependencies: int = MAX_DEPENDENCIES,
    max_ready_parallelism: int = MAX_READY_PARALLELISM,
    require_terminal: bool = True,
) -> None:
    """Validate *graph* without mutating it; raise GraphValidationError on any violation."""
    if not graph.tasks:
        raise GraphValidationError("graph must contain at least one task")
    if len(graph.tasks) > max_tasks:
        raise GraphValidationError(f"graph has {len(graph.tasks)} tasks, maximum is {max_tasks}")
    if len(graph.dependencies) > max_dependencies:
        raise GraphValidationError(
            f"graph has {len(graph.dependencies)} dependencies, maximum is {max_dependencies}"
        )
    ids = [task.task_id for task in graph.tasks]
    if len(set(ids)) != len(ids):
        raise GraphValidationError("task_id values must be unique")
    id_set = set(ids)
    seen_edges: set[tuple[str, str]] = set()
    graph_nodes: dict[str, set[str]] = {task_id: set() for task_id in ids}
    for dep in graph.dependencies:
        if dep.task_id == dep.depends_on:
            raise GraphValidationError(f"self-dependency on task {dep.task_id}")
        for endpoint, label in ((dep.task_id, "task"), (dep.depends_on, "dependency")):
            if endpoint not in id_set:
                raise GraphValidationError(f"unknown {label} reference in dependency: {endpoint}")
        edge = (dep.task_id, dep.depends_on)
        if edge in seen_edges:
            raise GraphValidationError(f"duplicate dependency edge: {dep.task_id} -> {dep.depends_on}")
        seen_edges.add(edge)
        graph_nodes[dep.task_id].add(dep.depends_on)
    sorter = TopologicalSorter(graph_nodes)
    try:
        order = list(sorter.static_order())
    except CycleError as exc:
        raise GraphValidationError(f"task graph contains a cycle: {_cycle_path(exc)}") from exc
    if len(order) != len(ids):
        raise GraphValidationError("task graph contains a cycle or unreachable tasks")
    if require_terminal:
        has_dependents = {dep.depends_on for dep in graph.dependencies}
        terminal = [task_id for task_id in ids if task_id not in has_dependents]
        if not terminal:
            raise GraphValidationError("graph must contain at least one terminal task")
    # Replan/deadlock guard: pending roots are all ready initially, so a
    # pathological fully-parallel layer beyond the configured bound is rejected.
    if max_ready_parallelism > 0:
        ready_roots = [task.task_id for task in graph.tasks
                       if not any(dep.task_id == task.task_id for dep in graph.dependencies)
                       and task.status == TaskStatus.PENDING]
        if len(ready_roots) > max_ready_parallelism:
            raise GraphValidationError(
                f"{len(ready_roots)} ready tasks exceed max_ready_parallelism {max_ready_parallelism}"
            )
    attempt_ids = [attempt.attempt_id for attempt in graph.attempts]
    if len(attempt_ids) != len(set(attempt_ids)):
        raise GraphValidationError("attempt_id values must be unique")
    for attempt in graph.attempts:
        if attempt.task_id not in id_set:
            raise GraphValidationError(f"attempt {attempt.attempt_id} references unknown task {attempt.task_id}")


def validate_replan(
    before: TaskGraph,
    after: TaskGraph,
    *,
    task_map_before: dict[str, TaskNode] | None = None,
) -> None:
    """Validate that *after* is a legal replan of *before*.

    Running and completed tasks (and their dependencies or identity) cannot be
    removed or altered.  New tasks may be appended only if they reference
    existing or newly added tasks, and the resulting graph must be acyclic.
    """
    validate_graph(after)
    if after.graph_id != before.graph_id:
        raise GraphValidationError("replan cannot change graph_id")
    if after.session_id != before.session_id:
        raise GraphValidationError("replan cannot change session_id")
    if after.revision <= before.revision:
        raise GraphValidationError("replan must increment revision")
    old_tasks = task_map_before or before.task_map
    new_tasks = after.task_map
    old_deps = {(dep.task_id, dep.depends_on, dep.condition) for dep in before.dependencies}
    new_deps = {(dep.task_id, dep.depends_on, dep.condition) for dep in after.dependencies}
    for task_id, old in old_tasks.items():
        if old.status in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT, TaskStatus.COMPLETED):
            if task_id not in new_tasks:
                raise GraphValidationError(f"cannot remove active or completed task {task_id}")
            new = new_tasks[task_id]
            old_dep = {pair for pair in old_deps if pair[0] == task_id}
            new_dep = {pair for pair in new_deps if pair[0] == task_id}
            if old_dep != new_dep:
                raise GraphValidationError(f"cannot change dependencies of active or completed task {task_id}")
            for field in ("title", "description", "status", "priority", "max_attempts",
                          "preset", "model", "tools", "mcp_servers", "timeout_sec", "order",
                          "external_state", "result_summary", "error_summary",
                          "retry_backoff_sec", "retry_not_before",
                          "created_at", "updated_at"):
                if getattr(old, field) != getattr(new, field):
                    raise GraphValidationError(
                        f"cannot change {field} of active or completed task {task_id}"
                    )
    for old_attempt in before.attempts:
        match = next((a for a in after.attempts if a.attempt_id == old_attempt.attempt_id), None)
        if match is None:
            raise GraphValidationError(
                f"replan cannot drop attempt history for {old_attempt.task_id}"
            )
        if match != old_attempt:
            raise GraphValidationError(
                f"replan cannot rewrite attempt {old_attempt.attempt_id}"
            )
    # Running/cancelled status changes on completed/running tasks are caught by
    # the exact-field comparison above.  A task that was terminal in before
    # must remain terminal (no resurrection by replan).
    for task_id, old in old_tasks.items():
        if old.status in (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED):
            new = new_tasks.get(task_id)
            if new is not None and new.status == TaskStatus.PENDING:
                raise GraphValidationError(
                    f"replan cannot reset terminal task {task_id} to pending"
                )


def derived_states(graph: TaskGraph) -> dict[str, dict[str, Any]]:
    """Compute derived states (ready/blocked/blocked_by_failure/blocked_by_condition).

    Derived states are never persisted.  Dependency conditions are a closed set
    (no free-form expressions): ``success`` waits for a completed predecessor,
    ``completed`` accepts any terminal predecessor, and ``failed`` triggers only
    when the predecessor terminated without success (for example a
    compensation/cleanup task).

    The computation is a monotone fixpoint over the dependency graph, so the
    result is a function of the topology only and never of the order of
    ``graph.tasks`` or ``graph.dependencies``:

    * a predecessor that terminated without success (failed/interrupted/
      cancelled) blocks ``success`` dependents as ``blocked_by_failure``;
    * any predecessor that can never become terminal (itself blocked by
      failure or by an unmet condition) makes every dependent condition
      permanently unsatisfiable: ``success`` propagates the condition block,
      while ``completed``/``failed`` become ``blocked_by_condition`` with
      ``condition_not_met:<dep>:<condition>``;
    * a ``failed`` condition on a predecessor that already succeeded is
      ``blocked_by_condition`` (never ready, never a failure).
    """
    statuses = {task.task_id: task.status for task in graph.tasks}
    by_task: dict[str, list[str]] = {task.task_id: [] for task in graph.tasks}
    conditions: dict[tuple[str, str], str] = {}
    for dep in graph.dependencies:
        by_task[dep.task_id].append(dep.depends_on)
        conditions[(dep.task_id, dep.depends_on)] = dep.condition
    for deps in by_task.values():
        deps.sort()
    terminal = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED}
    # Failure-blocking seeds: tasks that terminated without success.  Their
    # `success` dependents inherit the failure block transitively.
    blocked_reason: dict[str, str] = {}
    for task in graph.tasks:
        if task.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
            blocked_reason[task.task_id] = "dependency_failed"
        elif task.status is TaskStatus.CANCELLED:
            blocked_reason[task.task_id] = "dependency_cancelled"
    # Condition-blocking: a `failed` dependency whose predecessor completed
    # successfully (or any dependency that can never become terminal) can never
    # become ready.  Reported separately from failure so it does not look failed.
    condition_reason: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for task in graph.tasks:
            if task.status is not TaskStatus.PENDING:
                continue
            task_id = task.task_id
            if task_id in blocked_reason or task_id in condition_reason:
                continue
            for dep in by_task[task_id]:
                condition = conditions.get((task_id, dep), "success")
                dep_status = statuses[dep]
                if dep in blocked_reason:
                    if condition == "success":
                        # A failure-blocked predecessor never completes, so the
                        # success-dependent task inherits the failure block.
                        blocked_reason[task_id] = blocked_reason[dep]
                        changed = True
                        break
                    if dep_status in terminal:
                        # The predecessor really terminated without success:
                        # `failed` (when it failed) and `completed` accept that.
                        if condition == "failed" and dep_status is not TaskStatus.COMPLETED:
                            continue
                        if condition == "completed":
                            continue
                    condition_reason[task_id] = f"condition_not_met:{dep}:{condition}"
                    changed = True
                    break
                if dep in condition_reason:
                    if condition == "success":
                        condition_reason[task_id] = condition_reason[dep]
                    else:
                        condition_reason[task_id] = f"condition_not_met:{dep}:{condition}"
                    changed = True
                    break
                if condition == "failed" and dep_status is TaskStatus.COMPLETED:
                    condition_reason[task_id] = f"condition_not_met:{dep}:failed"
                    changed = True
                    break
    result: dict[str, dict[str, Any]] = {}
    for task in graph.tasks:
        deps = by_task[task.task_id]
        if task.status is TaskStatus.WAITING_FOR_PARENT_INPUT:
            # Waiting for parent mediation is not a terminal or failed state and
            # adds no dependency edge; the same attempt resumes after an answer.
            derived, reason = "blocked_waiting_input", "waiting_for_parent_input"
        elif task.status != TaskStatus.PENDING:
            derived = task.status.value
            reason = None
        elif task.task_id in blocked_reason:
            derived, reason = "blocked_by_failure", blocked_reason[task.task_id]
        elif task.task_id in condition_reason:
            derived, reason = "blocked_by_condition", condition_reason[task.task_id]
        else:
            waiting: list[str] = []
            for dep in deps:
                condition = conditions.get((task.task_id, dep), "success")
                dep_status = statuses[dep]
                if condition == "success":
                    satisfied = dep_status is TaskStatus.COMPLETED
                elif condition == "completed":
                    satisfied = dep_status in terminal
                elif condition == "failed":
                    satisfied = dep_status in terminal and dep_status is not TaskStatus.COMPLETED
                else:
                    satisfied = False
                if not satisfied:
                    waiting.append(dep)
            if waiting:
                derived, reason = "blocked", f"waiting_for:{','.join(sorted(waiting))}"
            else:
                derived, reason = "ready", None
        result[task.task_id] = {
            "taskId": task.task_id, "status": task.status.value, "derived": derived,
            "reason": reason, "dependencies": sorted(deps),
            "dependents": sorted(task_id for task_id, deps2 in by_task.items() if task.task_id in deps2),
            "conditions": {dep: conditions.get((task.task_id, dep), "success") for dep in sorted(deps)},
        }
    return result
