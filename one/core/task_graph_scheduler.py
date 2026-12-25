"""Deterministic Task DAG scheduler: pure state transitions, no provider calls."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from one.core.subagent_policy import SubagentPolicy
from one.core.task_graph import (
    MAX_TEXT_CHARS,
    MODEL_PROVENANCE_SOURCES,
    RESOLUTION_DECISIONS,
    RESOLUTION_EVIDENCE_REQUIRED,
    TaskAttempt,
    TaskGraph,
    TaskNode,
    TaskResolution,
    TaskResult,
    TaskStatus,
    attempt_counters,
    attempt_counts_toward_budget,
    classify_retry_disposition,
)
from one.core.task_graph_validator import derived_states, graph_is_finished


def record_model_provenance(
    graph: TaskGraph,
    attempt_id: str,
    *,
    requested_model: str | None,
    effective_model: str | None,
    model_source: str,
    now: float | None = None,
) -> bool:
    """T120/D-009: attach requested/effective model + source to one attempt.

    Never mutates the task history semantics: only the attempt row gains the
    three provenance fields.  Returns False when the attempt is unknown.
    """
    if model_source not in MODEL_PROVENANCE_SOURCES:
        model_source = "session_default"
    updated = None
    for attempt in graph.attempts:
        if attempt.attempt_id == attempt_id:
            updated = TaskAttempt.from_dict({
                **attempt.to_dict(),
                "requestedModel": requested_model,
                "effectiveModel": effective_model,
                "modelSource": model_source,
            })
            break
    if updated is None:
        return False
    graph.attempts = tuple(updated if item.attempt_id == attempt_id else item
                           for item in graph.attempts)
    graph.touch(now)
    return True


class GraphScheduler:
    """Deterministic scheduling over a TaskGraph.

    ``ready``, ``blocked`` and ``blocked_by_failure`` are always derived from
    persisted statuses.  All transitions touch the graph in-memory; persisting
    the graph is the caller's responsibility (TaskGraphStore).

    A timed-out result is terminal (``interrupted``): its external effects are
    unknown, so it is never retried automatically even when ``max_attempts``
    is greater than one.  Reconciliation requires an explicit new attempt.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 policy: SubagentPolicy | None = None) -> None:
        self._clock = clock
        self._policy = policy

    def dispatch_paused_reason(self) -> str | None:
        """Stable pause reason when the central SubagentPolicy is OFF.

        ``OFF`` never mutates a graph: ready tasks stay ``pending`` and are
        merely not admitted until the policy turns ON again.
        """
        if self._policy is None:
            return None
        return self._policy.paused_reason()

    def _now(self, now: float | None) -> float:
        return self._clock() if now is None else now

    @staticmethod
    def counts_toward_attempts(attempt: TaskAttempt) -> bool:
        """An admission refusal is not a logical try and never consumes a retry."""
        return attempt_counts_toward_budget(attempt)

    def effective_attempt_count(self, graph: TaskGraph, task_id: str) -> int:
        return sum(1 for attempt in graph.attempts_for(task_id)
                   if self.counts_toward_attempts(attempt))

    def get_ready_tasks(
        self,
        graph: TaskGraph,
        *,
        limit: int | None = None,
        max_concurrent: int = 0,
        active_count: int = 0,
        now: float | None = None,
        deadline: float | None = None,
        budget_exhausted: bool = False,
    ) -> list[TaskNode]:
        """Return ready pending tasks in deterministic order (priority desc, order, id)."""
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("limit must be a non-negative integer or None")
        if type(max_concurrent) is not int or max_concurrent < 0:
            raise ValueError("max_concurrent must be a non-negative integer")
        if type(active_count) is not int or active_count < 0:
            raise ValueError("active_count must be a non-negative integer")
        if budget_exhausted or (deadline is not None and self._now(now) >= deadline):
            return []
        if self._policy is not None and not self._policy.is_enabled():
            # SubagentPolicy OFF pauses admission; tasks remain derived-ready.
            return []
        now_ts = self._now(now)
        states = derived_states(graph)
        ready = [task for task in graph.tasks if states[task.task_id]["derived"] == "ready"
                 and self.effective_attempt_count(graph, task.task_id) < task.max_attempts
                 and (task.retry_not_before is None or now_ts >= task.retry_not_before)]
        ready.sort(key=lambda item: (-item.priority, item.order, item.task_id))
        if max_concurrent:
            free = max(0, max_concurrent - active_count)
            ready = ready[:free]
        if limit is not None:
            ready = ready[:limit]
        if deadline is not None:
            ready = [task for task in ready
                     if task.timeout_sec is None or self._now(now) + task.timeout_sec <= deadline]
        return ready

    def active_attempts(self, graph: TaskGraph) -> list[TaskAttempt]:
        return [attempt for attempt in graph.attempts
                if attempt.status in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT)]

    def mark_waiting_for_parent_input(
        self,
        graph: TaskGraph,
        attempt_id: str,
        *,
        request_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Persist ``WAITING_FOR_PARENT_INPUT`` on an active attempt/task.

        The attempt is not finalized and no new attempt is created; the same
        attempt resumes after the parent answers.
        """
        matching = [item for item in graph.attempts if item.attempt_id == attempt_id]
        if not matching:
            raise KeyError(f"unknown attempt_id: {attempt_id}")
        attempt = matching[0]
        if attempt.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
            return {"applied": False, "idempotent": True, "attemptId": attempt_id,
                    "taskId": attempt.task_id, "status": attempt.status.value}
        timestamp = self._now(now)
        if attempt.status is TaskStatus.WAITING_FOR_PARENT_INPUT:
            return {"applied": False, "idempotent": True, "attemptId": attempt_id,
                    "taskId": attempt.task_id, "status": attempt.status.value}
        finalized = TaskAttempt.from_dict({
            **attempt.to_dict(),
            "status": TaskStatus.WAITING_FOR_PARENT_INPUT.value,
            # A pending request id is coordination metadata, never an error.
            "errorSummary": attempt.error_summary,
        })
        graph.attempts = tuple(finalized if item.attempt_id == attempt_id else item
                               for item in graph.attempts)
        node = graph.task(attempt.task_id)
        updated = TaskNode.from_dict({
            **node.to_dict(),
            "status": TaskStatus.WAITING_FOR_PARENT_INPUT.value,
            "updatedAt": timestamp,
        })
        graph.tasks = tuple(updated if item.task_id == attempt.task_id else item
                            for item in graph.tasks)
        graph.touch(timestamp)
        return {"applied": True, "idempotent": False, "attemptId": attempt_id,
                "taskId": attempt.task_id, "status": updated.status.value}

    def resume_from_parent_input(
        self,
        graph: TaskGraph,
        attempt_id: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Return a waiting attempt to RUNNING without creating a new attempt_id."""
        matching = [item for item in graph.attempts if item.attempt_id == attempt_id]
        if not matching:
            raise KeyError(f"unknown attempt_id: {attempt_id}")
        attempt = matching[0]
        if attempt.status is not TaskStatus.WAITING_FOR_PARENT_INPUT:
            return {"applied": False, "idempotent": True, "attemptId": attempt_id,
                    "taskId": attempt.task_id, "status": attempt.status.value}
        timestamp = self._now(now)
        resumed = TaskAttempt.from_dict({
            **attempt.to_dict(),
            "status": TaskStatus.RUNNING.value,
        })
        graph.attempts = tuple(resumed if item.attempt_id == attempt_id else item
                               for item in graph.attempts)
        node = graph.task(attempt.task_id)
        updated = TaskNode.from_dict({
            **node.to_dict(),
            "status": TaskStatus.RUNNING.value,
            "updatedAt": timestamp,
        })
        graph.tasks = tuple(updated if item.task_id == attempt.task_id else item
                            for item in graph.tasks)
        graph.touch(timestamp)
        return {"applied": True, "idempotent": False, "attemptId": attempt_id,
                "taskId": attempt.task_id, "status": updated.status.value}

    def next_attempt_number(self, graph: TaskGraph, task_id: str) -> int:
        attempts = graph.attempts_for(task_id)
        return max((item.number for item in attempts), default=0) + 1

    def mark_dispatched(
        self,
        graph: TaskGraph,
        task_id: str,
        *,
        attempt_id: str,
        run_node_id: str | None = None,
        session_id: str | None = None,
        now: float | None = None,
        requested_model: str | None = None,
        effective_model: str | None = None,
        model_source: str = "session_default",
    ) -> TaskAttempt:
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id must be a non-empty string")
        if self._policy is not None:
            # Synchronous policy check + reservation + acceptance: no await can
            # interleave between an acknowledged OFF and this attempt start.
            self._policy.require()
        node = graph.task(task_id)
        if node.status is not TaskStatus.PENDING:
            raise ValueError(f"task {task_id} is not pending")
        if any(item.attempt_id == attempt_id for item in graph.attempts):
            raise ValueError(f"duplicate attempt_id: {attempt_id}")
        if self.effective_attempt_count(graph, task_id) >= node.max_attempts:
            raise ValueError(f"task {task_id} has exhausted max_attempts")
        timestamp = self._now(now)
        attempt = TaskAttempt(
            attempt_id=attempt_id, task_id=task_id,
            number=self.next_attempt_number(graph, task_id),
            status=TaskStatus.RUNNING, started_at=timestamp,
            run_node_id=run_node_id, session_id=session_id,
            requested_model=requested_model, effective_model=effective_model,
            model_source=model_source,
        )
        graph.attempts = (*graph.attempts, attempt)
        updated = TaskNode.from_dict({**node.to_dict(), "status": TaskStatus.RUNNING.value,
                                      "updatedAt": timestamp, "retryNotBefore": None})
        graph.tasks = tuple(updated if item.task_id == task_id else item for item in graph.tasks)
        graph.touch(timestamp)
        return attempt

    def record_model_provenance(
        self,
        graph: TaskGraph,
        attempt_id: str,
        *,
        requested_model: str | None,
        effective_model: str | None,
        model_source: str,
        now: float | None = None,
    ) -> None:
        """T120/D-009: record resolved model provenance on a running attempt."""
        record_model_provenance(
            graph, attempt_id, requested_model=requested_model,
            effective_model=effective_model, model_source=model_source,
            now=self._now(now),
        )

    def apply_result(
        self,
        graph: TaskGraph,
        attempt_id: str,
        result: TaskResult,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Apply a TaskResult exactly once per attempt_id.

        A duplicate result for an already-finalized attempt does not mutate the
        graph or increment revision.  Failed results with known external state
        and remaining max_attempts return the task to ``pending`` for an
        explicit retry (a new TaskAttempt will be created); unknown external
        state is never retried automatically.
        """
        if not isinstance(result, TaskResult):
            raise ValueError("result must be a TaskResult")
        matching = [item for item in graph.attempts if item.attempt_id == attempt_id]
        if not matching:
            raise KeyError(f"unknown attempt_id: {attempt_id}")
        attempt = matching[0]
        if attempt.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
            return {"applied": False, "idempotent": True, "taskId": attempt.task_id,
                    "status": graph.task(attempt.task_id).status.value, "ready": []}
        node = graph.task(attempt.task_id)
        timestamp = self._now(now)
        # T094: retry is decided by the runtime retry disposition, never by
        # guessing from external_state alone.
        disposition = classify_retry_disposition(
            ok=result.ok,
            cancelled=result.cancelled,
            timed_out=result.timed_out,
            error_type=result.error_type,
            external_state=result.external_state,
        )
        retry_available = (
            not result.ok
            and not result.cancelled
            and disposition == "retryable"
            and attempt.number < node.max_attempts
        )
        if result.cancelled:
            attempt_status = TaskStatus.CANCELLED
            task_status = TaskStatus.CANCELLED
        elif result.ok:
            attempt_status = TaskStatus.COMPLETED
            task_status = TaskStatus.COMPLETED
        elif result.timed_out:
            # T116/D-004: a timeout with no started external effect is
            # retryable up to maxAttempts; with started effects (or missing
            # evidence) it stays interrupted/unknown and never auto-retries.
            attempt_status = TaskStatus.INTERRUPTED
            task_status = TaskStatus.PENDING if retry_available else TaskStatus.INTERRUPTED
        else:
            attempt_status = TaskStatus.FAILED
            task_status = TaskStatus.PENDING if retry_available else TaskStatus.FAILED
        finalized = TaskAttempt.from_dict({
            **attempt.to_dict(),
            "status": attempt_status.value, "endedAt": timestamp,
            "runNodeId": result.run_node_id or attempt.run_node_id,
            "sessionId": result.session_id or attempt.session_id,
            "summary": result.summary, "errorSummary": result.error_summary,
            "errorType": result.error_type,
            "artifacts": [
                {**item.to_dict(),
                 "taskId": item.task_id or attempt.task_id,
                 "attemptId": item.attempt_id or attempt.attempt_id}
                for item in result.artifacts
            ],
            "externalState": result.external_state if not result.ok else "none",
            "timedOut": result.timed_out,
            "retryDisposition": disposition,
            "retryAfterSec": result.retry_after,
            "externalEffects": [dict(item) for item in result.external_effects],
            "report": result.report,
            "reportErrors": list(result.report_errors),
            "reportVerified": result.report_verified,
        })
        graph.attempts = tuple(finalized if item.attempt_id == attempt_id else item for item in graph.attempts)
        updated = TaskNode.from_dict({
            **node.to_dict(), "status": task_status.value, "updatedAt": timestamp,
            "resultSummary": result.summary if result.ok else node.result_summary,
            "errorSummary": "" if result.ok else (result.error_summary or node.error_summary),
            "externalState": result.external_state if not result.ok else "none",
            "retryNotBefore": (
                timestamp + max(
                    float(node.retry_backoff_sec or 0),
                    float(result.retry_after or 0),
                )
                if retry_available and (node.retry_backoff_sec or result.retry_after)
                else None
            ),
        })
        graph.tasks = tuple(updated if item.task_id == attempt.task_id else item for item in graph.tasks)
        graph.touch(timestamp)
        ready = self.get_ready_tasks(graph, now=timestamp)
        counters = attempt_counters(graph, attempt.task_id)
        return {"applied": True, "idempotent": False, "taskId": attempt.task_id,
                "status": task_status.value, "attemptStatus": attempt_status.value,
                "retryEligible": task_status is TaskStatus.PENDING,
                "retryDisposition": disposition, **counters,
                "ready": [item.task_id for item in ready]}

    def refuse_attempt(
        self,
        graph: TaskGraph,
        attempt_id: str,
        *,
        reason: str = "subagents_disabled",
        error_type: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Undo an unadmitted attempt without failing its logical task.

        Used only when the shared SubagentPolicy turns OFF between admission
        and child construction: the attempt record becomes interrupted with a
        typed reason and the task returns to pending/ready.  This is not a
        retry of failed work; no attempt may be duplicated by the ON toggle.
        """
        matching = [item for item in graph.attempts if item.attempt_id == attempt_id]
        if not matching:
            raise KeyError(f"unknown attempt_id: {attempt_id}")
        attempt = matching[0]
        if attempt.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
            return {"applied": False, "idempotent": True, "attemptId": attempt_id,
                    "taskId": attempt.task_id, "status": attempt.status.value}
        timestamp = self._now(now)
        refused = TaskAttempt.from_dict({
            **attempt.to_dict(),
            "status": TaskStatus.INTERRUPTED.value,
            "endedAt": timestamp,
            "errorSummary": reason,
            "errorType": error_type or reason,
            "externalState": "none",
            "retryDisposition": "not_applicable",
        })
        graph.attempts = tuple(refused if item.attempt_id == attempt_id else item
                               for item in graph.attempts)
        node = graph.task(attempt.task_id)
        updated = TaskNode.from_dict({
            **node.to_dict(),
            "status": TaskStatus.PENDING.value,
            "updatedAt": timestamp,
            "errorSummary": "",
        })
        graph.tasks = tuple(updated if item.task_id == attempt.task_id else item
                            for item in graph.tasks)
        graph.touch(timestamp)
        return {"applied": True, "idempotent": False, "attemptId": attempt_id,
                "taskId": attempt.task_id, "status": updated.status.value}

    def resolve_task(
        self,
        graph: TaskGraph,
        task_id: str,
        attempt_id: str,
        decision: str,
        *,
        author: str = "main",
        evidence: str = "",
        resolution_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Explicitly resolve an attempt with unknown external state (T113/D-001).

        Decisions have distinct, explicit consequences (review fix):
        ``confirmed_no_effects`` marks the state known and allows a later
        explicit resume; ``compensated`` requires evidence and then allows a
        later explicit resume; ``effects_verified`` requires evidence and
        CLOSES the task as a verified success (status completed, never
        re-executed, no resume); ``still_unknown`` leaves the task blocked.
        No variant dispatches an attempt or consumes ``maxAttempts``.
        """
        if decision not in RESOLUTION_DECISIONS:
            allowed = ", ".join(sorted(RESOLUTION_DECISIONS))
            raise ValueError(f"decision must be one of: {allowed}")
        if decision in RESOLUTION_EVIDENCE_REQUIRED and not (evidence or "").strip():
            raise ValueError(
                f"evidence is required for resolution decision {decision}"
            )
        node = graph.task(task_id)
        attempt = next((item for item in graph.attempts if item.attempt_id == attempt_id), None)
        if attempt is None:
            return {"applied": False, "reason": "unknown_attempt", "taskId": task_id,
                    "attemptId": attempt_id}
        if attempt.task_id != task_id:
            return {"applied": False, "reason": "attempt_task_mismatch", "taskId": task_id,
                    "attemptId": attempt_id}
        if attempt.external_state != "unknown" and node.external_state != "unknown":
            return {"applied": False, "reason": "not_unknown_state", "taskId": task_id,
                    "attemptId": attempt_id}
        timestamp = self._now(now)
        if resolution_id is None:
            resolution_id = f"{graph.graph_id}-{task_id}-{attempt_id}-{decision}"[:128]
        if any(item.resolution_id == resolution_id for item in graph.resolutions):
            return {"applied": False, "idempotent": True, "reason": "already_recorded",
                    "taskId": task_id, "attemptId": attempt_id,
                    "resolutionId": resolution_id}
        resolution = TaskResolution(
            resolution_id=resolution_id, graph_id=graph.graph_id, task_id=task_id,
            attempt_id=attempt_id, decision=decision, author=author,
            evidence=evidence, created_at=timestamp,
        )
        graph.resolutions = (*graph.resolutions, resolution)
        closed_task = False
        if resolution.closes_task:
            # effects_verified: the attempt's effects are verified, so the
            # task is closed as a verified success WITHOUT any re-execution.
            # The attempt row keeps its original failure audit; the task
            # status becomes completed and resume is refused.
            closed_task = True
            updated = TaskNode.from_dict({
                **node.to_dict(), "externalState": "known", "updatedAt": timestamp,
                "status": TaskStatus.COMPLETED.value,
                "errorSummary": "",
                "resultSummary": (
                    f"verified by task_graph_resolve: {resolution.evidence}"
                )[:MAX_TEXT_CHARS],
            })
            graph.tasks = tuple(updated if item.task_id == task_id else item
                                for item in graph.tasks)
            finalized = TaskAttempt.from_dict({
                **attempt.to_dict(), "externalState": "known",
            })
            graph.attempts = tuple(finalized if item.attempt_id == attempt_id else item
                                   for item in graph.attempts)
        elif resolution.unblocks:
            updated = TaskNode.from_dict({
                **node.to_dict(), "externalState": "known", "updatedAt": timestamp,
            })
            graph.tasks = tuple(updated if item.task_id == task_id else item
                                for item in graph.tasks)
            finalized = TaskAttempt.from_dict({
                **attempt.to_dict(), "externalState": "known",
            })
            graph.attempts = tuple(finalized if item.attempt_id == attempt_id else item
                                   for item in graph.attempts)
        graph.touch(timestamp)
        return {"applied": True, "idempotent": False, "taskId": task_id,
                "attemptId": attempt_id, "resolutionId": resolution_id,
                "decision": decision, "unblocks": resolution.unblocks,
                "closedTask": closed_task, "resumable": resolution.allows_resume}

    def resume_task(
        self,
        graph: TaskGraph,
        task_id: str,
        *,
        resume_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Explicitly return a safely-interrupted/failed task to pending.

        Only attempts with known external state may be resumed: a task with
        ``external_state == "unknown"`` (timeout, crash, cancellation mid-run)
        is refused because its external effects cannot be reconciled.  The
        existing attempt trace is preserved; the next dispatch creates a new
        ``attempt_id``.  If the retry budget is exhausted, ``max_attempts`` is
        extended by one up to ``MAX_ATTEMPTS_PER_TASK``.
        """
        node = graph.task(task_id)
        latest_resolution = next(
            (item for item in reversed(graph.resolutions) if item.task_id == task_id),
            None,
        )
        if latest_resolution is not None:
            if latest_resolution.decision == "effects_verified":
                return {
                    "applied": False, "idempotent": False, "taskId": task_id,
                    "status": node.status.value, "reason": "effects_verified_closed",
                }
            if (latest_resolution.decision == "compensated"
                    and not (latest_resolution.evidence or "").strip()):
                return {
                    "applied": False, "idempotent": False, "taskId": task_id,
                    "status": node.status.value, "reason": "compensation_evidence_required",
                }
        if node.status not in (TaskStatus.FAILED, TaskStatus.INTERRUPTED):
            return {
                "applied": False, "idempotent": True, "taskId": task_id,
                "status": node.status.value, "reason": "not_resumable",
            }
        if node.external_state == "unknown":
            return {
                "applied": False, "idempotent": False, "taskId": task_id,
                "status": node.status.value, "reason": "external_state_unknown",
            }
        from one.core.task_graph import MAX_ATTEMPTS_PER_TASK

        count = self.effective_attempt_count(graph, task_id)
        max_attempts = node.max_attempts
        if count >= max_attempts:
            if count >= MAX_ATTEMPTS_PER_TASK:
                return {
                    "applied": False, "idempotent": False, "taskId": task_id,
                    "status": node.status.value, "reason": "attempts_exhausted",
                }
            max_attempts = count + 1
        timestamp = self._now(now)
        updated = TaskNode.from_dict({
            **node.to_dict(), "status": TaskStatus.PENDING.value,
            "updatedAt": timestamp, "errorSummary": "",
            "externalState": "known" if node.external_state == "known" else "none",
            "maxAttempts": max_attempts, "retryNotBefore": None,
        })
        graph.tasks = tuple(updated if item.task_id == task_id else item for item in graph.tasks)
        graph.touch(timestamp)
        return {
            "applied": True, "idempotent": False, "taskId": task_id,
            "status": updated.status.value, "resumeId": resume_id,
            "attemptCount": count, "maxAttempts": max_attempts,
        }

    def cancel_task(
        self,
        graph: TaskGraph,
        task_id: str,
        *,
        reason: str = "user_cancelled",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Cancel a pending or running task; its active attempt becomes cancelled."""
        node = graph.task(task_id)
        timestamp = self._now(now)
        if node.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED):
            return {"cancelled": False, "taskId": task_id, "reason": "already_terminal"}
        active = [item for item in graph.attempts_for(task_id)
                  if item.status in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT)]
        for attempt in active:
            finalized = TaskAttempt.from_dict({
                **attempt.to_dict(), "status": TaskStatus.CANCELLED.value,
                "endedAt": timestamp, "errorSummary": reason,
            })
            graph.attempts = tuple(finalized if item.attempt_id == attempt.attempt_id else item for item in graph.attempts)
        updated = TaskNode.from_dict({
            **node.to_dict(), "status": TaskStatus.CANCELLED.value,
            "updatedAt": timestamp, "errorSummary": reason,
        })
        graph.tasks = tuple(updated if item.task_id == task_id else item for item in graph.tasks)
        graph.touch(timestamp)
        return {"cancelled": True, "taskId": task_id, "reason": "cancelled"}

    def cancel_graph(self, graph: TaskGraph, *, reason: str = "user_cancelled",
                     now: float | None = None) -> list[str]:
        cancelled: list[str] = []
        for task in list(graph.tasks):
            if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
                outcome = self.cancel_task(graph, task.task_id, reason=reason, now=now)
                if outcome["cancelled"]:
                    cancelled.append(task.task_id)
        return cancelled

    def is_finished(self, graph: TaskGraph) -> bool:
        """True when no further work can run without a replan.

        Tasks transitively blocked by a failed/cancelled dependency stay
        ``pending`` (derived states are never persisted), but the graph run
        itself is finished: there is no runnable task left.
        """
        return graph_is_finished(graph)
