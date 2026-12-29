"""Task DAG metrics/diagnostics: shared finished, both block kinds, lead time (T095/T097)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from itertools import permutations

import pytest

from one.core.task_graph import TaskAttempt, TaskDependency, TaskGraph, TaskNode, TaskStatus
from one.core.task_graph_metrics import graph_diagnostics, graph_metrics
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_validator import derived_states, graph_is_finished


def _assert_finished_agreement(graph: TaskGraph) -> None:
    expected = GraphScheduler().is_finished(graph)
    assert graph_is_finished(graph) is expected
    assert graph_metrics(graph)["finished"] is expected
    assert graph_diagnostics(graph)["finished"] is expected


def test_finished_agrees_for_success_completed_and_failed_conditions() -> None:
    cases = [
        # success chain, predecessor failed -> successor blocked_by_failure
        TaskGraph(
            "g", "s",
            tasks=(TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("b", "B")),
            dependencies=(TaskDependency("b", "a", "success"),),
        ),
        # failed-condition cleanup on a successful predecessor -> blocked_by_condition
        TaskGraph(
            "g", "s",
            tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED), TaskNode("cleanup", "C")),
            dependencies=(TaskDependency("cleanup", "a", "failed"),),
        ),
        # completed condition on a failed predecessor -> ready (not finished)
        TaskGraph(
            "g", "s",
            tasks=(TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("any", "Any")),
            dependencies=(TaskDependency("any", "a", "completed"),),
        ),
        # failed-condition cleanup that is runnable after failure -> not finished
        TaskGraph(
            "g", "s",
            tasks=(TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("cleanup", "C")),
            dependencies=(TaskDependency("cleanup", "a", "failed"),),
        ),
    ]
    for graph in cases:
        _assert_finished_agreement(graph)


def test_finished_agrees_for_mixed_block_chains_and_permutations() -> None:
    tasks = (
        TaskNode("a", "A", status=TaskStatus.FAILED),
        TaskNode("b", "B"),  # success-dep of failed a -> blocked_by_failure
        TaskNode("c", "C"),  # success-dep of b -> blocked_by_failure (chain)
        TaskNode("ok", "Ok", status=TaskStatus.COMPLETED),
        TaskNode("cleanup", "Cleanup"),  # failed-dep of ok -> blocked_by_condition
        TaskNode("after", "After"),  # dep of cleanup -> condition chain
    )
    dependencies = (
        TaskDependency("b", "a", "success"),
        TaskDependency("c", "b", "success"),
        TaskDependency("cleanup", "ok", "failed"),
        TaskDependency("after", "cleanup", "success"),
    )
    # Sampled permutations keep the test fast while covering order independence.
    task_orders = list(permutations(tasks))[::40]
    dep_orders = list(permutations(dependencies))[::3]
    for task_order in task_orders:
        for dep_order in dep_orders:
            graph = TaskGraph("g", "s", tasks=task_order, dependencies=dep_order)
            states = derived_states(graph)
            assert states["b"]["derived"] == "blocked_by_failure"
            assert states["c"]["derived"] == "blocked_by_failure"
            assert states["cleanup"]["derived"] == "blocked_by_condition"
            assert states["after"]["derived"] == "blocked_by_condition"
            assert graph_is_finished(graph) is True
            _assert_finished_agreement(graph)


def test_finished_is_false_while_runnable_or_active_work_remains() -> None:
    pending_ready = TaskGraph("g", "s", tasks=(TaskNode("a", "A"),))
    assert graph_is_finished(pending_ready) is False
    _assert_finished_agreement(pending_ready)
    running = TaskGraph(
        "g", "s", tasks=(TaskNode("a", "A", status=TaskStatus.RUNNING),),
        attempts=(TaskAttempt("a1", "a", 1, status=TaskStatus.RUNNING),),
    )
    assert GraphScheduler().is_finished(running) is False
    assert graph_metrics(running)["finished"] is False
    waiting = TaskGraph("g", "s", tasks=(TaskNode("a", "A", status=TaskStatus.WAITING_FOR_PARENT_INPUT),))
    assert GraphScheduler().is_finished(waiting) is False
    assert graph_metrics(waiting)["finished"] is False


def test_diagnostics_report_both_block_kinds_with_reason_and_predecessor() -> None:
    graph = TaskGraph(
        "g", "s",
        tasks=(
            TaskNode("a", "A", status=TaskStatus.FAILED),
            TaskNode("b", "B"),  # blocked_by_failure via a
            TaskNode("ok", "Ok", status=TaskStatus.COMPLETED),
            TaskNode("cleanup", "Cleanup"),  # blocked_by_condition via ok
        ),
        dependencies=(
            TaskDependency("b", "a", "success"),
            TaskDependency("cleanup", "ok", "failed"),
        ),
    )
    diagnostics = graph_diagnostics(graph)
    # Counts stay on the metric keys; detail lists are additive and separate.
    assert diagnostics["blockedByFailure"] == 1
    assert diagnostics["blockedByCondition"] == 1
    failure_rows = diagnostics["blockedByFailureTasks"]
    condition_rows = diagnostics["blockedByConditionTasks"]
    assert [row["taskId"] for row in failure_rows] == ["b"]
    assert failure_rows[0]["reason"] == "dependency_failed"
    assert failure_rows[0]["predecessorTaskId"] == "a"
    assert failure_rows[0]["derived"] == "blocked_by_failure"
    assert [row["taskId"] for row in condition_rows] == ["cleanup"]
    assert condition_rows[0]["reason"] == "condition_not_met:ok:failed"
    assert condition_rows[0]["predecessorTaskId"] == "ok"
    assert condition_rows[0]["condition"] == "failed"
    assert condition_rows[0]["derived"] == "blocked_by_condition"
    # Neither block class is represented as a failed task.
    assert diagnostics["statusCounts"].get("failed") == 1
    assert [row["taskId"] for row in diagnostics["blocked"]] == ["b"]


def test_task_lead_time_and_deprecated_ready_wait_alias_share_one_value() -> None:
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", created_at=10.0),),
        attempts=(TaskAttempt("a1", "a", 1, status=TaskStatus.COMPLETED,
                              started_at=13.0, ended_at=15.0),),
    )
    metrics = graph_metrics(graph)
    assert metrics["taskLeadTimeSeconds"] == {"count": 1, "total": 3.0, "max": 3.0}
    # Additive alias: identical value, not a second, differently-defined metric.
    assert metrics["readyWaitSeconds"] == metrics["taskLeadTimeSeconds"]


def test_lead_time_is_not_misreported_as_ready_wait_for_retries() -> None:
    """The lead-time interval spans plan time to first start; retries do not add to it."""
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", created_at=10.0),),
        attempts=(
            TaskAttempt("a1", "a", 1, status=TaskStatus.FAILED, started_at=20.0, ended_at=22.0),
            TaskAttempt("a2", "a", 2, status=TaskStatus.COMPLETED, started_at=30.0, ended_at=35.0),
        ),
    )
    metrics = graph_metrics(graph)
    assert metrics["taskLeadTimeSeconds"]["total"] == 10.0
    assert metrics["retryCount"] == 1


@pytest.mark.parametrize("task_status", [TaskStatus.COMPLETED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED])
def test_terminal_statuses_count_as_finished(task_status: TaskStatus) -> None:
    graph = TaskGraph("g", "s", tasks=(TaskNode("a", "A", status=task_status),))
    assert graph_is_finished(graph) is True
    assert graph_metrics(graph)["finished"] is True


def test_diagnostics_root_cause_follows_blocked_chain() -> None:
    """A chain report -> bench(failed) names bench as the root cause, not report."""
    graph = TaskGraph(
        "g", "s",
        tasks=(
            TaskNode("bench", "Bench", status=TaskStatus.FAILED),
            TaskNode("report", "Report"),
            TaskNode("verify", "Verify"),
        ),
        dependencies=(
            TaskDependency("report", "bench", "success"),
            TaskDependency("verify", "report", "success"),
        ),
    )
    rows = {row["taskId"]: row for row in graph_diagnostics(graph)["blockedByFailureTasks"]}
    assert rows["report"]["predecessorTaskId"] == "bench"
    assert rows["report"]["rootCauseTaskId"] == "bench"
    assert rows["verify"]["predecessorTaskId"] == "report"
    assert rows["verify"]["rootCauseTaskId"] == "bench"


def test_completed_attempt_without_captured_effects_is_reported_as_unverified() -> None:
    """Mirror of T105: success with nothing observable is an inspect-me signal.

    Live Task DAG test: a review node closed as `completed` claiming it wrote
    `out/06-audit.md`, while the runtime captured no artifact and no effecting
    tool call.  Nothing in the payload said so.
    """
    from one.core.task_graph import ArtifactRef

    graph = TaskGraph(
        "g", "s",
        tasks=(
            TaskNode("impl", "Impl", status=TaskStatus.COMPLETED),
            TaskNode("audit", "Audit", status=TaskStatus.COMPLETED),
        ),
        attempts=(
            TaskAttempt("a1", "impl", 1, status=TaskStatus.COMPLETED,
                        artifacts=(ArtifactRef("file", "out/02-impl.md"),),
                        external_effects=({"tool": "write", "status": "completed"},)),
            TaskAttempt("a2", "audit", 1, status=TaskStatus.COMPLETED,
                        external_effects=({"tool": "bash", "status": "completed"},)),
            TaskAttempt("a3", "audit", 2, status=TaskStatus.COMPLETED),
            TaskAttempt("a4", "impl", 1, status=TaskStatus.FAILED,
                        external_effects=({"tool": "write", "status": "completed"},)),
        ),
    )
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["completedAttemptsWithoutCapturedEffectsCount"] == 1
    assert diagnostics["completedAttemptsWithoutCapturedEffects"] == [
        {"taskId": "audit", "attemptId": "a3"},
    ]
    assert "unverified" in (diagnostics["completedAttemptsWithoutCapturedEffectsHint"] or "")
    # The existing classes stay exactly as before: effects without a closed
    # success remain the side-effect list, never the new list.
    assert [item["attemptId"] for item in diagnostics["attemptsWithSideEffects"]] == ["a4"]


def test_completed_attempt_without_effects_hint_is_absent_when_everything_is_observed() -> None:
    """No hint, no list: an observed success stays exactly as quiet as before."""
    from one.core.task_graph import ArtifactRef

    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("impl", "Impl", status=TaskStatus.COMPLETED),),
        attempts=(TaskAttempt("a1", "impl", 1, status=TaskStatus.COMPLETED,
                              artifacts=(ArtifactRef("file", "out/a.md"),)),),
    )
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["completedAttemptsWithoutCapturedEffectsCount"] == 0
    assert diagnostics["completedAttemptsWithoutCapturedEffects"] == []
    assert diagnostics["completedAttemptsWithoutCapturedEffectsHint"] is None


def test_completed_attempt_with_effects_but_no_artifact_is_named_as_artifact_free() -> None:
    """Regression for the live `audit` node: two `bash` calls, zero artifacts, success.

    The effect evidence is real, yet nothing was produced, so the artifact signal
    is reported independently of ``externalEffects`` and both counts are separate.
    The signal changes no status, retry disposition, attempt budget or outcome.
    """
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("audit", "Audit", status=TaskStatus.COMPLETED),),
        attempts=(TaskAttempt("a-audit", "audit", 1, status=TaskStatus.COMPLETED,
                              external_effects=({"tool": "bash", "status": "completed"},
                                                {"tool": "bash", "status": "completed"})),),
    )
    before = graph_metrics(graph)
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["completedAttemptsWithoutArtifactsCount"] == 1
    assert diagnostics["completedAttemptsWithoutArtifacts"] == [{
        "taskId": "audit", "attemptId": "a-audit",
        "artifactCount": 0, "readArtifactCount": 0, "effectCount": 2,
        "effectTools": ["bash", "bash"], "noEffectingToolCall": False,
    }]
    assert "no artifact" in (diagnostics["completedAttemptsWithoutArtifactsHint"] or "")
    # The stricter class stays empty here: something observable did happen.
    assert diagnostics["completedAttemptsWithoutCapturedEffects"] == []
    assert diagnostics["completedAttemptsWithoutCapturedEffectsCount"] == 0
    assert diagnostics["completedAttemptsWithoutCapturedEffectsHint"] is None
    # Nothing about the task changed: status, budget and outcome are as before.
    assert diagnostics["statusCounts"] == {"completed": 1}
    assert diagnostics["outcome"] == "success"
    assert diagnostics["finished"] is before["finished"]
    assert diagnostics["attemptsWithSideEffects"] == []
    assert diagnostics["partialArtifactCount"] == 0
    assert [(task.task_id, task.status, task.max_attempts) for task in graph.tasks] == [
        ("audit", TaskStatus.COMPLETED, 1)
    ]
    assert graph.latest_attempt_for("audit").status is TaskStatus.COMPLETED
    assert len(graph.attempts) == 1


def test_read_only_completion_and_no_effect_completion_are_both_named() -> None:
    """A read-only node is reported the same way a do-nothing node is - as a signal."""
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("review", "Review", status=TaskStatus.COMPLETED),
               TaskNode("idle", "Idle", status=TaskStatus.COMPLETED)),
        attempts=(
            # Read-only attempt: reads are not effecting tools, so no effects, no artifacts.
            TaskAttempt("a-review", "review", 1, status=TaskStatus.COMPLETED),
            # A prior attempt of the same task that also captured nothing.
            TaskAttempt("a-idle-1", "idle", 1, status=TaskStatus.COMPLETED),
        ),
    )
    diagnostics = graph_diagnostics(graph)
    assert [item["attemptId"] for item in diagnostics["completedAttemptsWithoutArtifacts"]] == ["a-review", "a-idle-1"]
    assert [item["attemptId"] for item in diagnostics["completedAttemptsWithoutCapturedEffects"]] == ["a-review", "a-idle-1"]
    assert all(item["effectCount"] == 0 and item["noEffectingToolCall"] is True
               for item in diagnostics["completedAttemptsWithoutArtifacts"])
    # Still a successful, finished graph: the report is advisory, never a failure.
    assert diagnostics["outcome"] == "success"
    assert diagnostics["statusCounts"] == {"completed": 2}


def test_artifact_free_report_is_bound_to_its_attempt_and_stays_bounded() -> None:
    """Many effecting calls do not make the diagnostic list unbounded."""
    effects = tuple({"tool": "bash", "status": "completed", "index": index} for index in range(40))
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("audit", "Audit", status=TaskStatus.COMPLETED),),
        attempts=(TaskAttempt("a-audit", "audit", 1, status=TaskStatus.COMPLETED, external_effects=effects),),
    )
    entry = graph_diagnostics(graph)["completedAttemptsWithoutArtifacts"][0]
    assert entry["effectCount"] == 40          # the count is complete
    assert len(entry["effectTools"]) == 8      # the sample is bounded
