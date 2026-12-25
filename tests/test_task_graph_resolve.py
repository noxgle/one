"""T113/D-001: durable task_graph_resolve for external_state=unknown attempts."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path

import pytest

from one.core.task_graph import (
    RESOLUTION_DECISIONS,
    TaskAttempt,
    TaskGraph,
    TaskNode,
    TaskResolution,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states


def _unknown_graph() -> TaskGraph:
    graph = build_graph("resolve-session", [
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


def test_t113_resolutions_round_trip_and_closed_set() -> None:
    graph = _unknown_graph()
    resolution = TaskResolution(
        resolution_id="res-1", graph_id=graph.graph_id, task_id="a",
        attempt_id="at-a1", decision="confirmed_no_effects", author="main",
        evidence="no external write observed", created_at=10.0,
    )
    restored = TaskGraph.from_dict({**graph.to_dict(), "resolutions": [resolution.to_dict()]})
    assert restored.resolutions == (resolution,)
    assert resolution.unblocks is True
    assert "still_unknown" in RESOLUTION_DECISIONS and "confirmed_no_effects" in RESOLUTION_DECISIONS
    with pytest.raises(ValueError, match="decision must be one of"):
        TaskResolution(resolution_id="r", graph_id="g", task_id="a", attempt_id="x",
                       decision="made_up")
    # all four decisions are representable
    for decision in sorted(RESOLUTION_DECISIONS):
        item = TaskResolution(resolution_id=f"r-{decision}", graph_id="g", task_id="a",
                              attempt_id="x", decision=decision)
        assert item.decision == decision


def test_t113_store_persists_resolutions(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "resolve.tasks")
    graph = _unknown_graph()
    store.save_graph(graph)
    scheduler = GraphScheduler(clock=lambda: 100.0)
    outcome = scheduler.resolve_task(graph, "a", "at-a1", "confirmed_no_effects",
                                     author="main", evidence="checked")
    assert outcome["applied"] is True and outcome["unblocks"] is True
    store.save_graph(graph)
    loaded = store.load_graph(graph.graph_id)
    assert loaded is not None
    assert len(loaded.resolutions) == 1
    res = loaded.resolutions[0]
    assert res.task_id == "a" and res.attempt_id == "at-a1"
    assert res.decision == "confirmed_no_effects" and res.author == "main"
    assert res.evidence == "checked"
    # unblocking resolution marks external state known; task stays failed
    # (no dispatch, no attempt consumed) until an explicit resume.
    assert loaded.task("a").external_state == "known"
    assert loaded.task("a").status is TaskStatus.FAILED
    assert len(loaded.attempts_for("a")) == 1


def test_t113_still_unknown_keeps_the_task_blocked(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "resolve.tasks")
    graph = _unknown_graph()
    store.save_graph(graph)
    scheduler = GraphScheduler(clock=lambda: 100.0)
    outcome = scheduler.resolve_task(graph, "a", "at-a1", "still_unknown")
    assert outcome["applied"] is True and outcome["unblocks"] is False
    assert graph.task("a").external_state == "unknown"
    # resume is still refused; no new attempt and no attempt budget consumed.
    refuse = scheduler.resume_task(graph, "a")
    assert refuse["applied"] is False and refuse["reason"] == "external_state_unknown"
    assert len(graph.attempts_for("a")) == 1
    # The downstream node remains blocked by the failure.
    states = derived_states(graph)
    assert states["a"]["derived"] == "failed"
    assert states["b"]["derived"] == "blocked_by_failure"


def test_t113_unblocking_resolution_allows_explicit_resume_only() -> None:
    graph = _unknown_graph()
    scheduler = GraphScheduler(clock=lambda: 100.0)
    before_attempts = len(graph.attempts)
    outcome = scheduler.resolve_task(graph, "a", "at-a1", "effects_verified",
                                     evidence="verified write")
    assert outcome["applied"] is True
    # No automatic dispatch, no automatic attempt.
    assert len(graph.attempts) == before_attempts
    # The separate explicit resume still works after the state became known.
    resumed = scheduler.resume_task(graph, "a", resume_id="res-2")
    assert resumed["applied"] is True
    assert graph.task("a").status is TaskStatus.PENDING


def test_t113_unknown_attempt_is_rejected() -> None:
    graph = _unknown_graph()
    scheduler = GraphScheduler(clock=lambda: 100.0)
    assert scheduler.resolve_task(graph, "a", "missing", "confirmed_no_effects")["reason"] == "unknown_attempt"
    with pytest.raises(ValueError, match="decision must be one of"):
        scheduler.resolve_task(graph, "a", "at-a1", "nope")


@pytest.mark.asyncio
async def test_t113_tool_is_main_agent_only_and_records_resolution(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "task_graph_resolve"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    assert created["ok"] is True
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

    bad_decision = await agent._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-1", "decision": "nope",
    })
    assert bad_decision["ok"] is False
    assert "decision must be one of" in bad_decision["error"]

    resolved = await agent._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-1",
        "decision": "confirmed_no_effects", "evidence": "no writes",
    })
    assert resolved["ok"] is True and resolved["applied"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": gid})
    assert status["page"]["resolutions"][0]["decision"] == "confirmed_no_effects"
    assert status["page"]["resolutions"][0]["attemptId"] == "at-1"

    # A subagent cannot call it: the tool is hidden from subagent tool lists.
    from one.core.agent_session import AgentSession

    child = AgentSession(
        SessionManager.in_memory(str(tmp_path)), agent.settings_manager,
        agent.model_registry, agent.resource_loader, agent.model, "medium",
        tools=["task_graph_resolve", "finish"],
    )
    child._is_subagent_session = True  # noqa: SLF001
    child._parent_session_ref = agent  # noqa: SLF001
    header = child.session_manager.get_header()
    header["subagentDepth"] = 1
    child.session_manager._rewrite()  # noqa: SLF001
    denied = await child._execute_tool_by_name("task_graph_resolve", {
        "graphId": gid, "taskId": "a", "attemptId": "at-1", "decision": "confirmed_no_effects",
    })
    assert denied["ok"] is False and denied["errorType"] == "TaskGraphPermissionDenied"
