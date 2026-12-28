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
    # D-002: dependsOn may change only for a task without attempt history; a
    # task that already started keeps its recorded dependency edges.
    attempted = {attempt.task_id for attempt in before.attempts}
    for task_id in attempted:
        old_dep = {pair for pair in old_deps if pair[0] == task_id}
        new_dep = {pair for pair in new_deps if pair[0] == task_id}
        if old_dep != new_dep:
            raise GraphValidationError(
                f"cannot change dependencies of task {task_id} with attempt history; "
                "add a new task instead"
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


def graph_is_finished(graph: TaskGraph, *, states: dict[str, dict[str, Any]] | None = None) -> bool:
    """Single definition of "no further work can run without a replan" (T095).

    Shared by ``GraphScheduler.is_finished()``, metrics, RPC and TUI so all
    derived block kinds (``blocked_by_failure``, ``blocked_by_interrupted``
    and ``blocked_by_condition``) count as finished.  A task that is still pending and neither terminal nor blocked is
    not finished; the executor's deadlock guard stays a readable error.
    """
    states = states if states is not None else derived_states(graph)
    terminal = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED}
    return all(
        task.status in terminal
        or states[task.task_id]["derived"] in (
            "blocked_by_failure", "blocked_by_interrupted", "blocked_by_condition",
        )
        for task in graph.tasks
    )


def graph_outcome(graph: TaskGraph, *, states: dict[str, dict[str, Any]] | None = None) -> str:
    """Terminal outcome of a graph, separate from ``finished`` (T114, D-002).

    ``finished`` only means "no further work can run without a replan"; it
    must never be read as success.  The closed set is:

    * ``in_progress`` — not finished (pending work, active attempt or a wait);
    * ``success`` — finished and every task completed;
    * ``blocked`` — finished with at least one blocked task (terminal block,
      not a policy pause);
    * ``partial`` — finished with completed work and a failed/cancelled task;
    * ``failed`` — finished and nothing completed (or only cancellations).
    """
    states = states if states is not None else derived_states(graph)
    if not graph_is_finished(graph, states=states):
        return "in_progress"
    statuses = [task.status for task in graph.tasks]
    derived = [states[task.task_id]["derived"] for task in graph.tasks]
    if all(status is TaskStatus.COMPLETED for status in statuses):
        return "success"
    if any(item in ("blocked_by_failure", "blocked_by_interrupted", "blocked_by_condition") for item in derived):
        return "blocked"
    has_failed = any(status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED)
                     for status in statuses)
    has_completed = any(status is TaskStatus.COMPLETED for status in statuses)
    if has_failed and has_completed:
        return "partial"
    return "failed"


def derived_states(graph: TaskGraph) -> dict[str, dict[str, Any]]:
    """Compute derived states (ready/blocked/blocked_by_failure/blocked_by_interrupted/blocked_by_condition).

    Derived states are never persisted.  Dependency conditions are a closed set
    (no free-form expressions): ``success`` waits for a completed predecessor,
    ``completed`` accepts any terminal predecessor, and ``failed`` triggers only
    when the predecessor terminated without success (for example a
    compensation/cleanup task).

    Three blocking sets are computed independently to a monotone fixpoint:

    * ``failure_blocked`` — a failed/cancelled predecessor or a task blocked
      by one; it propagates through ``success`` dependencies only.
    * ``interrupted_blocked`` — an interrupted predecessor or a task blocked
      by one; it also propagates through ``success`` dependencies only.
    * ``condition_blocked`` — a ``failed`` dependency whose predecessor
      already succeeded, or any dependency that can never become terminal (a
      blocked predecessor), which makes ``completed``/``failed``
      unsatisfiable too.

    Classification precedence is explicit: ``blocked_by_failure`` wins over
    ``blocked_by_interrupted``, which wins over ``blocked_by_condition``
    when multiple causes apply. The fixpoint makes the result independent of
    task and dependency iteration order.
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
    failed_states = {TaskStatus.FAILED, TaskStatus.CANCELLED}
    # Keep interruptions distinct from failure/cancellation: a dependent
    # success-edge may proceed after the Main Agent resumes/reconciles the
    # interrupted predecessor.
    failure_blocked: dict[str, str] = {
        task.task_id: ("dependency_cancelled" if task.status is TaskStatus.CANCELLED
                       else "dependency_failed")
        for task in graph.tasks
        if task.status in failed_states
    }
    interrupted_blocked: dict[str, str] = {
        task.task_id: "dependency_interrupted"
        for task in graph.tasks
        if task.status is TaskStatus.INTERRUPTED
    }
    condition_blocked: dict[str, str] = {}
    changed = True
    while changed:
        changed = False
        for task in graph.tasks:
            if task.status is not TaskStatus.PENDING:
                continue
            task_id = task.task_id
            for dep in by_task[task_id]:
                condition = conditions.get((task_id, dep), "success")
                dep_status = statuses[dep]
                dep_terminal = dep_status in terminal
                if condition == "success" and dep in failure_blocked:
                    if task_id not in failure_blocked:
                        failure_blocked[task_id] = failure_blocked[dep]
                        changed = True
                if condition == "success" and dep in interrupted_blocked:
                    if task_id not in interrupted_blocked:
                        interrupted_blocked[task_id] = f"dependency_interrupted:{dep}"
                        changed = True
                # A dependency that can never become terminal makes every
                # non-success condition unsatisfiable as well.
                dep_unreachable = (
                    dep in failure_blocked or dep in interrupted_blocked or dep in condition_blocked
                )
                condition_satisfied_by_terminal = (
                    dep_terminal and (
                        condition == "completed"
                        or (condition == "failed" and dep_status is not TaskStatus.COMPLETED)
                    )
                )
                if condition != "success" and dep_unreachable and not condition_satisfied_by_terminal:
                    if task_id not in condition_blocked:
                        condition_blocked[task_id] = f"condition_not_met:{dep}:{condition}"
                        changed = True
                if condition == "success" and dep in condition_blocked:
                    if task_id not in condition_blocked:
                        condition_blocked[task_id] = condition_blocked[dep]
                        changed = True
                if condition == "failed" and dep_status is TaskStatus.COMPLETED:
                    if task_id not in condition_blocked:
                        condition_blocked[task_id] = f"condition_not_met:{dep}:failed"
                        changed = True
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
        elif task.task_id in failure_blocked:
            # A failed/cancelled predecessor wins when several causes coexist.
            derived, reason = "blocked_by_failure", failure_blocked[task.task_id]
        elif task.task_id in interrupted_blocked:
            derived, reason = "blocked_by_interrupted", interrupted_blocked[task.task_id]
        elif task.task_id in condition_blocked:
            derived, reason = "blocked_by_condition", condition_blocked[task.task_id]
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
