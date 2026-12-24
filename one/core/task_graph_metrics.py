"""Additive Task DAG metrics derived from the durable graph (never mutates it)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from one.core.task_graph import REFUSAL_RETRY_ERROR_TYPES, TaskGraph, TaskStatus
from one.core.task_graph_validator import derived_states


def graph_metrics(graph: TaskGraph, *, states: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return bounded, additive metrics for one Task DAG snapshot.

    Existing ``RunContext`` reporting is unchanged; token/cost usage remains
    owned by ``RunContext``/``RunHistory``.  All durations are seconds and
    may be ``None`` when a timestamp is unavailable (unknown is not zero).
    """
    states = states if states is not None else derived_states(graph)
    attempts_by_task: dict[str, list[Any]] = {}
    for attempt in graph.attempts:
        attempts_by_task.setdefault(attempt.task_id, []).append(attempt)
    retries = 0
    attempt_durations: list[float] = []
    for task_id, items in attempts_by_task.items():
        retries += max(0, len(items) - 1)
        for attempt in items:
            if attempt.started_at is not None and attempt.ended_at is not None:
                attempt_durations.append(max(0.0, attempt.ended_at - attempt.started_at))
    ready_wait: list[float] = []
    for task in graph.tasks:
        created = task.created_at or 0.0
        if not created:
            continue
        first_start = min(
            (a.started_at for a in attempts_by_task.get(task.task_id, []) if a.started_at is not None),
            default=None,
        )
        if first_start is not None:
            ready_wait.append(max(0.0, first_start - created))
    blocked_by_failure = sum(1 for item in states.values() if item["derived"] == "blocked_by_failure")
    blocked_by_condition = sum(1 for item in states.values() if item["derived"] == "blocked_by_condition")
    retry_backoff_active = sum(
        1 for task in graph.tasks
        if task.status is TaskStatus.PENDING and task.retry_not_before is not None
    )
    now_ts = time.time()
    ready_now = sum(
        1 for task in graph.tasks
        if states[task.task_id]["derived"] == "ready"
        and (task.retry_not_before is None or task.retry_not_before <= now_ts)
    )
    finished = all(
        task.status in (
            TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED,
            TaskStatus.INTERRUPTED,
        ) or states[task.task_id]["derived"] == "blocked_by_failure"
        for task in graph.tasks
    )
    overlap_events: list[tuple[float, int]] = []
    known_intervals = 0
    for attempt in graph.attempts:
        if attempt.started_at is None or attempt.ended_at is None:
            continue
        known_intervals += 1
        start, end = sorted((float(attempt.started_at), float(attempt.ended_at)))
        overlap_events.append((start, 1))
        overlap_events.append((end, -1))
    observed_max_overlap = 0
    running = 0
    for _, delta in sorted(overlap_events, key=lambda item: (item[0], item[1])):
        running += delta
        observed_max_overlap = max(observed_max_overlap, running)
    return {
        "graphId": graph.graph_id,
        "revision": graph.revision,
        "taskCount": len(graph.tasks),
        "dependencyCount": len(graph.dependencies),
        "attemptCount": len(graph.attempts),
        "retryCount": retries,
        "blockedByFailure": blocked_by_failure,
        "blockedByCondition": blocked_by_condition,
        "retryBackoffActive": retry_backoff_active,
        "readyCount": ready_now,
        "finished": finished,
        "statusCounts": {
            status.value: count for status, count in Counter(task.status for task in graph.tasks).items()
        },
        "unknownExternalState": sum(
            1 for task in graph.tasks
            if task.status is not TaskStatus.COMPLETED and task.external_state == "unknown"
        ),
        "attemptDurationSeconds": {
            "count": len(attempt_durations),
            "total": round(sum(attempt_durations), 6) if attempt_durations else 0.0,
            "max": round(max(attempt_durations), 6) if attempt_durations else 0.0,
        },
        "readyWaitSeconds": {
            "count": len(ready_wait),
            "total": round(sum(ready_wait), 6) if ready_wait else 0.0,
            "max": round(max(ready_wait), 6) if ready_wait else 0.0,
        },
        "concurrency": {
            "maxAttemptsPerTask": max((task.max_attempts for task in graph.tasks), default=0),
            "observedMaxOverlap": observed_max_overlap,
            "observedOverlapUnknown": known_intervals < len(graph.attempts),
        },
        "waitingForParentInput": sum(
            1 for task in graph.tasks if task.status is TaskStatus.WAITING_FOR_PARENT_INPUT
        ),
        "waitingInputAttempts": sum(
            1 for attempt in graph.attempts if attempt.status is TaskStatus.WAITING_FOR_PARENT_INPUT
        ),
        "refusedAttempts": sum(
            1 for attempt in graph.attempts
            if attempt.status is TaskStatus.INTERRUPTED
            and attempt.error_type in REFUSAL_RETRY_ERROR_TYPES
        ),
        "retryDispositionCounts": {
            disposition: sum(1 for attempt in graph.attempts
                             if attempt.retry_disposition == disposition)
            for disposition in sorted({attempt.retry_disposition for attempt in graph.attempts
                                       if attempt.retry_disposition})
        },
        "attemptBudgetExhaustedTasks": sum(
            1 for task in graph.tasks
            if task.status in (TaskStatus.FAILED, TaskStatus.INTERRUPTED)
            and sum(1 for attempt in graph.attempts_for(task.task_id)
                    if attempt.status is not TaskStatus.INTERRUPTED
                    or attempt.error_type not in REFUSAL_RETRY_ERROR_TYPES) >= task.max_attempts
        ),
        "tokensAndCost": "owned by RunContext (see run_history_page); not duplicated here",
    }


def graph_diagnostics(graph: TaskGraph, *, states: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Small actionable diagnostics payload for TUI/tools/status."""
    states = states if states is not None else derived_states(graph)
    blocked = [
        {"taskId": task_id, "reason": item["reason"]}
        for task_id, item in states.items() if item["derived"] == "blocked_by_failure"
    ]
    unknown = [task.task_id for task in graph.tasks if task.external_state == "unknown"]
    # T089: a fan-in report task is verified only when an upstream task in its
    # dependency closure is a dedicated verify step (task_id contains "verify").
    incoming: dict[str, list[str]] = {}
    for dep in graph.dependencies:
        incoming.setdefault(dep.task_id, []).append(dep.depends_on)
    unverified_reports: list[str] = []
    for task in graph.tasks:
        deps = incoming.get(task.task_id, [])
        if len(deps) < 2:
            continue
        closure: set[str] = set()
        stack = list(deps)
        while stack:
            current = stack.pop()
            if current in closure:
                continue
            closure.add(current)
            stack.extend(incoming.get(current, []))
        if not any("verify" in ancestor.lower() for ancestor in closure):
            unverified_reports.append(task.task_id)
    return {
        **graph_metrics(graph, states=states),
        "unverifiedReports": unverified_reports,
        "blocked": blocked,
        "unknownExternalStateTasks": unknown,
        "hint": (
            "Unknown external state is never auto-retried; reconcile explicitly with a new attempt."
            if unknown else None
        ),
    }
