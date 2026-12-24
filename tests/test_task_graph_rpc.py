"""RPC and runtime facade contracts for Task DAG snapshots and run_history_page."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from one.core.task_graph import TaskStatus
from one.core.task_graph_service import create_task_graph, load_task_graph
from tests.test_rpc_mode import _mk_session, _resp, _run_rpc


def _persistent_session(tmp_path: Path):
    from one.core.session_manager import SessionManager

    session = _mk_session(tmp_path)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    manager.append_message({"role": "user", "content": "hello"})
    manager.ensure_run_session()
    session.session_manager = manager
    return session


@pytest.mark.asyncio
async def test_rpc_run_history_page_reads_specific_run(tmp_path: Path, monkeypatch, capsys) -> None:
    from one.core.run_context import RunContext, RunLimits
    from one.core.run_history import RunHistory
    session = _persistent_session(tmp_path)
    manager = session.session_manager
    history = RunHistory(manager.session_file, manager.session_id)
    first = RunContext(session.session_id, RunLimits())
    first.start(first.root_id)
    first.finalize(first.root_id, __import__("one.core.run_context", fromlist=["NodeState"]).NodeState.COMPLETED)
    history.append(first.history_snapshot())
    second = RunContext(session.session_id, RunLimits())
    history.append(second.history_snapshot())
    session._run_context = second
    commands = [
        {"type": "run_history_page", "id": "h1", "runId": first.run_id, "limit": 1},
        {"type": "run_history_page", "id": "h2", "runId": "missing"},
        {"type": "run_history_page", "id": "h3", "runId": first.run_id, "limit": True},
        {"type": "get_protocol_info", "id": "p1"},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    page = _resp(responses, "run_history_page", "h1")["data"]
    assert page["available"] is True
    assert page["runId"] == first.run_id
    assert page["runId"] != second.run_id
    assert len(page["nodes"]) == 1
    assert page["totalNodes"] == 1
    assert _resp(responses, "run_history_page", "h2")["data"] == {"available": False}
    assert _resp(responses, "run_history_page", "h3")["success"] is False
    capabilities = _resp(responses, "get_protocol_info", "p1")["data"]["capabilities"]
    for name in ("run_history_page", "get_task_graph", "get_task_graph_page", "cancel_task"):
        assert name in capabilities


@pytest.mark.asyncio
async def test_rpc_graph_commands_snapshot_cancel_and_errors(tmp_path: Path, monkeypatch, capsys) -> None:
    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [
        {"id": "a", "title": "Alpha", "description": "a"},
        {"id": "b", "title": "Beta", "description": "b", "dependsOn": ["a"]},
    ], title="Plan")
    commands = [
        {"type": "get_task_graph", "id": "g1"},
        {"type": "get_task_graph", "id": "g2", "graphId": graph.graph_id},
        {"type": "get_task_graph", "id": "g3", "graphId": "missing"},
        {"type": "get_task_graph_page", "id": "p1", "graphId": graph.graph_id, "offset": 0, "limit": 1},
        {"type": "get_task_graph_page", "id": "p2", "graphId": graph.graph_id, "limit": 1, "revision": 999},
        {"type": "get_task_graph_page", "id": "p3", "graphId": graph.graph_id, "offset": True},
        {"type": "cancel_task", "id": "c1", "graphId": graph.graph_id, "taskId": "b"},
        {"type": "cancel_task", "id": "c2", "graphId": graph.graph_id, "taskId": "missing"},
        {"type": "cancel_task", "id": "c3", "graphId": "missing", "taskId": "a"},
        {"type": "cancel_task", "id": "c4", "graphId": graph.graph_id},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    summary = _resp(responses, "get_task_graph", "g1")["data"]
    assert summary["available"] is True and summary["graphId"] == graph.graph_id
    assert summary["taskCount"] == 2
    assert _resp(responses, "get_task_graph", "g3")["data"] == {"available": False}
    page1 = _resp(responses, "get_task_graph_page", "p1")["data"]
    assert len(page1["tasks"]) == 1
    assert page1["tasks"][0]["taskId"] == "a"
    assert page1["nextOffset"] == 1
    assert page1["states"]["b"]["derived"] == "blocked"
    stale = _resp(responses, "get_task_graph_page", "p2")["data"]
    assert stale["stale"] is True and stale["tasks"] == []
    assert _resp(responses, "get_task_graph_page", "p3")["success"] is False
    accepted = _resp(responses, "cancel_task", "c1")["data"]
    assert accepted["accepted"] is True
    assert load_task_graph(session, graph.graph_id).task("b").status is TaskStatus.CANCELLED
    assert _resp(responses, "cancel_task", "c2")["success"] is False
    assert _resp(responses, "cancel_task", "c3")["success"] is False
    assert _resp(responses, "cancel_task", "c4")["success"] is False


@pytest.mark.asyncio
async def test_rpc_existing_run_tree_and_cancel_commands_unchanged(tmp_path: Path, monkeypatch, capsys) -> None:
    from one.core.run_context import RunContext, RunLimits

    session = _mk_session(tmp_path)
    context = RunContext(session.session_id, RunLimits())
    session._run_context = context
    commands = [
        {"type": "run_tree_page", "id": "t1"},
        {"type": "cancel_run", "id": "r1", "runId": context.run_id},
        {"type": "cancel_run_subtree", "id": "r2", "runId": context.run_id, "nodeId": context.root_id},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    assert _resp(responses, "run_tree_page", "t1")["data"]["available"] is True
    assert _resp(responses, "cancel_run", "r1")["data"]["accepted"] is True
    assert _resp(responses, "cancel_run_subtree", "r2")["data"]["accepted"] is True


@pytest.mark.asyncio
async def test_tui_runtime_host_task_graph_snapshot_dto_and_stale_revision(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from one.core.tui_runtime_host import TuiRuntimeHost

    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [{"id": "a", "title": "Alpha", "description": "a"}])
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    reply = await host.dispatch("task_graph_snapshot", {
        "epoch": host._epoch, "graph_id": graph.graph_id, "offset": 0, "limit": 10, "revision": None,
    })
    assert reply["epoch"] == host._epoch
    assert reply["available"] is True
    assert reply["revision"] == graph.revision
    assert reply["tasks"][0]["taskId"] == "a"
    # A stale revision is detected instead of silently returning mixed pages.
    stale = await host.dispatch("task_graph_snapshot", {
        "epoch": host._epoch, "graph_id": graph.graph_id, "offset": 0, "limit": 10, "revision": 0,
    })
    assert stale["stale"] is True and stale["tasks"] == []
    with pytest.raises(ValueError, match="Session changed"):
        await host.dispatch("task_graph_snapshot", {
            "epoch": host._epoch + 1, "graph_id": graph.graph_id, "offset": 0, "limit": 10, "revision": None,
        })


@pytest.mark.asyncio
async def test_facade_task_graph_snapshot_is_detached_dto(tmp_path: Path) -> None:
    from one.core.agent_runtime_facade import AgentRuntimeFacade
    from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
    from one.core.tui_runtime_host import TUI_COMMANDS, TuiRuntimeHost

    calls: list[str] = []

    async def factory(spec: RuntimeBootstrapSpec) -> Any:
        calls.append(spec.cwd)
        session = _persistent_session(tmp_path)
        create_task_graph(session, [{"id": "a", "title": "Alpha", "description": "a"}])
        return TuiRuntimeHost(SimpleNamespace(session=session, dispose=session.dispose), None)

    facade = AgentRuntimeFacade(
        RuntimeBootstrapSpec(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent")),
        factory, command_allowlist=TUI_COMMANDS,
    )
    await facade.start()
    try:
        reply = await facade.task_graph_snapshot(0, None, 0, 10, None)
        result = reply["result"]
        assert isinstance(result, dict)
        assert result["available"] is True
        task = result["tasks"][0]
        assert task["taskId"] == "a"
        task["title"] = "mutated"
        fresh = await facade.task_graph_snapshot(0, None, 0, 10, None)
        assert fresh["result"]["tasks"][0]["title"] == "Alpha"
    finally:
        await facade.close()
        assert facade.finalize()
    assert calls


@pytest.mark.asyncio
async def test_tui_runtime_host_pending_parent_inputs_dto_and_policy_shape(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from one.core.parent_input import ParentInputRequest
    from one.core.tui_runtime_host import TuiRuntimeHost

    session = _persistent_session(tmp_path)
    session._parent_inputs["req-tui"] = ParentInputRequest(  # noqa: SLF001
        request_id="req-tui", question="TUI question", task_id="t1", attempt_id="at-1",
        recommendation="safe", alternatives=["safe", "other"], created_at=1.0,
    )
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    reply = await host.dispatch("pending_parent_inputs", {"epoch": host._epoch})
    assert reply["available"] is True and reply["epoch"] == host._epoch
    assert len(reply["requests"]) == 1 and reply["requests"][0]["requestId"] == "req-tui"
    assert reply["requests"][0]["attemptId"] == "at-1"
    # Only the detached DTO is returned (never live session or runtime state).
    assert "sourceSessionId" in reply["requests"][0]
    with pytest.raises(ValueError, match="Session changed"):
        await host.dispatch("pending_parent_inputs", {"epoch": host._epoch + 1})
    sidebar = host.status_snapshot()["sidebar"]
    assert sidebar["subagentsPolicy"]["enabled"] is True
    assert sidebar["pendingParentInputs"] == 1
    # T038 diagnostics: age of the oldest pending request is exposed, bounded.
    assert isinstance(sidebar["pendingParentInputsWaitSeconds"], float)
    assert sidebar["pendingParentInputsWaitSeconds"] > 0


@pytest.mark.asyncio
async def test_tui_runtime_host_policy_scope_and_sidebar_source(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from one.core.tui_runtime_host import TuiRuntimeHost

    session = _persistent_session(tmp_path)
    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    await host.dispatch("ui", {"operation": "set_subagents",
                               "payload": {"enabled": False, "scope": "run"}})
    sidebar = host.status_snapshot()["sidebar"]
    assert sidebar["subagents"] is False
    assert sidebar["subagentsPolicy"]["source"] == "run"
    assert sidebar["subagentsPolicy"]["runEnabled"] is False
    await host.dispatch("ui", {"operation": "set_subagents",
                               "payload": {"enabled": True, "scope": "run"}})
    assert host.status_snapshot()["sidebar"]["subagents"] is True
    session._subagents_hard_disabled = True  # noqa: SLF001
    with pytest.raises(ValueError, match="--no-subagents"):
        await host.dispatch("ui", {"operation": "set_subagents",
                                   "payload": {"enabled": True}})
    assert host.status_snapshot()["sidebar"]["subagents"] is False
    assert host.status_snapshot()["sidebar"]["subagentsPolicy"]["source"] == "process_capability"


@pytest.mark.asyncio
async def test_rpc_resume_task_refuses_unknown_state_and_is_idempotent(tmp_path: Path, monkeypatch, capsys) -> None:
    from one.core.task_graph import TaskGraph
    from one.core.task_graph_service import save_task_graph

    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [
        {"id": "a", "title": "Alpha", "description": "a"}, {"id": "b", "title": "Beta", "description": "b"}, {"id": "c", "title": "Gamma", "description": "c"},
    ])
    data = graph.to_dict()
    data["tasks"] = [
        {**task,
         "status": {"a": "interrupted", "b": "failed", "c": "failed"}[task["taskId"]],
         "externalState": "unknown" if task["taskId"] == "a" else "known"}
        for task in data["tasks"]
    ]
    data["attempts"] = [
        {"attemptId": "at-a1", "taskId": "a", "number": 1, "status": "interrupted",
         "externalState": "unknown"},
        {"attemptId": "at-b1", "taskId": "b", "number": 1, "status": "failed",
         "externalState": "known"},
        {"attemptId": "at-c1", "taskId": "c", "number": 1, "status": "failed",
         "externalState": "known"},
    ]
    replaced = TaskGraph.from_dict(data)
    save_task_graph(session, replaced)
    commands = [
        {"type": "get_protocol_info", "id": "p1"},
        {"type": "resume_task", "id": "u1", "graphId": replaced.graph_id, "taskId": "a",
         "resumeId": "r-unknown"},
        {"type": "resume_task", "id": "u2", "graphId": replaced.graph_id, "taskId": "b",
         "resumeId": "r-safe"},
        {"type": "resume_task", "id": "u3", "graphId": replaced.graph_id, "taskId": "b",
         "resumeId": "r-safe"},
        {"type": "resume_task", "id": "u4", "graphId": replaced.graph_id, "taskId": "c",
         "resumeId": "r-safe"},
        {"type": "resume_task", "id": "u5", "graphId": "missing", "taskId": "b"},
        {"type": "resume_task", "id": "u6", "graphId": replaced.graph_id},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    capabilities = _resp(responses, "get_protocol_info", "p1")["data"]["capabilities"]
    assert "resume_task" in capabilities
    unknown = _resp(responses, "resume_task", "u1")["data"]
    assert unknown["accepted"] is False and unknown["reason"] == "external_state_unknown"
    accepted = _resp(responses, "resume_task", "u2")["data"]
    # T050: accepted/scheduled/dispatched are distinct and truthful.  The
    # session has no live working model, so the run may fail after the attempt
    # is dispatched -- the resume itself must not lie about that.
    assert accepted["accepted"] is True
    assert accepted["scheduled"] is True
    assert isinstance(accepted["dispatched"], bool)
    assert accepted["willDispatch"] is True
    again = _resp(responses, "resume_task", "u3")["data"]
    assert again["accepted"] is True and again["idempotent"] is True
    assert again["taskId"] == "b"
    # Reusing the same resumeId for a different task is rejected, not resumed.
    assert _resp(responses, "resume_task", "u4")["success"] is False
    assert _resp(responses, "resume_task", "u5")["success"] is False
    assert _resp(responses, "resume_task", "u6")["success"] is False
    stored = load_task_graph(session, replaced.graph_id)
    assert stored is not None
    # The resumed task left the terminal failed state (a real attempt ran).
    assert stored.task("b").status.value != "failed"
    assert stored.task("a").status.value == "interrupted"
    assert len(stored.attempts_for("b")) >= 1
    if stored.task("b").status.value in {"failed", "interrupted"}:
        # A resumed attempt was created and terminally recorded past the old one.
        assert len(stored.attempts_for("b")) == 2


@pytest.mark.asyncio
async def test_rpc_graph_page_reports_condition_blocked_reason(tmp_path: Path, monkeypatch, capsys) -> None:
    """T049: new blocking reasons flow to the RPC DTO additively."""
    from one.core.task_graph import TaskGraph
    from one.core.task_graph_service import save_task_graph

    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [
        {"id": "main", "title": "Main", "description": "main"},
        {"id": "cleanup", "title": "Cleanup", "description": "cleanup"},
        {"id": "after", "title": "After", "description": "after"},
    ], dependencies=[
        {"taskId": "cleanup", "dependsOn": "main", "condition": "failed"},
        {"taskId": "after", "dependsOn": "cleanup"},
    ])
    data = graph.to_dict()
    data["tasks"] = [{**task, "status": "completed" if task["taskId"] == "main" else "pending"}
                     for task in data["tasks"]]
    save_task_graph(session, TaskGraph.from_dict(data))
    commands = [
        {"type": "get_task_graph_page", "id": "p1", "graphId": graph.graph_id, "limit": 10},
        {"type": "get_task_graph", "id": "p2", "graphId": graph.graph_id},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    page = _resp(responses, "get_task_graph_page", "p1")["data"]
    rows = {row["taskId"]: row for row in page["tasks"]}
    assert rows["cleanup"]["derived"] == "blocked_by_condition"
    assert "condition_not_met:main:failed" in rows["cleanup"]["derivedReason"]
    assert rows["after"]["derived"] == "blocked_by_condition"
    summary = _resp(responses, "get_task_graph", "p2")["data"]
    assert summary["metrics"]["blockedByCondition"] == 2
    # Additive metric, no attempt payload leaked.
    assert summary["available"] is True


@pytest.mark.asyncio
async def test_attempt_timestamps_are_runtime_utc_not_child_text(tmp_path: Path, monkeypatch, capsys) -> None:
    """T086: start/end come from TaskAttempt runtime fields, formatted UTC."""
    from one.core.task_graph import TaskGraph
    from one.core.task_graph_service import save_task_graph

    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [{"id": "a", "title": "A", "description": "a"}])
    stored = TaskGraph.from_dict({
        **graph.to_dict(),
        "tasks": [{**graph.task("a").to_dict(), "status": "completed"}],
        "attempts": [{"attemptId": "at1", "taskId": "a", "number": 1, "status": "completed",
                      "startedAt": 1700000000.0, "endedAt": 1700000010.0,
                      "summary": "child claims started_at=1999-01-01T00:00:00Z"}],
    })
    save_task_graph(session, stored)
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(
        {"type": "get_task_graph_page", "id": "p1", "graphId": graph.graph_id, "limit": 5})])
    page = _resp(responses, "get_task_graph_page", "p1")["data"]
    attempt = page["tasks"][0]["attempts"][0]
    assert attempt["startedAtUtc"] == "2023-11-14T22:13:20Z"
    assert attempt["endedAtUtc"] == "2023-11-14T22:13:30Z"
    assert "1999" not in attempt["startedAtUtc"]


@pytest.mark.asyncio
async def test_depends_on_list_contract_reaches_rpc_and_tui_snapshots(tmp_path: Path, monkeypatch, capsys) -> None:
    """T091: one dependsOn contract is visible identically over RPC and TUI."""
    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "b", "title": "B", "description": "b"},
        {"id": "c", "title": "C", "description": "c"},
    ], dependencies=[{"taskId": "c", "dependsOn": ["a", "b"]}], title="List edges")
    assert sorted((d.task_id, d.depends_on) for d in graph.dependencies) == [("c", "a"), ("c", "b")]
    responses = await _run_rpc(monkeypatch, capsys, session, [
        json.dumps({"type": "get_task_graph_page", "id": "p1", "graphId": graph.graph_id, "limit": 10}),
    ])
    page = _resp(responses, "get_task_graph_page", "p1")["data"]
    assert sorted(edge["dependsOn"] for edge in page["dependencies"]) == ["a", "b"]
    assert page["states"]["c"]["derived"] == "blocked"
    from one.core.tui_runtime_host import TuiRuntimeHost

    host = TuiRuntimeHost(SimpleNamespace(session=session), None)
    reply = await host.dispatch("task_graph_snapshot", {
        "epoch": host._epoch, "graph_id": graph.graph_id, "offset": 0, "limit": 10, "revision": None,
    })
    assert sorted(edge["dependsOn"] for edge in reply["dependencies"]) == ["a", "b"]


@pytest.mark.asyncio
async def test_rpc_graph_summary_reports_capacity_and_retry_counters(tmp_path: Path, monkeypatch, capsys) -> None:
    """T092/T094: get_task_graph exposes capacity diagnostics and attempt counters."""
    session = _persistent_session(tmp_path)
    session.settings_manager = session.settings_manager
    graph = create_task_graph(session, [
        {"id": "a", "title": "Alpha", "description": "a", "maxAttempts": 2},
    ])
    responses = await _run_rpc(monkeypatch, capsys, session, [
        json.dumps({"type": "get_task_graph", "id": "g", "graphId": graph.graph_id}),
        json.dumps({"type": "get_task_graph_page", "id": "p", "graphId": graph.graph_id}),
    ])
    summary = _resp(responses, "get_task_graph", "g")["data"]
    capacity = summary.get("capacity")
    assert capacity is not None
    assert capacity["effectiveMaxConcurrent"] == min(
        capacity["configuredMaxConcurrent"],
        capacity["runMaxActiveSubagents"] or capacity["configuredMaxConcurrent"],
    )
    assert capacity["reloadContract"] == "next_session_or_run"
    page = _resp(responses, "get_task_graph_page", "p")["data"]
    row = page["tasks"][0]
    assert row["attemptsUsed"] == 0 and row["attemptsRemaining"] == 2 and row["maxAttempts"] == 2


@pytest.mark.asyncio
async def test_rpc_graph_diagnostics_expose_both_block_classes(tmp_path: Path, monkeypatch, capsys) -> None:
    """T095: get_task_graph reports failure and condition blocks separately."""
    from one.core.task_graph import TaskGraph

    session = _persistent_session(tmp_path)
    graph = create_task_graph(session, [
        {"id": "a", "title": "A", "description": "a"},
        {"id": "ok", "title": "Ok", "description": "ok"},
        {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        {"id": "cleanup", "title": "Cleanup", "description": "c", "dependsOn": [{"dependsOn": "ok", "condition": "failed"}]},
    ])
    store = session.session_manager.task_graph_store()
    stored = load_task_graph(session, graph.graph_id)
    assert stored is not None
    store.save_graph(TaskGraph.from_dict({
        **stored.to_dict(),
        "tasks": [
            {**stored.task("a").to_dict(), "status": "failed"},
            {**stored.task("ok").to_dict(), "status": "completed"},
            stored.task("b").to_dict(),
            stored.task("cleanup").to_dict(),
        ],
    }))
    responses = await _run_rpc(monkeypatch, capsys, session, [
        json.dumps({"type": "get_task_graph", "id": "g", "graphId": graph.graph_id}),
    ])
    summary = _resp(responses, "get_task_graph", "g")["data"]
    diagnostics = summary["metrics"]
    assert diagnostics["finished"] is True
    assert diagnostics["blockedByFailure"] == 1
    assert diagnostics["blockedByCondition"] == 1
    assert [row["taskId"] for row in diagnostics["blockedByFailureTasks"]] == ["b"]
    assert [row["taskId"] for row in diagnostics["blockedByConditionTasks"]] == ["cleanup"]
    assert diagnostics["taskLeadTimeSeconds"] == summary["metrics"]["taskLeadTimeSeconds"]
