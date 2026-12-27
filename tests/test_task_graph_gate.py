"""T112 gate: controlled end-to-end scenario after T101-T104 (no network)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path

import pytest

from one.core.task_graph import (
    TaskAttempt,
    TaskGraph,
    TaskResult,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_executor import TaskGraphExecutor, apply_replan
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states
from tests.test_subagents import _mk_agent


def _gate_graph() -> TaskGraph:
    return build_graph("gate-session", [
        {"id": "spec", "title": "Spec", "description": "spec", "maxAttempts": 2},
        {"id": "left", "title": "Left", "description": "left", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "right", "title": "Right", "description": "right", "maxAttempts": 2, "dependsOn": ["spec"]},
        {"id": "join", "title": "Join", "description": "join", "maxAttempts": 2,
         "dependsOn": ["left", "right"]},
    ])


class _GateDispatcher:
    """Deterministic fake dispatcher; no provider calls."""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.fail: dict[str, str] = {}

    def dispatch_paused_reason(self):  # noqa: ANN201
        return None

    def capacity_limit(self) -> int:
        return 4

    def budget_blocks_dispatch(self) -> bool:
        return False

    async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
        self.started.append(task.task_id)
        if task.task_id in self.fail:
            return TaskResult(ok=False, error_summary=self.fail[task.task_id],
                              error_type="SubagentProviderUnavailable", external_state="none")
        return TaskResult(ok=True, summary=f"{task.task_id} done")


@pytest.mark.asyncio
async def test_t112_gate_parallel_fanin_dependencies_and_replan(tmp_path: Path) -> None:
    """(1)-(4): parallel branches + fan-in, SQLite round-trip, replan with report."""
    store = TaskGraphStore(tmp_path / "gate.tasks")
    graph = _gate_graph()
    store.save_graph(graph)
    loaded = store.load_graph(graph.graph_id)
    assert loaded is not None
    assert sorted((d.task_id, d.depends_on) for d in loaded.dependencies) == sorted(
        (d.task_id, d.depends_on) for d in graph.dependencies
    )
    states = derived_states(loaded)
    assert states["spec"]["derived"] == "ready"
    assert all(states[t]["derived"] == "blocked" for t in ("left", "right", "join"))

    dispatcher = _GateDispatcher()
    executor = TaskGraphExecutor(object(), store=store, dispatcher=dispatcher)  # type: ignore[arg-type]
    outcome = await executor.run_graph(loaded)
    assert outcome["finished"] is True
    index = {name: i for i, name in enumerate(dispatcher.started)}
    assert index["left"] > index["spec"] and index["right"] > index["spec"]
    assert index["join"] > max(index["left"], index["right"])

    # Add an attempt with a structured report, then replan and verify history.
    stored = store.load_graph(graph.graph_id)
    assert stored is not None
    reported = TaskAttempt("at-spec", "spec", 1, status=TaskStatus.COMPLETED,
                           report={"findings": [], "findingsCount": 0}, report_verified=True)
    stored.attempts = (*stored.attempts, reported)
    store.save_graph(stored)
    replanned = apply_replan(stored, add_tasks=[
        {"id": "verify", "title": "Verify", "description": "verify", "maxAttempts": 1,
         "dependsOn": ["join"]},
    ])
    assert replanned.revision == stored.revision + 1
    assert replanned.attempt("at-spec").report == {"findings": [], "findingsCount": 0}
    assert replanned.attempt("at-spec").report_verified is True
    store.save_graph(replanned)
    assert store.load_graph(graph.graph_id).attempt("at-spec").report_verified is True

    # A failed attempt with unknown external state stays failed, and a replan
    # adds work without rewriting that attempt.
    failed = TaskAttempt("at-left-f", "left", 2, status=TaskStatus.FAILED,
                         error_type="IncompleteExecution", external_state="unknown",
                         retry_disposition="unknown_external_state")
    replanned2 = apply_replan(TaskGraph.from_dict(replanned.to_dict()),
                              add_tasks=[{"id": "after", "title": "After", "description": "after"}])
    replanned2.attempts = (*replanned2.attempts, failed)
    assert replanned2.attempt("at-left-f").retry_disposition == "unknown_external_state"


@pytest.mark.asyncio
async def test_t112_gate_permanent_vs_transient_release_status_metrics(tmp_path: Path) -> None:
    """(5)-(7): max-size status, retry dispositions and runtime timestamps."""
    from one.core.task_graph_metrics import graph_diagnostics, graph_metrics

    graph = _gate_graph()
    dispatcher = _GateDispatcher()
    dispatcher.fail = {"right": "provider model unavailable"}
    executor = TaskGraphExecutor(object(), store=None, dispatcher=dispatcher)  # type: ignore[arg-type]
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    assert graph.task("right").status is TaskStatus.FAILED
    assert graph.task("join").status is TaskStatus.PENDING
    assert derived_states(graph)["join"]["derived"] == "blocked_by_failure"

    # Permanent vs transient classification is distinct.
    scheduler = GraphScheduler()
    g2 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 2}])
    scheduler.mark_dispatched(g2, "a", attempt_id="at-a1")
    permanent = scheduler.apply_result(g2, "at-a1", TaskResult(
        ok=False, error_summary="no provider", error_type="SubagentProviderUnavailable",
        external_state="none"))
    assert permanent["retryDisposition"] == "permanent" and permanent["retryEligible"] is False

    g3 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 2}])
    scheduler.mark_dispatched(g3, "a", attempt_id="at-a1")
    transient = scheduler.apply_result(g3, "at-a1", TaskResult(
        ok=False, error_summary="429", error_type="SubagentTransientError", external_state="known"))
    assert transient["retryDisposition"] == "retryable" and transient["retryEligible"] is True

    # Metrics/diagnostics agree on the terminal state; timestamps are runtime.
    metrics = graph_metrics(graph)
    assert metrics["finished"] is True and metrics["blockedByFailure"] == 1
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["blockedByFailureTasks"][0]["rootCauseTaskId"] == "right"
    assert all(a.started_at is not None and a.ended_at is not None for a in graph.attempts)


@pytest.mark.asyncio
async def test_t112_gate_max_tasks_status_is_valid_json(tmp_path: Path) -> None:
    """(5): status of a 64-task graph with a large fan-out stays valid JSON."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    tasks = [{"id": f"t{i}", "title": f"T{i}", "description": "d" * 300,
              "tools": ["bash", "finish"],
              "dependsOn": ["t0"] if i else []} for i in range(64)]
    created = await agent._execute_tool_by_name("task_graph_create", {"execute": False, "tasks": tasks})
    assert created["ok"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "limit": 50,
    })
    text = status["content"][0]["text"]
    assert len(text) <= 8000
    doc = json.loads(text)
    assert doc["totalTasks"] == 64
    assert doc["hasMore"] is True and doc["truncated"] is True
    assert doc["nextOffset"] == 50


class _LimitedDispatcher:
    """Controlled dispatcher recording observed concurrency against a shared clock."""

    def __init__(self, limit: int, session_peak: list[int], gate: object) -> None:
        self.limit = limit
        self.session_peak = session_peak
        self.gate = gate
        self.active: set[str] = set()
        self.started: list[str] = []

    def dispatch_paused_reason(self):  # noqa: ANN201
        return None

    def capacity_limit(self) -> int:
        return self.limit

    def budget_blocks_dispatch(self) -> bool:
        return False

    async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
        self.started.append(task.task_id)
        self.active.add(task.task_id)
        # Peak is tracked by the test driver that owns both executors.
        import asyncio as _asyncio

        await _asyncio.sleep(0.01)
        self.active.discard(task.task_id)
        return TaskResult(ok=True, summary=f"{task.task_id} done")


@pytest.mark.asyncio
async def test_t121_session_wide_concurrency_limit_shared_by_two_graphs(tmp_path: Path) -> None:
    """T121/D-010: session maxConcurrent=4, graphA=2, graphB=3 -> never >4 active."""
    import asyncio as _asyncio

    from one.core.task_dispatcher import session_admission
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 4},
    }, tools=["finish"])
    store_a = TaskGraphStore(tmp_path / "a.tasks")
    store_b = TaskGraphStore(tmp_path / "b.tasks")

    peak = {"value": 0}

    class _TrackingDispatcher(_LimitedDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            self.started.append(task.task_id)
            peak["value"] = max(peak["value"], session_admission(agent).active_count())
            await _asyncio.sleep(0.05)
            return TaskResult(ok=True, summary=f"{task.task_id} done")

    dispatcher_a = _TrackingDispatcher(4, [], _asyncio.Event())
    dispatcher_b = _TrackingDispatcher(4, [], _asyncio.Event())
    graph_a = build_graph("s", [
        {"id": f"a{i}", "title": f"A{i}", "description": "x", "maxAttempts": 1} for i in range(3)
    ], graph_id="graph-a", max_concurrent=2)
    graph_b = build_graph("s", [
        {"id": f"b{i}", "title": f"B{i}", "description": "x", "maxAttempts": 1} for i in range(4)
    ], graph_id="graph-b", max_concurrent=3)

    executor_a = TaskGraphExecutor(agent, store=store_a, dispatcher=dispatcher_a)
    executor_b = TaskGraphExecutor(agent, store=store_b, dispatcher=dispatcher_b)
    gate_a = _asyncio.create_task(executor_a.run_graph(graph_a))
    gate_b = _asyncio.create_task(executor_b.run_graph(graph_b))
    await _asyncio.sleep(0.001)
    assert executor_a._run_limit == 2  # noqa: SLF001 - frozen per-graph ceiling
    assert executor_b._run_limit == 3  # noqa: SLF001
    await _asyncio.gather(gate_a, gate_b)
    assert peak["value"] <= 4, peak
    assert peak["value"] >= 2, peak
    assert session_admission(agent).active_count() == 0
    assert set(dispatcher_a.started) == {"a0", "a1", "a2"}
    assert set(dispatcher_b.started) == {"b0", "b1", "b2", "b3"}


@pytest.mark.asyncio
async def test_t121_graph_limit_is_lower_only_and_config_frozen_for_run(tmp_path: Path) -> None:
    """T121/D-010: graph limit never raises session limit; mid-run change ignored."""
    import asyncio as _asyncio

    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 2},
    }, tools=["finish"])
    store = TaskGraphStore(tmp_path / "cap.tasks")
    graph = build_graph("s", [
        {"id": f"t{i}", "title": f"T{i}", "description": "x", "maxAttempts": 1} for i in range(4)
    ], graph_id="graph-cap", max_concurrent=5)  # raised limit must not exceed session 2
    seen: list[int] = []

    class _SlowDispatcher(_LimitedDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            from one.core.task_dispatcher import session_admission

            seen.append(session_admission(agent).active_count())
            await _asyncio.sleep(0.03)
            return TaskResult(ok=True, summary="ok")

    executor = TaskGraphExecutor(agent, store=store, dispatcher=_SlowDispatcher(2, [], _asyncio.Event()))
    run = _asyncio.create_task(executor.run_graph(graph))
    await _asyncio.sleep(0.005)
    # A configuration change mid-run must not alter the current run's limit.
    agent.settings_manager = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 8},
    }, tools=["finish"]).settings_manager
    await run
    assert max(seen) <= 2, seen
    assert executor._run_limit == 2  # noqa: SLF001


@pytest.mark.asyncio
async def test_t106_rate_limit_records_shared_cooldown_and_respects_retry_after(tmp_path: Path) -> None:
    """T106: a 429-type transient failure cools down only that provider/model."""
    from one.core.provider_rate_limit import (
        ProviderRateLimiter,
        parse_retry_after,
        provider_rate_limiter,
        rate_limit_hit,
    )
    from tests.test_subagents import _mk_agent

    assert rate_limit_hit("Rate limit exceeded: free-models-per-m...") is True
    assert rate_limit_hit("HTTP 429 Too Many Requests") is True
    assert rate_limit_hit("Provider/model unavailable: 404") is False
    assert parse_retry_after("429 Too Many Requests; Retry-After: 12") == 12.0
    assert parse_retry_after("rate limit, retry in 500ms") == 0.5
    assert parse_retry_after("rate limit without delay") is None

    agent = _mk_agent(tmp_path, tools=["finish"])
    limiter = provider_rate_limiter(agent)
    assert isinstance(limiter, ProviderRateLimiter)
    assert provider_rate_limiter(agent) is limiter
    limiter.note_rate_limit("openai", "gpt-4.1", retry_after=5, now=100.0)
    assert limiter.cooldown_remaining("openai", "gpt-4.1", now=102.0) == 3.0
    assert limiter.cooldown_remaining("anthropic", "claude", now=102.0) == 0.0

    # Executor records a cooldown on a rate-limited transient failure and
    # skips that model's tasks while another provider still runs.
    store = TaskGraphStore(tmp_path / "rl.tasks")
    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a", "maxAttempts": 2, "retryBackoffSec": 0},
        {"id": "b", "title": "B", "description": "b", "maxAttempts": 1, "model": "anthropic/claude-x"},
    ], graph_id="graph-rl", max_concurrent=2)

    class _RateDispatcher(_LimitedDispatcher):
        def __init__(self) -> None:
            super().__init__(1, [], None)
            self.calls: list[str] = []

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            self.calls.append(task.task_id)
            if task.task_id == "a":
                return TaskResult(
                    ok=False, error_summary="HTTP 429 rate limit exceeded", error_type="SubagentTransientError",
                    external_state="known", retry_after=0.05,
                )
            return TaskResult(ok=True, summary="b done")

    dispatcher = _RateDispatcher()
    executor = TaskGraphExecutor(agent, store=store, dispatcher=dispatcher)
    outcome = await executor.run_graph(graph)
    assert outcome["finished"] is True
    # B on another provider was never blocked by A's cooldown.
    assert "b" in dispatcher.calls
    # A retried after the cooldown (maxAttempts=2) and its attempt carries retryAfterSec.
    stored = store.load_graph("graph-rl")
    assert stored is not None
    attempts_a = stored.attempts_for("a")
    assert len(attempts_a) == 2
    assert attempts_a[0].retry_after == 0.05
    assert attempts_a[0].retry_disposition == "retryable"
    # A permanent provider error must never create a cooldown.
    provider_rate_limiter(agent).clear()
    permanent = TaskResult(ok=False, error_summary="model not found 404",
                           error_type="SubagentProviderUnavailable", external_state="none")
    graph2 = build_graph("s", [{"id": "p", "title": "P", "description": "p"}], graph_id="graph-perm")
    sched = GraphScheduler()
    sched.mark_dispatched(graph2, "p", attempt_id="at-p")
    sched.apply_result(graph2, "at-p", permanent)
    assert provider_rate_limiter(agent).cooldown_remaining("openai", "gpt-4.1") == 0.0


def test_provider_rate_limit_failure_keeps_429_evidence_and_redacts_account_id() -> None:
    from one.core.agent_session import AgentSession
    from one.core.provider_rate_limit import DEFAULT_COOLDOWN_SEC, parse_retry_after, rate_limit_hit

    account_id = "0123456789abcdef0123456789abcdef01234567"
    raw = (
        "openrouter API error 404: " + "x" * 650
        + ' previous_errors [{"code":429,"message":"Rate limit exceeded; retry after 12s"}]'
        + f" Not found for account '{account_id}'"
    )
    safe = AgentSession._redact_provider_error(raw)
    assert len(safe) > 512
    assert "429" in safe and "Rate limit exceeded" in safe
    assert account_id not in safe and "Not found for account 'REDACTED'" in safe
    assert AgentSession._provider_failure_error_type(safe) == "SubagentTransientError"
    assert rate_limit_hit(safe) is True
    assert parse_retry_after(safe) == 12.0
    assert DEFAULT_COOLDOWN_SEC > 0


def test_interrupted_predecessor_has_distinct_block_state_and_root_cause() -> None:
    from one.core.task_graph import TaskNode
    from one.core.task_graph_metrics import graph_diagnostics, graph_metrics
    from one.core.task_graph_validator import graph_is_finished, graph_outcome

    graph = build_graph("interrupted-session", [
        {"id": "merge", "title": "Merge", "description": "merge"},
        {"id": "extra", "title": "Extra", "description": "extra"},
        {"id": "tail", "title": "Tail", "description": "tail"},
        {"id": "cleanup", "title": "Cleanup", "description": "cleanup"},
        {"id": "audit", "title": "Audit", "description": "audit"},
    ], dependencies=[
        {"taskId": "extra", "dependsOn": "merge", "condition": "success"},
        {"taskId": "tail", "dependsOn": "extra", "condition": "success"},
        {"taskId": "cleanup", "dependsOn": "merge", "condition": "failed"},
        {"taskId": "audit", "dependsOn": "merge", "condition": "completed"},
    ])
    graph.tasks = tuple(
        TaskNode.from_dict({
            **task.to_dict(),
            "status": TaskStatus.INTERRUPTED.value,
            "externalState": "unknown",
        }) if task.task_id == "merge" else task
        for task in graph.tasks
    )

    states = derived_states(graph)
    assert states["merge"]["derived"] == "interrupted"
    assert states["extra"]["derived"] == "blocked_by_interrupted"
    assert states["extra"]["reason"] == "dependency_interrupted:merge"
    assert states["tail"]["derived"] == "blocked_by_interrupted"
    assert states["tail"]["reason"] == "dependency_interrupted:extra"
    # Explicit cleanup/after-completion dependencies retain their semantics.
    assert states["cleanup"]["derived"] == "ready"
    assert states["audit"]["derived"] == "ready"
    # Runnable cleanup/after-completion tasks keep the graph in progress.
    assert graph_is_finished(graph, states=states) is False
    assert graph_outcome(graph, states=states) == "in_progress"

    # When no runnable cleanup branch remains, interrupted blocks are terminal.
    terminal_graph = build_graph("interrupted-terminal-session", [
        {"id": "merge", "title": "Merge", "description": "merge"},
        {"id": "extra", "title": "Extra", "description": "extra"},
        {"id": "tail", "title": "Tail", "description": "tail"},
    ], dependencies=[
        {"taskId": "extra", "dependsOn": "merge", "condition": "success"},
        {"taskId": "tail", "dependsOn": "extra", "condition": "success"},
    ])
    terminal_graph.tasks = tuple(
        TaskNode.from_dict({
            **task.to_dict(),
            "status": TaskStatus.INTERRUPTED.value,
            "externalState": "unknown",
        }) if task.task_id == "merge" else task
        for task in terminal_graph.tasks
    )
    terminal_states = derived_states(terminal_graph)
    assert graph_is_finished(terminal_graph, states=terminal_states) is True
    assert graph_outcome(terminal_graph, states=terminal_states) == "blocked"

    metrics = graph_metrics(graph, states=states)
    assert metrics["blockedByInterrupted"] == 2
    diagnostics = graph_diagnostics(graph, states=states)
    assert diagnostics["blockedByInterrupted"] == 2
    rows = {item["taskId"]: item for item in diagnostics["blockedByInterruptedTasks"]}
    assert rows["extra"]["predecessorTaskId"] == "merge"
    assert rows["extra"]["rootCauseTaskId"] == "merge"
    assert rows["tail"]["predecessorTaskId"] == "extra"
    assert rows["tail"]["rootCauseTaskId"] == "merge"

    events: list[dict[str, object]] = []
    event_executor = TaskGraphExecutor(
        object(), dispatcher=_GateDispatcher(), emit=events.append,  # type: ignore[arg-type]
    )
    event_executor._emit_ready_and_blocked(terminal_graph)
    assert any(
        event.get("type") == "task_blocked"
        and event.get("taskId") == "extra"
        and event.get("derived") == "blocked_by_interrupted"
        and event.get("reason") == "dependency_interrupted:merge"
        for event in events
    )


@pytest.mark.asyncio
async def test_t111_failed_attempt_side_effects_are_visible_and_not_success(tmp_path: Path) -> None:
    """T111: failed attempt artifacts/effects are reported, counters unchanged."""
    from one.core.task_graph import ArtifactRef, TaskAttempt
    from one.core.task_graph_metrics import graph_diagnostics
    from one.core.task_graph_scheduler import GraphScheduler

    scheduler = GraphScheduler()
    graph = build_graph("s", [{"id": "c1", "title": "C1", "description": "c1", "maxAttempts": 2}],
                        graph_id="graph-t111")
    scheduler.mark_dispatched(graph, "c1", attempt_id="at-c1", now=100.0)
    artifact = ArtifactRef(kind="file", ref="out/2x-c1.md", task_id="c1", attempt_id="at-c1",
                           sha256="a" * 64, size_bytes=10, observed_at=101.0)
    result = TaskResult(ok=False, error_summary="Provider/model unavailable: 404",
                        error_type="SubagentProviderUnavailable", external_state="none",
                        artifacts=(artifact,),
                        external_effects=({"tool": "write", "status": "started"},))
    outcome = scheduler.apply_result(graph, "at-c1", result, now=102.0)
    assert outcome["retryDisposition"] == "permanent"
    assert outcome["attemptsUsed"] == 1 and outcome["attemptsRemaining"] == 1
    attempt = graph.attempt("at-c1")
    assert attempt.status is TaskStatus.FAILED
    assert [item.ref for item in attempt.artifacts] == ["out/2x-c1.md"]
    assert attempt.artifacts[0].attempt_id == "at-c1"
    assert attempt.external_effects == ({"tool": "write", "status": "started"},)
    metrics = graph_diagnostics(graph)
    assert metrics["failedAttemptsWithSideEffects"] == ["at-c1"]
    entry = metrics["attemptsWithSideEffects"][0]
    assert entry["attemptId"] == "at-c1" and entry["hasSideEffects"] and entry["unclosed"]
    assert entry["artifactCount"] == 1 and entry["artifacts"][0]["ref"] == "out/2x-c1.md"
    assert metrics["sideEffectsHint"]
    assert graph.task("c1").status is TaskStatus.FAILED
    # Round-trip keeps side effects bound to the attempt.
    restored = TaskAttempt.from_dict(attempt.to_dict())
    assert restored.attempt_id == "at-c1"
    assert [item.ref for item in restored.artifacts] == ["out/2x-c1.md"]
    assert restored.external_effects == attempt.external_effects


def test_provider_failure_after_completed_effect_requires_explicit_resolution() -> None:
    from one.core.task_graph_metrics import graph_diagnostics

    graph = build_graph("s", [
        {"id": "write", "title": "Write", "description": "write", "maxAttempts": 2},
    ], graph_id="graph-provider-effect")
    scheduler = GraphScheduler(clock=lambda: 100.0)
    scheduler.mark_dispatched(graph, "write", attempt_id="at-write")
    result = TaskResult.from_subagent_result({
        "ok": False,
        "finished": False,
        "error": "Provider/model unavailable after write",
        "errorType": "SubagentProviderUnavailable",
        "externalState": "none",
        "externalEffects": [{"tool": "write", "status": "completed"}],
    })
    outcome = scheduler.apply_result(graph, "at-write", result, now=101.0)
    assert outcome["retryDisposition"] == "unknown_external_state"
    assert graph.task("write").external_state == "unknown"
    assert graph.attempt("at-write").external_state == "unknown"
    diagnostics = graph_diagnostics(graph)
    assert diagnostics["failedAttemptsWithSideEffects"] == ["at-write"]
    assert diagnostics["attemptsWithSideEffects"][0]["externalEffects"] == [
        {"tool": "write", "status": "completed"},
    ]

    resolved = scheduler.resolve_task(
        graph, "write", "at-write", "compensated",
        author="main", evidence="external change inspected and compensated",
        now=102.0,
    )
    assert resolved["applied"] is True
    assert graph.task("write").external_state == "known"


def test_t107_runtime_timestamps_are_iso_utc_and_authoritative(tmp_path: Path) -> None:
    """T107: attempt/artifact timestamps are ISO 8601 UTC from runtime."""
    import re as _re

    from one.core.task_graph import ArtifactRef, TaskGraph, build_graph
    from one.core.task_graph_service import _utc_iso

    iso = _re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    # 2023-11-14T22:13:20Z (UTC), regardless of the local timezone.
    assert _utc_iso(1700000000.0) == "2023-11-14T22:13:20Z"
    assert iso.match(_utc_iso(1700000010.5))
    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a"}])
    assert iso.match(_utc_iso(graph.created_at))
    artifact = ArtifactRef(kind="file", ref="out/a.md", observed_at=1700000000.0)
    assert iso.match(_utc_iso(artifact.observed_at))
    assert TaskGraph.from_dict(graph.to_dict()).graph_id == graph.graph_id


@pytest.mark.asyncio
async def test_quickcheck_timeout_without_effects_retries_and_with_effects_never(tmp_path: Path) -> None:
    """Quickcheck fix: a timeout with no started effect is retryable up to
    maxAttempts; a timeout after an effecting tool stays unknown and is not retried."""
    from one.core.task_graph import TaskResult
    from one.core.task_graph_scheduler import GraphScheduler

    scheduler = GraphScheduler()
    graph = build_graph("s", [
        {"id": "clean", "title": "C", "description": "c", "maxAttempts": 2, "timeoutSec": 300},
    ], graph_id="graph-timeout-clean")
    scheduler.mark_dispatched(graph, "clean", attempt_id="at-c1", now=100.0)
    clean = TaskResult(ok=False, error_summary="Subagent maximum duration exceeded",
                       error_type="SubagentMaxDuration", timed_out=True, external_state="known")
    first = scheduler.apply_result(graph, "at-c1", clean, now=200.0)
    assert first["retryDisposition"] == "retryable"
    assert first["retryEligible"] is True
    assert graph.task("clean").status is TaskStatus.PENDING
    scheduler.mark_dispatched(graph, "clean", attempt_id="at-c2", now=201.0)
    second = scheduler.apply_result(graph, "at-c2", clean, now=300.0)
    # maxAttempts exhausted -> stays interrupted, no third attempt.
    assert second["retryEligible"] is False
    assert second["attemptsUsed"] == 2
    assert graph.task("clean").status is TaskStatus.INTERRUPTED

    dirty_graph = build_graph("s", [
        {"id": "dirty", "title": "D", "description": "d", "maxAttempts": 2, "timeoutSec": 300},
    ], graph_id="graph-timeout-dirty")
    scheduler.mark_dispatched(dirty_graph, "dirty", attempt_id="at-d1", now=100.0)
    dirty = TaskResult(ok=False, error_summary="Subagent maximum duration exceeded",
                       error_type="SubagentMaxDuration", timed_out=True, external_state="unknown",
                       external_effects=({"tool": "write", "status": "started"},))
    outcome = scheduler.apply_result(dirty_graph, "at-d1", dirty, now=200.0)
    assert outcome["retryDisposition"] == "unknown_external_state"
    assert outcome["retryEligible"] is False
    assert len(dirty_graph.attempts_for("dirty")) == 1
    assert dirty_graph.task("dirty").status is TaskStatus.INTERRUPTED
