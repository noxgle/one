"""Unit tests: deterministic GraphScheduler and idempotent result application."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest

from one.core.task_graph import TaskAttempt, TaskDependency, TaskGraph, TaskNode, TaskResult, TaskStatus
from one.core.task_graph_scheduler import GraphScheduler


def _graph() -> TaskGraph:
    return TaskGraph(
        "g1", "s1", revision=1,
        tasks=(
            TaskNode("a", "A", priority=1, order=0),
            TaskNode("b", "B", priority=5, order=1),
            TaskNode("c", "C", priority=1, order=2),
            TaskNode("join", "Join", order=3),
        ),
        dependencies=(TaskDependency("join", "a"), TaskDependency("join", "b")),
    )


def test_ready_order_and_concurrency_limit() -> None:
    scheduler = GraphScheduler(clock=lambda: 100.0)
    graph = _graph()
    ready = scheduler.get_ready_tasks(graph)
    assert [task.task_id for task in ready] == ["b", "a", "c"]
    assert [task.task_id for task in scheduler.get_ready_tasks(graph, max_concurrent=2, active_count=1)] == ["b"]
    assert scheduler.get_ready_tasks(graph, max_concurrent=2, active_count=2) == []
    assert scheduler.get_ready_tasks(graph, budget_exhausted=True) == []
    assert scheduler.get_ready_tasks(graph, deadline=50.0, now=100.0) == []


def test_dispatch_and_result_unlock_dependent_immediately() -> None:
    scheduler = GraphScheduler(clock=lambda: 100.0)
    graph = _graph()
    first = scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    assert first.number == 1 and first.status is TaskStatus.RUNNING
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(ok=True, summary="a done"), now=110.0)
    assert outcome["applied"] is True
    assert outcome["status"] == "completed"
    assert "join" not in outcome["ready"]  # b still pending
    scheduler.mark_dispatched(graph, "b", attempt_id="at-b1")
    outcome = scheduler.apply_result(graph, "at-b1", TaskResult(ok=True, summary="b done"), now=120.0)
    assert "join" in outcome["ready"] and "c" in outcome["ready"]
    assert outcome["ready"][0] == "c"  # priority desc then order then id
    assert graph.attempt("at-a1").ended_at == 110.0


def test_duplicate_result_is_idempotent() -> None:
    scheduler = GraphScheduler()
    graph = _graph()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    scheduler.apply_result(graph, "at-a1", TaskResult(ok=True, summary="first"))
    revision = graph.revision
    snapshot = graph.to_dict()
    again = scheduler.apply_result(graph, "at-a1", TaskResult(ok=False, error_summary="late"))
    assert again["applied"] is False and again["idempotent"] is True
    assert graph.revision == revision
    assert graph.to_dict() == snapshot


def test_failure_blocks_dependents_but_independent_branch_remains_ready() -> None:
    scheduler = GraphScheduler()
    graph = _graph()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(ok=False, error_summary="boom"))
    assert outcome["status"] == "failed"
    assert "join" not in outcome["ready"]
    assert "c" in outcome["ready"]
    states = scheduler.get_ready_tasks(graph)
    assert [task.task_id for task in states] == ["b", "c"]


def test_retry_requires_new_attempt_and_unknown_external_state_is_not_retried() -> None:
    scheduler = GraphScheduler()
    graph = _graph()
    graph.tasks = tuple(TaskNode.from_dict({**t.to_dict(), "maxAttempts": 2}) if t.task_id == "a" else t
                        for t in graph.tasks)
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(ok=False, error_summary="transient"))
    assert outcome["retryEligible"] is True and outcome["status"] == "pending"
    assert graph.task("a").status is TaskStatus.PENDING
    assert graph.attempt("at-a1").status is TaskStatus.FAILED
    second = scheduler.mark_dispatched(graph, "a", attempt_id="at-a2")
    assert second.number == 2
    outcome = scheduler.apply_result(graph, "at-a2", TaskResult(ok=False, error_summary="timeout",
                                                                external_state="unknown", timed_out=True))
    assert outcome["status"] == "interrupted" and outcome["retryEligible"] is False
    assert len(graph.attempts_for("a")) == 2

    unknown = _graph()
    unknown.tasks = tuple(TaskNode.from_dict({**t.to_dict(), "maxAttempts": 3}) if t.task_id == "b" else t
                          for t in unknown.tasks)
    scheduler.mark_dispatched(unknown, "b", attempt_id="at-b1")
    outcome = scheduler.apply_result(unknown, "at-b1", TaskResult(ok=False, error_summary="lost",
                                                                 external_state="unknown"))
    assert outcome["status"] == "failed"
    assert len(unknown.attempts_for("b")) == 1


def test_is_finished_and_cancel_task() -> None:
    scheduler = GraphScheduler()
    graph = TaskGraph("g", "s", tasks=(TaskNode("a", "A"), TaskNode("b", "B")),
                      dependencies=(TaskDependency("b", "a"),))
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a")
    assert not scheduler.is_finished(graph)
    result = scheduler.cancel_task(graph, "a")
    assert result["cancelled"] is True
    assert graph.attempt("at-a").status is TaskStatus.CANCELLED
    assert graph.task("a").status is TaskStatus.CANCELLED
    assert scheduler.get_ready_tasks(graph) == []
    cancelled = scheduler.cancel_graph(graph)
    assert cancelled == ["b"]
    assert scheduler.is_finished(graph)


def test_mark_dispatched_rejects_invalid_states() -> None:
    scheduler = GraphScheduler()
    graph = _graph()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    with pytest.raises(ValueError, match="not pending"):
        scheduler.mark_dispatched(graph, "a", attempt_id="at-a2")
    with pytest.raises(ValueError, match="duplicate"):
        scheduler.mark_dispatched(graph, "b", attempt_id="at-a1")
    with pytest.raises(KeyError, match="unknown attempt"):
        scheduler.apply_result(graph, "missing", TaskResult(ok=True))
    single = TaskGraph(
        "g", "s",
        tasks=(TaskNode("x", "X"),),
        attempts=(TaskAttempt("at-x1", "x", 1, status=TaskStatus.FAILED),),
    )
    with pytest.raises(ValueError, match="exhausted"):
        scheduler.mark_dispatched(single, "x", attempt_id="at-x2")
    assert isinstance(TaskAttempt("k", "x", 1, status=TaskStatus.RUNNING), TaskAttempt)


def test_dependency_conditions_success_completed_failed() -> None:
    """T028: closed-set conditions; `failed` enables cleanup/compensation tasks."""
    from one.core.task_graph_validator import derived_states

    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A"), TaskNode("ok", "OK"), TaskNode("any", "Any"),
               TaskNode("cleanup", "Cleanup"), TaskNode("skip", "Skip")),
        dependencies=(
            TaskDependency("ok", "a", "success"),
            TaskDependency("any", "a", "completed"),
            TaskDependency("cleanup", "a", "failed"),
            TaskDependency("skip", "a", "failed"),
        ),
    )
    scheduler = GraphScheduler(clock=lambda: 100.0)
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    # While a is running, success/completed/failed all wait.
    states = derived_states(graph)
    assert states["ok"]["derived"] == "blocked"
    assert states["any"]["derived"] == "blocked"
    assert states["cleanup"]["derived"] == "blocked"
    # Failure: success-dependent is blocked_by_failure, completed+failure cleanup become ready.
    scheduler.apply_result(graph, "at-a1", TaskResult(ok=False, error_summary="boom"), now=110.0)
    states = derived_states(graph)
    assert states["ok"]["derived"] == "blocked_by_failure"
    assert states["any"]["derived"] == "ready"
    assert states["cleanup"]["derived"] == "ready"
    # success-condition does not see a failed predecessor as "ready" (it is failure-blocked)
    assert states["a"]["derived"] == "failed"


def test_failed_condition_on_successful_predecessor_is_blocked_by_condition() -> None:
    from one.core.task_graph_validator import derived_states

    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED), TaskNode("cleanup", "Cleanup"),
               TaskNode("after", "After")),
        dependencies=(TaskDependency("cleanup", "a", "failed"), TaskDependency("after", "cleanup")),
    )
    states = derived_states(graph)
    assert states["cleanup"]["derived"] == "blocked_by_condition"
    assert "condition_not_met:a:failed" in states["cleanup"]["reason"]
    # A dependent of a condition-blocked task propagates the condition block.
    assert states["after"]["derived"] == "blocked_by_condition"
    assert GraphScheduler().is_finished(graph) is True


def test_retry_backoff_delays_dispatch_without_losing_attempt_budget() -> None:
    now = [100.0]
    scheduler = GraphScheduler(clock=lambda: now[0])
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", max_attempts=3, retry_backoff_sec=60),),
    )
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(ok=False, error_summary="transient"), now=110.0)
    assert outcome["retryEligible"] is True
    assert graph.task("a").status is TaskStatus.PENDING
    assert graph.task("a").retry_not_before == 170.0
    # Before the backoff deadline the task is NOT dispatchable.
    now[0] = 169.0
    assert scheduler.get_ready_tasks(graph) == []
    now[0] = 170.0
    assert [t.task_id for t in scheduler.get_ready_tasks(graph)] == ["a"]
    second = scheduler.mark_dispatched(graph, "a", attempt_id="at-a2", now=170.0)
    assert second.number == 2
    assert graph.task("a").retry_not_before is None
    # A successful result clears any pending backoff marker.
    scheduler.apply_result(graph, "at-a2", TaskResult(ok=True, summary="done"), now=180.0)
    assert graph.task("a").retry_not_before is None


def test_resume_task_refuses_unknown_state_and_is_idempotent() -> None:
    scheduler = GraphScheduler(clock=lambda: 100.0)
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.INTERRUPTED, external_state="unknown", max_attempts=1),),
        attempts=(TaskAttempt("at-a1", "a", 1, status=TaskStatus.INTERRUPTED, external_state="unknown"),),
    )
    refused = scheduler.resume_task(graph, "a", resume_id="r1")
    assert refused["applied"] is False and refused["reason"] == "external_state_unknown"
    assert graph.task("a").status is TaskStatus.INTERRUPTED

    safe = TaskGraph(
        "g", "s",
        tasks=(TaskNode("b", "B", status=TaskStatus.FAILED, external_state="known", max_attempts=1),),
        attempts=(TaskAttempt("at-b1", "b", 1, status=TaskStatus.FAILED, external_state="known"),),
    )
    resumed = scheduler.resume_task(safe, "b", resume_id="r2")
    assert resumed["applied"] is True
    assert safe.task("b").status is TaskStatus.PENDING
    # maxAttempts is extended by one when the budget was exhausted (bounded).
    assert safe.task("b").max_attempts == 2
    again = scheduler.resume_task(safe, "b", resume_id="r2")
    assert again["applied"] is False and again["idempotent"] is True
    # The next dispatch creates a NEW attempt id.
    attempt = scheduler.mark_dispatched(safe, "b", attempt_id="at-b2")
    assert attempt.number == 2
    assert len(safe.attempts_for("b")) == 2


def test_retry_disposition_permanent_fails_fast_and_reports_counters() -> None:
    from one.core.task_graph import classify_retry_disposition

    assert classify_retry_disposition(ok=True) == "not_applicable"
    assert classify_retry_disposition(ok=False, error_type="subagents_disabled") == "not_applicable"
    assert classify_retry_disposition(ok=False, timed_out=True) == "unknown_external_state"
    assert classify_retry_disposition(ok=False, external_state="unknown") == "unknown_external_state"
    assert classify_retry_disposition(
        ok=False, error_type="SubagentProviderUnavailable", external_state="none"
    ) == "permanent"
    assert classify_retry_disposition(ok=False, error_type="SubagentTransientError") == "retryable"
    assert classify_retry_disposition(ok=False, error_type="GoalNotSatisfied", external_state="known") == "retryable"

    scheduler = GraphScheduler(clock=lambda: 100.0)
    graph = TaskGraph("g", "s", tasks=(TaskNode("a", "A", max_attempts=2),))
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(
        ok=False, error_summary="no provider", error_type="SubagentProviderUnavailable",
        external_state="none",
    ))
    assert outcome["applied"] is True
    assert outcome["status"] == "failed" and outcome["retryEligible"] is False
    assert outcome["retryDisposition"] == "permanent"
    assert outcome["attemptsUsed"] == 1 and outcome["attemptsRemaining"] == 1
    assert outcome["maxAttempts"] == 2
    assert graph.task("a").status is TaskStatus.FAILED
    assert graph.attempt("at-a1").retry_disposition == "permanent"


def test_retry_disposition_transient_retries_with_backoff() -> None:
    now = [100.0]
    scheduler = GraphScheduler(clock=lambda: now[0])
    graph = TaskGraph("g", "s", tasks=(
        TaskNode("a", "A", max_attempts=2, retry_backoff_sec=30),
    ))
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    outcome = scheduler.apply_result(graph, "at-a1", TaskResult(
        ok=False, error_summary="503", error_type="SubagentTransientError", external_state="known",
    ))
    assert outcome["retryDisposition"] == "retryable" and outcome["retryEligible"] is True
    assert outcome["status"] == "pending"
    assert outcome["attemptsUsed"] == 1 and outcome["attemptsRemaining"] == 1
    assert graph.task("a").retry_not_before == 130.0
    assert graph.attempt("at-a1").retry_disposition == "retryable"
    # Backoff blocks dispatch until the deadline.
    now[0] = 120.0
    assert scheduler.get_ready_tasks(graph) == []
    now[0] = 130.0
    assert [t.task_id for t in scheduler.get_ready_tasks(graph)] == ["a"]


def test_retry_disposition_unknown_and_refusals_never_consume_budget() -> None:
    scheduler = GraphScheduler(clock=lambda: 100.0)
    graph = TaskGraph("g", "s", tasks=(TaskNode("a", "A", max_attempts=2),))
    # Admission refusal: attempt recorded as interrupted/refused, task pending.
    scheduler.mark_dispatched(graph, "a", attempt_id="at-a1")
    refused = scheduler.refuse_attempt(graph, "at-a1", reason="RunCapacityExceeded")
    assert refused["applied"] is True
    assert graph.task("a").status is TaskStatus.PENDING
    assert graph.attempt("at-a1").error_type == "RunCapacityExceeded"
    assert graph.attempt("at-a1").retry_disposition == "not_applicable"
    assert scheduler.effective_attempt_count(graph, "a") == 0
    # The next dispatch is still attempt number 2 but counts as logical try 1.
    second = scheduler.mark_dispatched(graph, "a", attempt_id="at-a2")
    assert second.number == 2
    outcome = scheduler.apply_result(graph, "at-a2", TaskResult(
        ok=False, error_summary="lost", external_state="unknown",
    ))
    assert outcome["status"] == "failed" and outcome["retryDisposition"] == "unknown_external_state"
    assert outcome["attemptsUsed"] == 1 and outcome["attemptsRemaining"] == 1
    assert outcome["retryEligible"] is False
