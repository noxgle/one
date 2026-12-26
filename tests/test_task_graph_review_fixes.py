"""Regression tests for PR #78 review fixes (T119/T113/T121/T116/T108)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from one.core.task_graph import (
    TaskAttempt,
    TaskGraph,
    TaskNode,
    TaskResult,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_metrics import graph_diagnostics
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states
from one.core.task_graph_worktree import (
    WorktreeError,
    create_graph_worktree,
    default_worktree_path,
    dirty_entries,
    remove_graph_worktree,
)


# ── helpers ─────────────────────────────────────────────────────────────────
def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert result.returncode == 0, (args, result.stderr)
    return result.stdout.strip()


def _init_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "ONE Test")
    (path / "README.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "README.txt")
    _git(path, "commit", "-q", "-m", "base")
    return _git(path, "rev-parse", "HEAD")


# ── T119: worktree safety ───────────────────────────────────────────────────
def test_t119_default_worktree_path_is_outside_tree_and_git_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    path = Path(default_worktree_path(str(repo), "graph-1")).resolve()
    assert path.is_absolute()
    for protected in (repo.resolve(), (repo / ".git").resolve()):
        with pytest.raises(ValueError):
            path.relative_to(protected)
    # Deterministic for the same graph id.
    assert default_worktree_path(str(repo), "graph-1") == str(path)


def test_t119_default_worktree_path_for_linked_worktree_is_outside_both(tmp_path: Path) -> None:
    main = tmp_path / "main"
    _init_repo(main)
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "--detach", str(linked), "HEAD")
    path = Path(default_worktree_path(str(linked), "graph-linked")).resolve()
    for protected in (
        main.resolve(), linked.resolve(),
        (main / ".git").resolve(), (linked / ".git").resolve(),
    ):
        with pytest.raises(ValueError):
            path.relative_to(protected)
    # A worktree created from the linked checkout also lives outside both trees.
    info = create_graph_worktree(str(linked), "graph-linked")
    assert info["worktreePath"] == str(path)
    assert Path(info["worktreePath"]).is_dir()
    for protected in (main.resolve(), linked.resolve(), (main / ".git").resolve()):
        with pytest.raises(ValueError):
            Path(info["worktreePath"]).resolve().relative_to(protected)


def test_t119_existing_paths_are_reported_not_overwritten(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    path = Path(default_worktree_path(str(repo), "graph-exists"))
    # Non-empty directory: refuse, keep contents.
    path.mkdir(parents=True)
    (path / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(WorktreeError, match="already exists"):
        create_graph_worktree(str(repo), "graph-exists")
    assert (path / "keep.txt").read_text(encoding="utf-8") == "keep"
    (path / "keep.txt").unlink()
    path.rmdir()
    # Existing worktree path already registered by git: refuse a second graph.
    first = create_graph_worktree(str(repo), "graph-first")
    with pytest.raises(WorktreeError, match="already exists"):
        create_graph_worktree(str(repo), "graph-first")
    assert Path(first["worktreePath"]).is_dir()
    # Empty dir (not registered) is reusable.
    empty = Path(default_worktree_path(str(repo), "graph-empty"))
    empty.mkdir(parents=True)
    assert create_graph_worktree(str(repo), "graph-empty")["worktreePath"] == str(empty)


def test_t119_git_status_failure_aborts_instead_of_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    import one.core.task_graph_worktree as wt

    real_git = wt._git

    def failing_status(cwd: str, *args: str):
        if "status" in args:
            return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: status broken")
        return real_git(cwd, *args)

    monkeypatch.setattr(wt, "_git", failing_status)
    with pytest.raises(WorktreeError, match="git status failed"):
        dirty_entries(str(repo))
    with pytest.raises(WorktreeError, match="git status failed"):
        create_graph_worktree(str(repo), "graph-status")
    assert not Path(default_worktree_path(str(repo), "graph-status")).exists()


def test_t119_dirty_tree_aborts_without_touching_changes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "dirty.txt").write_text("leftover\n", encoding="utf-8")
    (repo / "README.txt").write_text("modified\n", encoding="utf-8")
    before = _git(repo, "status", "--porcelain")
    with pytest.raises(WorktreeError, match="dirty"):
        create_graph_worktree(str(repo), "graph-dirty")
    # Nothing stashed/reset/cleaned/copied; changes remain exactly as they were.
    assert _git(repo, "status", "--porcelain") == before
    assert (repo / "dirty.txt").read_text(encoding="utf-8") == "leftover\n"
    assert (repo / "README.txt").read_text(encoding="utf-8") == "modified\n"
    assert _git(repo, "stash", "list") == ""
    assert not Path(default_worktree_path(str(repo), "graph-dirty")).exists()


@pytest.mark.asyncio
async def test_t119_validation_failure_leaves_no_worktree(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph
    from tests.test_subagents import _mk_agent

    repo = tmp_path / "repo"
    _init_repo(repo)
    agent = _mk_agent(repo, tools=["task_graph_create", "finish"])
    agent.session_manager = SessionManager.create(str(repo), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    worktree_before = Path(default_worktree_path(str(repo), "graph-invalid"))
    with pytest.raises(ValueError, match="non-empty description"):
        create_task_graph(agent, [{"id": "a", "title": "A", "description": "  "}],
                          execute=False, graph_id="graph-invalid", worktree=True)
    assert not worktree_before.exists()
    with pytest.raises(ValueError, match="Unknown tools"):
        create_task_graph(agent, [{"id": "a", "title": "A", "description": "a",
                                   "tools": ["nope"]}],
                          execute=False, graph_id="graph-invalid", worktree=True)
    assert not worktree_before.exists()
    # No graph persisted either.
    assert agent.session_manager.task_graph_store().list_graphs() == []


@pytest.mark.asyncio
async def test_t119_save_failure_cleans_up_only_created_worktree(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import create_task_graph
    from tests.test_subagents import _mk_agent

    repo = tmp_path / "repo"
    _init_repo(repo)
    agent = _mk_agent(repo, tools=["task_graph_create", "finish"])
    agent.session_manager = SessionManager.create(str(repo), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    # An unrelated existing worktree must survive the cleanup.
    other = create_graph_worktree(str(repo), "graph-other")
    target = Path(default_worktree_path(str(repo), "graph-savefail"))

    original_save = TaskGraphStore.save_graph

    def failing_save(_self, _graph):  # noqa: ANN001
        raise RuntimeError("disk full")

    TaskGraphStore.save_graph = failing_save  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError, match="disk full"):
            create_task_graph(agent, [{"id": "a", "title": "A", "description": "a"}],
                              execute=False, graph_id="graph-savefail", worktree=True)
    finally:
        TaskGraphStore.save_graph = original_save  # type: ignore[method-assign]
    # Only the directory created by this operation was removed.
    assert not target.exists()
    assert Path(other["worktreePath"]).is_dir()
    assert (repo / "README.txt").read_text(encoding="utf-8") == "base\n"


def test_t119_remove_refuses_protected_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    with pytest.raises(WorktreeError, match="protected"):
        remove_graph_worktree(str(repo), str(repo))
    with pytest.raises(WorktreeError, match="protected"):
        remove_graph_worktree(str(repo), str(repo / ".git"))
    info = create_graph_worktree(str(repo), "graph-rm")
    assert remove_graph_worktree(str(repo), info["worktreePath"]) is True
    assert not Path(info["worktreePath"]).exists()


# ── T113: resolution semantics ─────────────────────────────────────────────
def _unknown_resolution_graph() -> TaskGraph:
    graph = build_graph("s", [
        {"id": "a", "title": "A", "description": "a", "maxAttempts": 2},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
    ])
    graph.tasks = tuple(
        TaskNode.from_dict({
            **t.to_dict(),
            "status": "failed" if t.task_id == "a" else "pending",
            "externalState": "unknown" if t.task_id == "a" else "none",
        })
        for t in graph.tasks
    )
    graph.attempts = (
        TaskAttempt("at-a1", "a", 1, status=TaskStatus.FAILED,
                    error_type="IncompleteExecution", external_state="unknown",
                    retry_disposition="unknown_external_state"),
    )
    return graph


def test_t113_effects_verified_closes_task_and_never_retries() -> None:
    graph = _unknown_resolution_graph()
    scheduler = GraphScheduler(clock=lambda: 100.0)
    outcome = scheduler.resolve_task(
        graph, "a", "at-a1", "effects_verified", evidence="verified out/a.txt sha256=abc",
    )
    assert outcome["applied"] is True
    assert outcome["closedTask"] is True and outcome["resumable"] is False
    # Closed as verified success without any dispatch or new attempt.
    assert graph.task("a").status is TaskStatus.COMPLETED
    assert graph.task("a").external_state == "known"
    assert "verified by task_graph_resolve" in graph.task("a").result_summary
    assert len(graph.attempts_for("a")) == 1
    assert graph.latest_attempt_for("a").attempt_id == "at-a1"
    # Resume is refused: verified effects must not be re-executed.
    refused = scheduler.resume_task(graph, "a", resume_id="r-1")
    assert refused["applied"] is False and refused["reason"] == "effects_verified_closed"
    assert graph.task("a").status is TaskStatus.COMPLETED
    assert len(graph.attempts_for("a")) == 1
    # The downstream node becomes ready (predecessor completed), not blocked.
    assert derived_states(graph)["b"]["derived"] == "ready"


def test_t113_confirmed_no_effects_allows_explicit_resume_without_auto_dispatch() -> None:
    graph = _unknown_resolution_graph()
    scheduler = GraphScheduler(clock=lambda: 100.0)
    before = len(graph.attempts)
    outcome = scheduler.resolve_task(graph, "a", "at-a1", "confirmed_no_effects")
    assert outcome["applied"] is True
    assert outcome["resumable"] is True and outcome["closedTask"] is False
    assert len(graph.attempts) == before
    # Still failed until an explicit resume.
    assert graph.task("a").status is TaskStatus.FAILED
    resumed = scheduler.resume_task(graph, "a", resume_id="r-2")
    assert resumed["applied"] is True
    assert graph.task("a").status is TaskStatus.PENDING
    # Resume itself does not create an attempt; only dispatch does.
    assert len(graph.attempts) == before


def test_t113_compensated_requires_evidence_and_then_allows_resume() -> None:
    graph = _unknown_resolution_graph()
    scheduler = GraphScheduler(clock=lambda: 100.0)
    with pytest.raises(ValueError, match="evidence is required"):
        scheduler.resolve_task(graph, "a", "at-a1", "compensated")
    with pytest.raises(ValueError, match="evidence is required"):
        scheduler.resolve_task(graph, "a", "at-a1", "compensated", evidence="   ")
    assert graph.resolutions == ()
    assert graph.task("a").external_state == "unknown"
    # Compensation evidence stored -> later explicit resume is allowed.
    outcome = scheduler.resolve_task(
        graph, "a", "at-a1", "compensated", evidence="removed partial out/a.txt",
    )
    assert outcome["applied"] is True and outcome["resumable"] is True
    assert graph.resolutions[-1].evidence == "removed partial out/a.txt"
    assert graph.task("a").status is TaskStatus.FAILED
    resumed = scheduler.resume_task(graph, "a", resume_id="r-3")
    assert resumed["applied"] is True and graph.task("a").status is TaskStatus.PENDING


def test_t113_effects_verified_and_compensated_require_evidence_in_model() -> None:
    from one.core.task_graph import TaskResolution

    for decision in ("effects_verified", "compensated"):
        with pytest.raises(ValueError, match="evidence is required"):
            TaskResolution(resolution_id="r", graph_id="g", task_id="a",
                           attempt_id="x", decision=decision, evidence="")


def test_t113_still_unknown_blocks_and_no_variant_dispatches() -> None:
    for decision, evidence in (
        ("still_unknown", ""),
        ("confirmed_no_effects", ""),
        ("compensated", "removed partial output"),
        ("effects_verified", "verified output"),
    ):
        graph = _unknown_resolution_graph()
        scheduler = GraphScheduler(clock=lambda: 100.0)
        before = len(graph.attempts)
        outcome = scheduler.resolve_task(graph, "a", "at-a1", decision, evidence=evidence)
        assert outcome["applied"] is True
        # No variant ever creates an attempt or a pending/resumable state.
        assert len(graph.attempts) == before
        assert graph.task("a").status is not TaskStatus.PENDING
        if decision == "still_unknown":
            assert graph.task("a").external_state == "unknown"
            assert scheduler.resume_task(graph, "a")["applied"] is False
            assert derived_states(graph)["b"]["derived"] == "blocked_by_failure"
        elif decision == "effects_verified":
            assert scheduler.resume_task(graph, "a")["reason"] == "effects_verified_closed"


@pytest.mark.asyncio
async def test_t113_tool_requires_evidence_for_effects_verified(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status",
                                       "task_graph_resolve", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    gid = created["graphId"]
    store = agent.session_manager.task_graph_store()
    graph = store.load_graph(gid)
    graph = TaskGraph.from_dict({
        **graph.to_dict(),
        "tasks": [TaskNode.from_dict({**graph.task("a").to_dict(), "status": "failed",
                                      "externalState": "unknown"}).to_dict()],
        "attempts": [TaskAttempt("at-1", "a", 1, status=TaskStatus.FAILED,
                                 external_state="unknown").to_dict()],
    })
    store.save_graph(graph)
    missing = await agent._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-1", "decision": "effects_verified",
    })
    assert missing["ok"] is False and "evidence is required" in missing["error"]
    closed = await agent._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-1", "decision": "effects_verified",
        "evidence": "verified out/a.txt",
    })
    assert closed["ok"] is True and closed["closedTask"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": gid})
    row = status["page"]["tasks"][0]
    assert row["status"] == "completed"
    assert len(row["attempts"]) == 1


# ── T121: one session-wide admission for spawn_subagent + DAG graphs ───────
@pytest.mark.asyncio
async def test_t121_mixed_spawn_and_two_graphs_respect_global_limit(tmp_path: Path) -> None:
    """Global limit 4: 1 direct spawn + 2 DAG graphs never exceed 4 active;
    the fifth child waits for a free slot without failing or consuming budget."""
    from one.core.session_manager import SessionManager
    from one.core.task_dispatcher import TaskDispatcher, session_admission
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"], settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 4, "maxDepth": 3},
    })
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    admission = session_admission(agent)
    peak = {"value": 0}
    started_children: list[str] = []

    async def fake_run_subagent(task: str, *args, **kwargs) -> dict:  # noqa: ANN001, ANN002, ANN003
        started_children.append(task)
        peak["value"] = max(peak["value"], admission.active_count())
        await asyncio.sleep(0.05)
        return {"ok": True, "finished": True, "goalSuccess": True, "summary": task}

    agent._run_subagent = fake_run_subagent  # type: ignore[method-assign]
    spawn_task = asyncio.create_task(agent._spawn_subagent({"task": "direct spawn"}))
    await asyncio.sleep(0.005)
    assert admission.active_count() == 1

    dispatchers = []
    for index in range(2):
        dispatcher = TaskDispatcher(agent)

        async def execute_task(task, _index=index, **kwargs):  # noqa: ANN001, ANN003
            started_children.append(f"graph{_index}:{task.task_id}")
            peak["value"] = max(peak["value"], admission.active_count())
            await asyncio.sleep(0.05)
            return TaskResult(ok=True, summary=f"{task.task_id} done")

        dispatcher.execute_task = execute_task  # type: ignore[method-assign]
        dispatchers.append(dispatcher)

    graphs = [
        build_graph("s", [{"id": f"a{i}", "title": f"A{i}", "description": "x", "maxAttempts": 1}
                          for i in range(3)], graph_id="graph-mixed-a", max_concurrent=2),
        build_graph("s", [{"id": f"b{i}", "title": f"B{i}", "description": "x", "maxAttempts": 1}
                          for i in range(3)], graph_id="graph-mixed-b", max_concurrent=3),
    ]
    from one.core.task_graph_executor import TaskGraphExecutor

    executors = [TaskGraphExecutor(agent, dispatcher=d, store=None) for d in dispatchers]
    runs = [asyncio.create_task(executors[i].run_graph(graphs[i])) for i in range(2)]
    await asyncio.gather(spawn_task, *runs, return_exceptions=True)

    assert peak["value"] <= 4, peak
    # Every child actually ran (the 5th waited, it did not fail).
    assert started_children.count("direct spawn") == 1
    for graph in graphs:
        for task in graph.tasks:
            assert task.status is TaskStatus.COMPLETED, (graph.graph_id, task.task_id, task.status)
            assert task.error_summary == ""
    assert admission.active_count() == 0
    # No retry budget was consumed by waiting: one attempt per DAG task.
    for graph in graphs:
        for task in graph.tasks:
            assert len(graph.attempts_for(task.task_id)) == 1


@pytest.mark.asyncio
async def test_t121_slot_released_on_cancel_exception_timeout_and_refusal(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from one.core.task_dispatcher import session_admission
    from one.core.task_graph_executor import TaskGraphExecutor
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 2},
    }, tools=["finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    admission = session_admission(agent)

    # 1) cancellation
    started = asyncio.Event()

    class _CancelDispatcher:
        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 2

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            started.set()
            await asyncio.sleep(60)
            return TaskResult(ok=True)

    graph = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 2}],
                        graph_id="graph-cancel")
    run = asyncio.create_task(TaskGraphExecutor(agent, dispatcher=_CancelDispatcher()).run_graph(graph))
    await asyncio.wait_for(started.wait(), 2)
    assert admission.active_count() == 1
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert admission.active_count() == 0

    # 2) exception inside execute_task
    class _ExplodingDispatcher(_CancelDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            raise RuntimeError("boom")

    graph2 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 1}],
                         graph_id="graph-explode")
    await TaskGraphExecutor(agent, dispatcher=_ExplodingDispatcher()).run_graph(graph2)
    assert admission.active_count() == 0
    assert graph2.task("a").external_state == "unknown"

    # 3) graph deadline (timeout)
    class _SlowDispatcher(_CancelDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            await asyncio.sleep(60)
            return TaskResult(ok=True)

    graph3 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 1}],
                         graph_id="graph-timeout")
    await asyncio.wait_for(
        TaskGraphExecutor(agent, dispatcher=_SlowDispatcher()).run_graph(graph3, timeout=0.05), 3,
    )
    assert admission.active_count() == 0

    # 4) admission refusal (RunCapacityExceeded): slot released, task stays
    # pending, no retry budget consumed, and the next dispatch succeeds.
    calls = {"n": 0}

    class _RefusingThenOkDispatcher(_CancelDispatcher):
        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            calls["n"] += 1
            if calls["n"] == 1:
                return TaskResult(ok=False, error_summary="full", error_type="RunCapacityExceeded",
                                  external_state="none")
            return TaskResult(ok=True, summary="ok")

    graph4 = build_graph("s", [{"id": "a", "title": "A", "description": "a", "maxAttempts": 1}],
                         graph_id="graph-refuse")
    outcome4 = await asyncio.wait_for(
        TaskGraphExecutor(agent, dispatcher=_RefusingThenOkDispatcher()).run_graph(graph4), 5,
    )
    assert outcome4["finished"] is True and calls["n"] == 2
    assert graph4.task("a").status is TaskStatus.COMPLETED
    attempts4 = graph4.attempts_for("a")
    assert [a.error_type for a in attempts4] == ["RunCapacityExceeded", None]
    assert len(attempts4) == 2  # refusal did not consume maxAttempts=1
    assert admission.active_count() == 0


# ── T116/T108: effect evidence across timeout phases and graph deadline ────
def _timeout_graph(max_attempts: int = 2) -> TaskGraph:
    return build_graph("s", [
        {"id": "a", "title": "A", "description": "a", "maxAttempts": max_attempts, "timeoutSec": 300},
    ], graph_id="graph-timeout-phases")


@pytest.mark.parametrize(("effects", "expected_state", "expected_disposition", "retried"), [
    # Timeout BEFORE any effecting tool started (explicit empty evidence).
    ([], "known", "retryable", True),
    # Timeout DURING an effecting tool (started record, no completion).
    ([{"tool": "write", "status": "started"}], "unknown", "unknown_external_state", False),
    # Timeout AFTER the effecting tool finished (completed record).
    ([{"tool": "write", "status": "completed"}], "unknown", "unknown_external_state", False),
])
def test_t116_timeout_evidence_phases(
    effects: list[dict[str, str]], expected_state: str,
    expected_disposition: str, retried: bool,
) -> None:
    graph = _timeout_graph()
    scheduler = GraphScheduler()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-1", now=100.0)
    result = TaskResult.from_subagent_result({
        "ok": False, "finished": False, "error": "Subagent maximum duration exceeded",
        "errorType": "SubagentMaxDuration", "timedOut": True, "externalState": "unknown",
        "externalEffects": effects,
    })
    assert result.external_state == expected_state
    outcome = scheduler.apply_result(graph, "at-1", result, now=200.0)
    assert outcome["retryDisposition"] == expected_disposition
    assert outcome["retryEligible"] is retried
    if retried:
        # Retryable: task back to pending, attempt interrupted, budget consumed.
        assert graph.task("a").status is TaskStatus.PENDING
        assert outcome["attemptsUsed"] == 1
        scheduler.mark_dispatched(graph, "a", attempt_id="at-2", now=201.0)
        second = scheduler.apply_result(graph, "at-2", result, now=300.0)
        assert second["retryEligible"] is False
        assert second["attemptsUsed"] == 2
        assert graph.task("a").status is TaskStatus.INTERRUPTED
    else:
        assert graph.task("a").status is TaskStatus.INTERRUPTED
        assert len(graph.attempts_for("a")) == 1


def test_t116_missing_evidence_is_never_retryable() -> None:
    # Payload without externalEffects: missing evidence -> unknown, never retried.
    result = TaskResult.from_subagent_result({
        "ok": False, "finished": False, "error": "empty", "errorType": "IncompleteExecution",
    })
    assert result.external_state == "unknown"
    scheduler = GraphScheduler()
    graph = _timeout_graph()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-1", now=100.0)
    outcome = scheduler.apply_result(graph, "at-1", result, now=200.0)
    assert outcome["retryDisposition"] == "unknown_external_state"
    assert outcome["retryEligible"] is False
    # Same for a timeout without the evidence key.
    timeout_result = TaskResult.from_subagent_result({
        "ok": False, "finished": False, "error": "Subagent maximum duration exceeded",
        "errorType": "SubagentMaxDuration", "timedOut": True, "externalState": "unknown",
    })
    assert timeout_result.external_state == "unknown"
    graph2 = _timeout_graph()
    scheduler.mark_dispatched(graph2, "a", attempt_id="at-1", now=100.0)
    outcome2 = scheduler.apply_result(graph2, "at-1", timeout_result, now=200.0)
    assert outcome2["retryDisposition"] == "unknown_external_state"
    assert outcome2["retryEligible"] is False


@pytest.mark.asyncio
async def test_t108_graph_deadline_preserves_per_attempt_effect_state(tmp_path: Path) -> None:
    """Graph timeout keeps the real effect state of each attempt's result."""
    from one.core.task_graph_executor import TaskGraphExecutor
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["finish"])

    def _build() -> TaskGraph:
        return build_graph("s", [
            {"id": "clean", "title": "Clean", "description": "c", "maxAttempts": 2},
            {"id": "dirty", "title": "Dirty", "description": "d", "maxAttempts": 2},
        ], graph_id="graph-deadline-phases")

    class _Dispatcher:
        def dispatch_paused_reason(self):  # noqa: ANN201
            return None

        def capacity_limit(self) -> int:
            return 4

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            await asyncio.sleep(60)
            return TaskResult(ok=True)

    for clean_state, expected_clean, retryable in (
        ("known", "known", "retryable"),
        ("unknown", "unknown", "unknown_external_state"),
    ):
        graph = _build()
        executor = TaskGraphExecutor(agent, dispatcher=_Dispatcher())
        took = asyncio.Event()

        async def fake_cancel(g, active, registry, _clean_state=clean_state):  # noqa: ANN001
            await asyncio.sleep(0.02)
            took.set()
            return {
                "clean": TaskResult(
                    ok=False, cancelled=True, error_summary="Task cancelled",
                    error_type="CancelledError", external_state=_clean_state,
                    external_effects=() if _clean_state == "known"
                    else ({"tool": "write", "status": "started"},),
                ),
                "dirty": TaskResult(
                    ok=False, cancelled=True, error_summary="Task cancelled",
                    error_type="CancelledError", external_state="unknown",
                    external_effects=({"tool": "write", "status": "started"},),
                ),
            }

        executor._cancel_active_with_results = fake_cancel  # type: ignore[method-assign]
        outcome = await asyncio.wait_for(executor.run_graph(graph, timeout=0.05), 5)
        assert took.is_set()
        assert outcome["finished"] is True
        clean_attempt = graph.latest_attempt_for("clean")
        dirty_attempt = graph.latest_attempt_for("dirty")
        assert clean_attempt is not None and dirty_attempt is not None
        assert clean_attempt.external_state == expected_clean
        assert clean_attempt.retry_disposition == retryable
        assert dirty_attempt.external_state == "unknown"
        assert dirty_attempt.retry_disposition == "unknown_external_state"
        assert dirty_attempt.external_effects == ({"tool": "write", "status": "started"},)
        # The graph run stops at the deadline: a retryable (known-clean)
        # attempt returns to pending and is then cancelled, while an unknown
        # attempt is interrupted for operator resolution.  Either way each
        # attempt keeps its real retry/effect evidence.
        expected_status = TaskStatus.CANCELLED if expected_clean == "known" else TaskStatus.INTERRUPTED
        assert graph.task("clean").status is expected_status
        assert graph.task("clean").external_state == expected_clean
        assert graph.task("dirty").status is TaskStatus.INTERRUPTED
        assert graph.task("dirty").external_state == "unknown"
        metrics = graph_diagnostics(graph)["attemptsWithSideEffects"]
        assert any(item["taskId"] == "dirty" for item in metrics)
        if expected_clean == "unknown":
            assert any(item["taskId"] == "clean" for item in metrics)
        else:
            assert not any(item["taskId"] == "clean" for item in metrics)


def test_t116_effecting_tool_record_status_round_trip() -> None:
    graph = _timeout_graph()
    scheduler = GraphScheduler()
    scheduler.mark_dispatched(graph, "a", attempt_id="at-1", now=100.0)
    result = TaskResult.from_subagent_result({
        "ok": False, "finished": False, "error": "boom", "errorType": "IncompleteExecution",
        "externalEffects": [{"tool": "write", "status": "completed"}],
    })
    scheduler.apply_result(graph, "at-1", result, now=200.0)
    attempt = graph.latest_attempt_for("a")
    assert attempt is not None
    assert attempt.external_effects == ({"tool": "write", "status": "completed"},)
