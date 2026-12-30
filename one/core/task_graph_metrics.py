"""Additive Task DAG metrics derived from the durable graph (never mutates it)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import time
from collections import Counter
from typing import Any

from one.core.task_graph import REFUSAL_RETRY_ERROR_TYPES, TaskGraph, TaskStatus
from one.core.task_graph_files import (
    MAX_CONFLICT_PARTIES,
    MAX_FILE_CONFLICTS,
    READ_ARTIFACT_KIND,
    conflict_warning_lines,
    file_conflicts,
)
from one.core.task_graph_validator import derived_states, graph_is_finished, graph_outcome

MAX_DIAGNOSTIC_EFFECT_TOOLS = 8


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
    blocked_by_interrupted = sum(1 for item in states.values() if item["derived"] == "blocked_by_interrupted")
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
    # T095: one shared definition, shared with GraphScheduler.is_finished().
    finished = graph_is_finished(graph, states=states)
    # T114: terminal outcome is separate from finished.
    outcome = graph_outcome(graph, states=states)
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
        "blockedByInterrupted": blocked_by_interrupted,
        "blockedByCondition": blocked_by_condition,
        "retryBackoffActive": retry_backoff_active,
        "readyCount": ready_now,
        "finished": finished,
        "outcome": outcome,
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
        # T097: the measured interval is task creation -> first attempt start,
        # i.e. lead time from planning, not time spent in derived=ready.
        "taskLeadTimeSeconds": {
            "count": len(ready_wait),
            "total": round(sum(ready_wait), 6) if ready_wait else 0.0,
            "max": round(max(ready_wait), 6) if ready_wait else 0.0,
        },
        # Deprecated alias kept for additive compatibility; identical value.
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


def _blocked_entries(graph: TaskGraph, states: dict[str, dict[str, Any]],
                     derived: str) -> list[dict[str, Any]]:
    """One diagnostic row per task blocked for the given derived class (T095).

    Rows keep the semantic difference: ``blocked_by_failure`` names a failed or
    cancelled predecessor, ``blocked_by_interrupted`` names an interrupted
    predecessor, and ``blocked_by_condition`` names an unsatisfied condition.
    A blocked dependent is never itself reported as failed.
    """
    incoming: dict[str, list[tuple[str, str]]] = {}
    for dep in graph.dependencies:
        incoming.setdefault(dep.task_id, []).append((dep.depends_on, dep.condition))
    rows: list[dict[str, Any]] = []
    for task in graph.tasks:
        item = states.get(task.task_id)
        if item is None or item["derived"] != derived:
            continue
        reason = str(item.get("reason") or derived)
        predecessor = None
        if ":" in reason:
            parts = reason.split(":")
            # condition_not_met:<dep>:<condition> or waiting_for:<ids>
            if len(parts) >= 3 and parts[0] == "condition_not_met":
                predecessor = parts[1]
                condition = parts[2]
            else:
                predecessor = parts[1]
                condition = None
        else:
            condition = None
        if predecessor is None:
            # Resolve the concrete predecessor from the dependency edges.
            deps = incoming.get(task.task_id, [])
            if derived == "blocked_by_failure":
                failed = [dep for dep, _ in deps if states.get(dep, {}).get("derived") in (
                    "failed", "cancelled", "blocked_by_failure")]
                predecessor = failed[0] if failed else (deps[0][0] if deps else None)
            elif derived == "blocked_by_interrupted":
                interrupted = [dep for dep, _ in deps if states.get(dep, {}).get("derived") in (
                    "interrupted", "blocked_by_interrupted")]
                predecessor = interrupted[0] if interrupted else (deps[0][0] if deps else None)
            elif derived == "blocked_by_condition":
                predecessor = deps[0][0] if deps else None
        # Follow a blocked chain to the task that actually failed/terminated,
        # so `verify -> report -> bench(failed)` names bench, not only report.
        cause = predecessor
        seen: set[str] = set()
        while cause is not None and cause not in seen and derived in (
            "blocked_by_failure", "blocked_by_interrupted",
        ):
            seen.add(cause)
            cause_state = states.get(cause, {})
            if cause_state.get("derived") not in ("blocked_by_failure", "blocked_by_interrupted"):
                break
            nxt = None
            for dep, _ in incoming.get(cause, []):
                dep_state = states.get(dep, {})
                if dep_state.get("derived") in (
                    "failed", "interrupted", "cancelled",
                    "blocked_by_failure", "blocked_by_interrupted",
                ):
                    nxt = dep
                    break
            if nxt is None:
                break
            cause = nxt
        rows.append({
            "taskId": task.task_id,
            "derived": derived,
            "reason": reason,
            "predecessorTaskId": predecessor,
            "rootCauseTaskId": cause,
            "condition": condition,
        })
    return rows


def graph_diagnostics(graph: TaskGraph, *, states: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Small actionable diagnostics payload for TUI/tools/status."""
    states = states if states is not None else derived_states(graph)
    blocked_by_failure = _blocked_entries(graph, states, "blocked_by_failure")
    blocked_by_interrupted = _blocked_entries(graph, states, "blocked_by_interrupted")
    blocked_by_condition = _blocked_entries(graph, states, "blocked_by_condition")
    blocked_with_failure = [
        {"taskId": item["taskId"], "reason": item["reason"]}
        for item in blocked_by_failure
    ]
    unknown = [task.task_id for task in graph.tasks if task.external_state == "unknown"]
    # Issue #109: node ordering never guaranteed *file* ordering.  Two concurrent
    # nodes could write the same path, and a node with no dependency on the
    # writer could review - and report about - a version a sibling was replacing.
    # Every row below comes from the recorded artifact manifest (path, sha256,
    # mtime, observedAt, attempt window), never from a child's prose, and nothing
    # here changes status, scheduling, retries or concurrency.
    conflicts = file_conflicts(graph)
    conflict_kinds: dict[str, int] = {}
    for conflict in conflicts:
        conflict_kinds[conflict["kind"]] = conflict_kinds.get(conflict["kind"], 0) + 1
    bounded_conflicts: list[dict[str, Any]] = []
    for conflict in conflicts[:MAX_FILE_CONFLICTS]:
        row = dict(conflict)
        parties = row.get("parties")
        if isinstance(parties, list):
            row["parties"] = parties[:MAX_CONFLICT_PARTIES]
            row["partiesOmittedCount"] = max(0, len(parties) - MAX_CONFLICT_PARTIES)
        bounded_conflicts.append(row)
    stale_reads = [item for item in conflicts if item["kind"] == "staleArtifactRead"]
    # A fan-in node that is *not yet dispatched* is the last place a phantom
    # finding can still be caught: name the stale views before it reads them.
    tasks_with_stale_reads = sorted({
        task.task_id for task in graph.tasks
        if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT)
        and conflict_warning_lines(graph, task.task_id, limit=1, conflicts=conflicts)
    })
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
    # T105/T111: attempts that left observable side effects (artifacts and/or
    # effecting tool calls) without a confirmed successful closure.  They stay
    # visible in diagnostics and are never shown as confirmed success.
    unclosed_with_effects: list[dict[str, Any]] = []
    failed_with_effects: list[str] = []
    for attempt in graph.attempts:
        # A recorded read view (#109) is evidence of what an attempt saw, not a
        # file it produced or a side effect it left, so it never counts here.
        produced = [item for item in attempt.artifacts if item.kind != READ_ARTIFACT_KIND]
        read_views = [item for item in attempt.artifacts if item.kind == READ_ARTIFACT_KIND]
        has_artifacts = bool(produced)
        has_effects = bool(attempt.external_effects)
        if attempt.status is TaskStatus.COMPLETED or not (has_artifacts or has_effects):
            continue
        unclosed_with_effects.append({
            "taskId": attempt.task_id, "attemptId": attempt.attempt_id,
            "status": attempt.status.value,
            "errorType": attempt.error_type,
            "artifactCount": len(produced),
            "readArtifactCount": len(read_views),
            "artifacts": [item.to_dict() for item in attempt.artifacts],
            "externalEffects": [dict(item) for item in attempt.external_effects],
            "hasSideEffects": True,
            "unclosed": True,
        })
        if attempt.status is TaskStatus.FAILED:
            failed_with_effects.append(attempt.attempt_id)
    # Live Task DAG test finding: the mirror case of T105 was invisible.  A
    # completed attempt that captured no artifact has nothing that can be checked
    # against reality - only the child's own prose - whether or not it ran
    # effecting tools.  The live `audit` node executed two `bash` calls, wrote no
    # file, and still closed as success, so the artifact signal is reported
    # independently of `externalEffects` and the two counts are stated separately.
    # Purely observational: no task status, retry disposition, `attemptsUsed` or
    # concurrency limit changes here, and a read-only node may legitimately be
    # artifact-free.
    completed_without_artifacts: list[dict[str, Any]] = []
    completed_without_anything: list[dict[str, Any]] = []
    for attempt in graph.attempts:
        if attempt.status is not TaskStatus.COMPLETED:
            continue
        produced = [item for item in attempt.artifacts if item.kind != READ_ARTIFACT_KIND]
        if produced:
            continue
        effect_count = len(attempt.external_effects)
        completed_without_artifacts.append({
            "taskId": attempt.task_id,
            "attemptId": attempt.attempt_id,
            "artifactCount": 0,
            "readArtifactCount": len(attempt.artifacts) - len(produced),
            "effectCount": effect_count,
            "effectTools": [str(item.get("tool") or "") for item in attempt.external_effects][:MAX_DIAGNOSTIC_EFFECT_TOOLS],
            "noEffectingToolCall": effect_count == 0,
        })
        if effect_count == 0 and not attempt.artifacts:
            completed_without_anything.append({"taskId": attempt.task_id, "attemptId": attempt.attempt_id})
    return {
        **graph_metrics(graph, states=states),
        "unverifiedReports": unverified_reports,
        "attemptsWithSideEffects": unclosed_with_effects,
        "failedAttemptsWithSideEffects": failed_with_effects,
        "partialArtifactCount": sum(item["artifactCount"] for item in unclosed_with_effects),
        # Superset first (no artifact, effects or not), then the stricter class
        # (no artifact and no effecting tool call at all).
        "completedAttemptsWithoutArtifacts": completed_without_artifacts,
        "completedAttemptsWithoutArtifactsCount": len(completed_without_artifacts),
        "completedAttemptsWithoutCapturedEffects": completed_without_anything,
        "completedAttemptsWithoutCapturedEffectsCount": len(completed_without_anything),
        # Additive: all block classes are visible, with reason and predecessor.
        # ``blockedByFailure``/``blockedByInterrupted``/``blockedByCondition`` remain
        # integer counts; these keys are the matching detail lists.
        "blockedByFailureTasks": blocked_by_failure,
        "blockedByInterruptedTasks": blocked_by_interrupted,
        "blockedByConditionTasks": blocked_by_condition,
        # Legacy list kept for existing consumers (failed-class only).
        "blocked": blocked_with_failure,
        "unknownExternalStateTasks": unknown,
        # Issue #109: file ownership across concurrently running nodes.
        "fileConflicts": bounded_conflicts,
        "fileConflictCount": len(conflicts),
        "fileConflictKindCounts": conflict_kinds,
        "staleArtifactReadCount": len(stale_reads),
        "tasksAwaitingStaleArtifactWarning": tasks_with_stale_reads,
        "fileConflictHint": (
            "Attempts touched the same path with no ordering guarantee, or reviewed a file another "
            "attempt rewrote afterwards. Findings that describe those paths are UNVERIFIED: compare the "
            "recorded sha256 with the current file, and re-read it before repeating or acting on them."
            if conflicts else None
        ),
        "hint": (
            "Unknown external state is never auto-retried; reconcile explicitly with a new attempt."
            if unknown else None
        ),
        "blockedByInterruptedHint": (
            "Tasks are pending because a predecessor was interrupted; inspect the root cause and use "
            "task_graph_resume or task_graph_resolve on that predecessor before expecting downstream work."
            if blocked_by_interrupted else None
        ),
        "sideEffectsHint": (
            "Attempts with side effects did not close successfully; inspect them before any manual retry."
            if unclosed_with_effects else None
        ),
        "completedAttemptsWithoutArtifactsHint": (
            "Completed attempts listed here captured no artifact (effectCount is stated separately and may be "
            "above zero): their resultSummary is the child's own unverified prose. Confirm the expected files or "
            "changes exist before consuming them; a read-only node can legitimately be artifact-free."
            if completed_without_artifacts else None
        ),
        "completedAttemptsWithoutCapturedEffectsHint": (
            "Completed attempts listed here captured no artifact and made no effecting tool call: their "
            "resultSummary is the child's own unverified prose. Confirm the expected files or changes "
            "exist before consuming them; a read-only node can legitimately be artifact-free."
            if completed_without_anything else None
        ),
    }
