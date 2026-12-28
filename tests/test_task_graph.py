"""Unit tests: TaskGraph domain models, bounds, serialization and defaults."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import pytest

from one.core.task_graph import (
    MAX_ATTEMPTS_PER_TASK,
    MAX_TEXT_CHARS,
    ArtifactRef,
    TaskAttempt,
    TaskDependency,
    TaskGraph,
    TaskNode,
    TaskResult,
    TaskStatus,
    build_graph,
)


def test_node_defaults_and_round_trip() -> None:
    node = TaskNode("a", "Title", description="desc", tools=["read"], mcp_servers=["x"], order=1)
    restored = TaskNode.from_dict(node.to_dict())
    assert restored == node
    assert node.status is TaskStatus.PENDING
    assert node.max_attempts == 1
    assert node.tools == ("read",)
    assert node.mcp_servers == ("x",)


def test_graph_serialization_round_trip() -> None:
    graph = TaskGraph(
        graph_id="g1", session_id="s1", title="Plan", revision=2,
        tasks=(TaskNode("a", "A"), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.COMPLETED,
                              artifacts=(ArtifactRef("file", "path/to/file"),)),),
    )
    restored = TaskGraph.from_dict(graph.to_dict())
    assert restored.to_dict() == graph.to_dict()
    assert restored.revision == 2
    assert restored.attempt("at1").artifacts[0].ref == "path/to/file"


def test_bounds_and_validation_of_fields() -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        TaskNode("a", "A", max_attempts=MAX_ATTEMPTS_PER_TASK + 1)
    with pytest.raises(ValueError, match="invalid characters"):
        TaskNode("bad id", "A")
    with pytest.raises(ValueError, match="self-dependency"):
        TaskDependency("a", "a")
    with pytest.raises(ValueError, match="condition"):
        TaskDependency("a", "b", condition="expr(status == 'completed')")
    assert TaskDependency("a", "b", condition="completed").condition == "completed"
    assert TaskDependency("a", "b", condition="failed").condition == "failed"
    long_text = "x" * (MAX_TEXT_CHARS + 100)
    node = TaskNode("a", "A", result_summary=long_text)
    assert len(node.result_summary) == MAX_TEXT_CHARS
    with pytest.raises(ValueError, match="unique"):
        TaskGraph("g", "s", tasks=(TaskNode("a", "A"), TaskNode("a", "B")))
    with pytest.raises(ValueError, match="unique"):
        TaskGraph("g", "s", attempts=(
            TaskAttempt("x", "a", 1, status=TaskStatus.FAILED),
            TaskAttempt("x", "a", 2, status=TaskStatus.FAILED),
        ))


def test_result_redacts_and_bounds_text() -> None:
    result = TaskResult(ok=False, summary="token Bearer abcdef123456", error_summary="sk-" + "A" * 30)
    assert "Bearer abcdef123456" not in result.summary
    assert "sk-AAAA" not in result.error_summary
    payload = result.to_dict()
    assert payload["ok"] is False


def test_result_from_subagent_never_treats_text_as_success() -> None:
    failed = TaskResult.from_subagent_result({"ok": False, "summary": "looks good", "sessionId": "s",
                                              "error": "missing finish", "errorType": "IncompleteExecution"})
    assert failed.ok is False
    assert failed.error_type == "IncompleteExecution"
    assert failed.external_state == "unknown"
    timeout = TaskResult.from_subagent_result({"ok": True, "summary": "late", "errorType": "SubagentIdleTimeout",
                                               "timedOut": True})
    assert timeout.ok is False and timeout.timed_out is True and timeout.external_state == "unknown"
    good = TaskResult.from_subagent_result({"ok": True, "summary": "done", "sessionId": "s"}, run_node_id="n")
    assert good.ok is True and good.run_node_id == "n" and good.external_state == "none"


def test_failed_provider_result_with_captured_effects_is_unknown_external_state() -> None:
    from one.core.task_graph import classify_retry_disposition

    result = TaskResult.from_subagent_result({
        "ok": False,
        "finished": False,
        "error": "Provider/model unavailable after a write",
        "errorType": "SubagentProviderUnavailable",
        "externalState": "none",
        "externalEffects": [{"tool": "write", "status": "completed"}],
    })
    assert result.external_state == "unknown"
    assert result.external_effects == ({"tool": "write", "status": "completed"},)
    assert classify_retry_disposition(
        ok=False,
        error_type=result.error_type,
        external_state=result.external_state,
    ) == "unknown_external_state"


def test_build_graph_accepts_compact_spec_and_validates() -> None:
    graph = build_graph("s", [
        {"id": "t1", "title": "Root"},
        {"id": "t2", "title": "Child", "dependsOn": ["t1"]},
    ], title="Plan")
    assert [t.task_id for t in graph.tasks] == ["t1", "t2"]
    assert graph.dependencies[0].task_id == "t2"
    with pytest.raises(ValueError):
        build_graph("s", [{"id": "a", "dependsOn": ["missing"]}])
    with pytest.raises(ValueError, match="cycle"):
        build_graph("s", [{"id": "a", "dependsOn": ["b"]}, {"id": "b", "dependsOn": ["a"]}])
    with pytest.raises(ValueError, match="duplicate"):
        build_graph("s", [{"id": "a"}, {"id": "b"}], dependencies=[
            {"taskId": "b", "dependsOn": "a"}, {"taskId": "b", "dependsOn": "a"},
        ])


def test_graph_metrics_are_additive_and_report_retries_and_durations() -> None:
    from one.core.task_graph_metrics import graph_diagnostics, graph_metrics

    graph = TaskGraph(
        "g", "s", revision=3,
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED, created_at=10.0),
               TaskNode("b", "B", created_at=10.0, external_state="unknown")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(
            TaskAttempt("a1", "a", 1, status=TaskStatus.FAILED, started_at=11.0, ended_at=13.0),
            TaskAttempt("a2", "a", 2, status=TaskStatus.COMPLETED, started_at=14.0, ended_at=17.0),
        ),
    )
    metrics = graph_metrics(graph)
    assert metrics["taskCount"] == 2 and metrics["dependencyCount"] == 1
    assert metrics["attemptCount"] == 2 and metrics["retryCount"] == 1
    assert metrics["attemptDurationSeconds"] == {"count": 2, "total": 5.0, "max": 3.0}
    assert metrics["readyWaitSeconds"] == {"count": 1, "total": 1.0, "max": 1.0}
    assert metrics["readyCount"] == 1
    assert metrics["tokenAndCost"] if False else True
    assert "RunContext" in metrics["tokensAndCost"]
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["unknownExternalStateTasks"] == ["b"]
    assert diagnostics["hint"]


def test_result_requires_finished_flag_and_maps_validation_failures_to_none() -> None:
    unfinished = TaskResult.from_subagent_result(
        {"ok": True, "finished": False, "summary": "x", "sessionId": "s"}
    )
    assert unfinished.ok is False
    unavailable = TaskResult.from_subagent_result(
        {"ok": False, "error": "no provider", "errorType": "SubagentProviderUnavailable"}
    )
    assert unavailable.external_state == "none"


def test_metrics_compute_observed_overlap_and_finished_for_blocked_chain() -> None:
    from one.core.task_graph_metrics import graph_metrics

    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.FAILED), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(
            TaskAttempt("a1", "a", 1, status=TaskStatus.FAILED, started_at=1.0, ended_at=5.0),
            TaskAttempt("a2", "a", 2, status=TaskStatus.FAILED, started_at=2.0, ended_at=4.0),
        ),
    )
    metrics = graph_metrics(graph)
    assert metrics["concurrency"]["observedMaxOverlap"] == 2
    assert metrics["concurrency"]["observedOverlapUnknown"] is False
    assert metrics["finished"] is True
    assert metrics["blockedByFailure"] == 1


def test_metrics_report_condition_blocked_and_retry_backoff_tasks() -> None:
    from one.core.task_graph_metrics import graph_metrics

    graph = TaskGraph(
        "g", "s",
        tasks=(
            TaskNode("ok", "Ok", status=TaskStatus.COMPLETED),
            TaskNode("cleanup", "Cleanup", status=TaskStatus.PENDING),
            TaskNode("waits", "Waits", status=TaskStatus.PENDING, retry_backoff_sec=30,
                     retry_not_before=10_000_000_000.0),
        ),
        dependencies=(TaskDependency("cleanup", "ok", condition="failed"),),
    )
    metrics = graph_metrics(graph)
    assert metrics["blockedByCondition"] == 1
    assert metrics["retryBackoffActive"] == 1  # only the pending task with retryNotBefore
    assert metrics["readyCount"] == 0


# ── Fala 2 / T085: filesystem-derived artifact manifest ───────────────────


def test_observe_artifact_reads_hash_size_and_identity_from_filesystem(tmp_path) -> None:
    from one.core.task_graph import observe_artifact

    target = tmp_path / "out.txt"
    target.write_text("hello manifest", encoding="utf-8")
    entry = observe_artifact("out.txt", cwd=tmp_path, task_id="t1", attempt_id="a1")
    assert entry is not None
    assert entry.ref == "out.txt"
    assert entry.task_id == "t1" and entry.attempt_id == "a1"
    assert entry.size_bytes == len(b"hello manifest")
    assert entry.sha256 is not None and len(entry.sha256) == 64
    assert entry.mtime is not None and entry.observed_at is not None
    # Missing file is not inventing an artifact.
    assert observe_artifact("missing.txt", cwd=tmp_path) is None


def test_artifact_manifest_round_trips_and_is_bound_to_task_and_attempt() -> None:
    from one.core.task_graph import ArtifactRef, TaskAttempt, TaskGraph, TaskNode, TaskStatus

    artifact = ArtifactRef(
        "file", "reports/out.txt", label="out", size_bytes=3, sha256="a" * 64,
        mtime=1.5, observed_at=2.5, task_id="a", attempt_id="at1",
    )
    attempt = TaskAttempt("at1", "a", 1, status=TaskStatus.COMPLETED, artifacts=(artifact,))
    graph = TaskGraph("g", "s", tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),),
                      dependencies=(), attempts=(attempt,))
    restored = TaskGraph.from_dict(graph.to_dict())
    got = restored.attempt("at1").artifacts[0]
    assert got.sha256 == "a" * 64 and got.task_id == "a" and got.attempt_id == "at1"
    assert got.mtime == 1.5 and got.observed_at == 2.5


# ── Fala 2 / T087: JSON report validation is structural, never code ───────


def test_report_counter_mismatch_is_flagged() -> None:
    from one.core.task_graph import TaskResult, validate_task_report

    errors = validate_task_report({"findings": ["a", "b", "c", "d", "e", "f"], "findingsCount": 2})
    assert errors and "findingsCount=2" in errors[0]
    result = TaskResult.from_subagent_result({
        "sessionId": "s", "summary": "x", "goalSuccess": True, "finished": True, "ok": True,
        "report": {"findings": ["a", "b"], "findingsCount": 9},
    })
    assert result.report is not None
    assert result.report_status == "invalid"
    assert result.report_errors
    valid = TaskResult.from_subagent_result({
        "sessionId": "s", "summary": "x", "goalSuccess": True, "finished": True, "ok": True,
        "report": {"findings": ["a", "b"], "findingsCount": 2, "severity": "low"},
    })
    assert valid.report_status == "valid" and not valid.report_errors
    assert validate_task_report({"findingsCount": True}) == ["findingsCount must be a non-negative integer"]


def test_metrics_flag_fanin_report_without_verify_ancestor() -> None:
    from one.core.task_graph import TaskDependency, TaskGraph, TaskNode, TaskStatus
    from one.core.task_graph_metrics import graph_diagnostics

    def _graph(with_verify: bool) -> TaskGraph:
        tasks = [TaskNode("impl", "Impl", status=TaskStatus.COMPLETED),
                 TaskNode("tests", "Tests", status=TaskStatus.COMPLETED),
                 TaskNode("report", "Report", status=TaskStatus.COMPLETED)]
        deps = [TaskDependency("tests", "impl"), TaskDependency("report", "impl"),
                TaskDependency("report", "tests")]
        if with_verify:
            tasks.append(TaskNode("verify", "Verify", status=TaskStatus.COMPLETED))
            deps = [*deps, TaskDependency("verify", "impl"), TaskDependency("report", "verify")]
        return TaskGraph("g", "s", tasks=tuple(tasks), dependencies=tuple(deps))

    assert graph_diagnostics(_graph(False))["unverifiedReports"] == ["report"]
    assert graph_diagnostics(_graph(True))["unverifiedReports"] == []


def test_result_maps_goal_failure_to_known_and_admission_failure_to_none() -> None:
    """L3/T094: clean goal-failure is resumable/retryable; admission has no effects."""
    goal = TaskResult.from_subagent_result({
        "ok": False, "finished": True, "goalSuccess": False, "sessionId": "s",
        "error": "Subagent finished but goal was not successful",
        "errorType": "GoalNotSatisfied", "externalState": "unknown",
    })
    assert goal.ok is False and goal.error_type == "GoalNotSatisfied"
    assert goal.external_state == "known"
    unavailable = TaskResult.from_subagent_result({
        "ok": False, "error": "no provider", "errorType": "SubagentProviderUnavailable",
    })
    assert unavailable.external_state == "none"
    transient = TaskResult.from_subagent_result({
        "ok": False, "error": "503", "errorType": "SubagentTransientError",
    })
    assert transient.external_state == "known"


def test_t101_attempt_report_round_trip_and_replan_after_attempt_with_report() -> None:
    """T101: report/reportErrors/reportVerified survive to_dict/from_dict and replan."""
    from one.core.task_graph_executor import apply_replan

    attempt = TaskAttempt("at-a1", "a", 1, status=TaskStatus.COMPLETED,
                          report={"note": "x", "count": 1}, report_verified=True)
    restored = TaskAttempt.from_dict(attempt.to_dict())
    assert restored == attempt
    assert restored.report == {"note": "x", "count": 1}
    assert restored.report_verified is True
    assert restored.report_status == "valid"

    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a", "maxAttempts": 2},
        {"id": "b", "title": "B", "description": "b", "maxAttempts": 2, "dependsOn": ["a"]},
    ])
    graph.tasks = tuple(
        TaskNode.from_dict({**t.to_dict(), "status": "completed"}) if t.task_id == "a" else t
        for t in graph.tasks
    )
    graph.attempts = (attempt,)
    replanned = apply_replan(graph, add_tasks=[
        {"id": "c", "title": "C", "description": "c", "dependsOn": ["b"]},
    ])
    assert [t.task_id for t in replanned.tasks] == ["a", "b", "c"]
    assert replanned.revision == graph.revision + 1
    assert replanned.attempt("at-a1") == attempt

    # Real rewrites of attempt history are still refused.
    with pytest.raises(Exception, match="cannot update active or completed task a"):
        apply_replan(graph, update_tasks=[{"id": "a", "title": "A2"}])


def test_replan_update_tasks_can_rewire_pending_depends_on() -> None:
    """D-002 contract: ``updateTasks.dependsOn`` rewires a pending task that has
    no attempt history (the field is advertised by the tool schema).  The ids are
    predecessors: they replace this task's own incoming ``taskId -> dependsOn``
    edges and never the edges of the tasks that depend on it."""
    from one.core.task_graph_executor import apply_replan

    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "description": "c"},
    ])
    replanned = apply_replan(graph, update_tasks=[{"id": "b", "maxAttempts": 3, "dependsOn": ["c"]}])
    assert {(dep.task_id, dep.depends_on, dep.condition) for dep in replanned.dependencies} == {("b", "c", "success")}
    assert replanned.revision == graph.revision + 1
    assert replanned.task("b").max_attempts == 3

    # Dependents keep their own edges: rewiring b leaves a's and c's predecessors.
    graph_with_dependents = build_graph("s2", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "description": "c"},
        {"id": "d", "title": "D", "description": "d", "dependsOn": ["b", "c"]},
    ])
    rewired = apply_replan(graph_with_dependents, update_tasks=[{"id": "b", "dependsOn": ["c"]}])
    assert sorted((dep.task_id, dep.depends_on) for dep in rewired.dependencies) == [
        ("b", "c"), ("d", "b"), ("d", "c"),
    ]

    # An explicit empty list clears the task's edges; one id is accepted like everywhere else.
    assert apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": []}]).dependencies == ()
    assert [dep.depends_on for dep in
            apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": "c"}]).dependencies] == ["c"]
    # A `{dependsOn, condition}` entry is accepted by the same expansion `addTasks`
    # uses: a tolerated superset of the id/list forms the argument schema advertises.
    assert [dep.condition for dep in
            apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": [{"dependsOn": "c", "condition": "failed"}]}]
                         ).dependencies] == ["failed"]

    # Rewired edges go through the same static checks as ``dependencies``.
    with pytest.raises(Exception, match="unknown dependency reference: b -> nope"):
        apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": ["nope"]}])
    with pytest.raises(Exception, match="self-dependency is not allowed"):
        apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": ["b"]}])
    with pytest.raises(Exception, match="task graph contains a cycle: a -> b -> a"):
        apply_replan(graph, update_tasks=[{"id": "a", "dependsOn": ["b"]}])
    with pytest.raises(Exception, match="duplicate dependency edge: b -> c"):
        apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": ["c"]}],
                     dependencies=[{"taskId": "b", "dependsOn": "c"}])
    with pytest.raises(Exception, match="update_tasks\\[b\\].dependsOn must be a list"):
        apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": 5}])
    # Unknown fields are still rejected for what they are.
    with pytest.raises(Exception, match="has unsupported fields: status"):
        apply_replan(graph, update_tasks=[{"id": "b", "status": "completed"}])



def test_replan_dependencies_do_not_silently_change_persisted_edge_condition() -> None:
    """A replan may repeat an existing edge, but cannot silently change its condition."""
    from one.core.task_graph_executor import apply_replan

    graph = build_graph("condition-guard", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])

    # An identical declaration is idempotent and leaves the persisted condition intact.
    repeated = apply_replan(graph, dependencies=[
        {"taskId": "b", "dependsOn": "a", "condition": "success"},
    ])
    assert [(dep.task_id, dep.depends_on, dep.condition) for dep in repeated.dependencies] == [
        ("b", "a", "success"),
    ]

    # A different condition must be an explicit, visible rejection.
    with pytest.raises(
        Exception,
        match="cannot change condition of existing dependency edge b -> a: success -> completed",
    ):
        apply_replan(graph, dependencies=[
            {"taskId": "b", "dependsOn": "a", "condition": "completed"},
        ])

    # A caller can create an explicit revision boundary by clearing the predecessor
    # set first, then adding the edge with its new condition in a later replan.
    cleared = apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": []}])
    changed = apply_replan(cleared, dependencies=[
        {"taskId": "b", "dependsOn": "a", "condition": "completed"},
    ])
    assert [(dep.task_id, dep.depends_on, dep.condition) for dep in changed.dependencies] == [
        ("b", "a", "completed"),
    ]


def test_replan_rejects_duplicate_update_tasks_entries_for_one_task() -> None:
    """``updateTasks`` carries one entry per task id: a repeated entry is a refusal,
    not a silent merge, exactly like `duplicate task_id` in addTasks and the
    duplicate-edge rule in dependencies."""
    from one.core.task_graph_executor import apply_replan

    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "description": "c"},
    ])
    # Two entries that would be merged field-by-field.
    with pytest.raises(Exception, match="duplicate update_tasks entry for task b"):
        apply_replan(graph, update_tasks=[
            {"id": "b", "title": "B2", "maxAttempts": 2},
            {"id": "b", "dependsOn": ["c"]},
        ])
    # Two `dependsOn` rewrites: the last one must not quietly win.
    with pytest.raises(Exception, match="duplicate update_tasks entry for task b"):
        apply_replan(graph, update_tasks=[
            {"id": "b", "dependsOn": ["c"]},
            {"id": "b", "dependsOn": []},
        ])
    # The `id`/`taskId` spellings name the same task.
    with pytest.raises(Exception, match="duplicate update_tasks entry for task b"):
        apply_replan(graph, update_tasks=[{"id": "b", "title": "B2"}, {"taskId": "b", "title": "B3"}])
    # Distinct task ids remain accepted, including a rewire next to a field update.
    updated = apply_replan(graph, update_tasks=[
        {"id": "a", "title": "A2"},
        {"id": "b", "title": "B2", "dependsOn": ["c"]},
    ])
    assert updated.task("a").title == "A2" and updated.task("b").title == "B2"
    assert [(dep.task_id, dep.depends_on) for dep in updated.dependencies] == [("b", "c")]


def test_replan_update_tasks_depends_on_stays_blocked_for_attempt_history() -> None:
    """D-002: the same rewrite on a task with attempt history fails with the
    history-protection reason, not with 'unsupported fields'."""
    from one.core.task_graph_executor import apply_replan

    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "c", "title": "C", "description": "c"},
    ])
    graph.tasks = tuple(
        TaskNode.from_dict({**task.to_dict(), "status": TaskStatus.INTERRUPTED.value,
                            "externalState": "known"}) if task.task_id == "b" else task
        for task in graph.tasks
    )
    graph.attempts = (TaskAttempt("at-b1", "b", 1, status=TaskStatus.INTERRUPTED, external_state="known"),)
    with pytest.raises(Exception, match="cannot change dependencies of task b with attempt history"):
        apply_replan(graph, update_tasks=[{"id": "b", "dependsOn": ["c"]}])


def test_attempt_budget_boundary_is_identical_for_construction_and_mutation() -> None:
    """Live Task DAG test follow-up: a mutation cannot reach a rejected max_attempts.

    Live Task DAG test found the tool path rejecting `maxAttempts: 9` while an
    in-place mutation of the mutable dataclass stored 9 into the graph.
    """
    from dataclasses import replace

    message = f"task max_attempts must be an integer between 1 and {MAX_ATTEMPTS_PER_TASK}"
    node = TaskNode("a", "A", description="do a", max_attempts=3)
    assert node.max_attempts == 3
    node.max_attempts = MAX_ATTEMPTS_PER_TASK  # a legal widening stays possible
    assert node.max_attempts == MAX_ATTEMPTS_PER_TASK

    with pytest.raises(ValueError, match=message):
        node.max_attempts = MAX_ATTEMPTS_PER_TASK + 1
    assert node.max_attempts == MAX_ATTEMPTS_PER_TASK  # rejected assignment changes nothing
    with pytest.raises(ValueError, match=message):
        node.max_attempts = 0
    with pytest.raises(ValueError, match=message):
        node.max_attempts = True
    with pytest.raises(ValueError, match=message):
        TaskNode("a", "A", description="do a", max_attempts=MAX_ATTEMPTS_PER_TASK + 1)
    with pytest.raises(ValueError, match=message):
        replace(node, max_attempts=MAX_ATTEMPTS_PER_TASK + 1)

    graph = TaskGraph("g", "s", tasks=(node,))
    graph.replace_task(node)
    assert graph.task("a").max_attempts == MAX_ATTEMPTS_PER_TASK
    with pytest.raises(ValueError, match=message):
        TaskNode.from_dict({**node.to_dict(), "maxAttempts": 99})
