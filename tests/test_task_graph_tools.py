"""Main Agent tools for Task DAG create/status/replan and execution policy."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from one.core.task_graph import TaskStatus
from one.core.task_graph_service import load_task_graph
from tests.test_subagents import _mk_agent, _Provider


def _tool(name: str, **args: Any) -> str:
    return json.dumps({"tool": name, "args": args})


@pytest.mark.asyncio
async def test_task_graph_create_executes_via_subagent_lifecycle(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.providers = {"openai": _Provider([
        _tool("task_graph_create", title="Plan", tasks=[
            {"id": "t1", "title": "First", "description": "do first"},
            {"id": "t2", "title": "Second", "description": "do second", "dependsOn": ["t1"]},
        ]),
        # Child 1
        _tool("finish", summary="first done", goal_success=True),
        # Child 2
        _tool("finish", summary="second done", goal_success=True),
        _tool("finish", summary="parent done", goal_success=True),
    ])}
    # The create tool returns as soon as the manager owns the graph. The
    # parent turn and graph lifecycle may then progress independently.
    await agent.prompt("plan and execute")
    assert agent.get_last_finish_result()["finished"] is True
    assert agent.session_manager.session_file is not None
    graph = load_task_graph(agent)
    assert graph is not None
    from one.core.task_graph_execution_manager import execution_manager

    background = execution_manager(agent)._tasks.get(graph.graph_id)
    if background is not None:
        await background
    graph = load_task_graph(agent, graph.graph_id)
    assert graph is not None
    assert [t.task_id for t in graph.tasks] == ["t1", "t2"]
    assert graph.task("t1").status is TaskStatus.COMPLETED
    assert graph.task("t2").status is TaskStatus.COMPLETED
    attempt = graph.latest_attempt_for("t2")
    assert attempt is not None and attempt.run_node_id and attempt.session_id
    assert attempt.run_node_id != attempt.session_id


@pytest.mark.asyncio
async def test_task_graph_create_returns_after_scheduling_background_execution(tmp_path: Path) -> None:
    from one.core.run_context import NodeState, RunContext
    from one.core.session_manager import SessionManager
    from one.core.task_graph_execution_manager import execution_manager
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    started = asyncio.Event()
    release = asyncio.Event()

    # Simulate the Main Agent's active prompt root while the graph is scheduled.
    parent_context = RunContext(agent.session_id, agent.settings_manager.get_run_limits())
    parent_task = asyncio.create_task(asyncio.sleep(0))
    parent_context.start(parent_context.root_id, parent_task)
    agent._run_context = parent_context
    agent._run_node_id = parent_context.root_id

    async def wait_for_release(graph: Any, **kwargs: Any) -> dict[str, Any]:
        started.set()
        await release.wait()
        return {"finished": False}

    agent._run_graph_lifecycle = wait_for_release  # type: ignore[method-assign]
    created = await agent._task_graph_create({
        "execute": True,
        "tasks": [{"id": "slow", "title": "Slow", "description": "wait for background"}],
    })
    assert created["ok"] is True
    assert created["scheduled"] is True
    assert created["dispatched"] is False
    assert created["executionState"] == "running"
    assert created["finished"] is False
    await started.wait()
    manager = execution_manager(agent)
    background = manager._tasks[created["graphId"]]
    runtime = manager._runtime_sessions[created["graphId"]]
    assert not background.done()
    assert runtime is not agent
    assert runtime._run_context is None
    assert agent._run_context is parent_context
    # The Main Agent can finish its prompt root while the DAG run remains live.
    await parent_task
    parent_context.finalize(parent_context.root_id, NodeState.COMPLETED)
    assert not background.done()
    release.set()
    await background
    persisted = load_task_graph(agent, created["graphId"])
    assert persisted is not None


def test_task_graph_tools_are_registered_with_schemas_and_prompt() -> None:
    from one.resources.resource_loader import TOOL_ARG_SCHEMAS
    from one.tools.index import DEFAULT_TOOL_NAMES, all_tools

    for name in ("task_graph_create", "task_graph_status", "task_graph_replan"):
        assert name in all_tools
        assert name in DEFAULT_TOOL_NAMES
        assert name in TOOL_ARG_SCHEMAS
        assert all_tools[name].schema["additionalProperties"] is False
        assert all_tools[name].schema["properties"]


@pytest.mark.asyncio
async def test_task_graph_status_and_replan_roundtrip(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "title": "Plan",
        "tasks": [{"id": "t1", "title": "First", "description": "t1"}, {"id": "t2", "title": "Second", "description": "t2", "dependsOn": ["t1"]}],
    })
    assert created["ok"] is True and created["executed"] is False
    graph_id = created["graphId"]
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": graph_id})
    assert status["ok"] is True and status["available"] is True
    assert [t["taskId"] for t in status["page"]["tasks"]] == ["t1", "t2"]
    assert status["page"]["states"]["t2"]["derived"] == "blocked"
    # ``execute: false`` keeps this a persistence/validation round-trip.
    replanned = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id,
        "execute": False,
        "addTasks": [{"id": "t3", "title": "Third", "description": "t3", "dependsOn": ["t2"]}],
    })
    assert replanned["ok"] is True and replanned["revision"] == 2
    graph = load_task_graph(agent, graph_id)
    assert graph is not None and len(graph.tasks) == 3 and graph.revision == 2
    # Cycle or unknown dependency rejected without partial write.
    bad = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id,
        "addTasks": [{"id": "t4", "title": "Fourth", "description": "t4", "dependsOn": ["missing"]}],
    })
    assert bad["ok"] is False
    assert load_task_graph(agent, graph_id).revision == 2


@pytest.mark.asyncio
async def test_subagent_cannot_create_or_replan_graph(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent._subagent_depth = lambda: 1  # type: ignore[method-assign]
    denied = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "t1", "title": "T", "description": "t1"}],
    })
    assert denied["ok"] is False
    assert denied["errorType"] == "TaskGraphPermissionDenied"
    replan = await agent._execute_tool_by_name("task_graph_replan", {"graphId": "g"})
    assert replan["ok"] is False and replan["errorType"] == "TaskGraphPermissionDenied"
    # Mutation tools are not visible to subagents in prompt/tool listing.
    agent._active_tools = ["task_graph_create", "task_graph_replan", "task_graph_status", "finish"]
    visible = agent._model_visible_tools()
    assert "task_graph_create" not in visible and "task_graph_replan" not in visible
    assert "task_graph_status" in visible


@pytest.mark.asyncio
async def test_task_graph_create_rejects_cycle_and_disabled_subagents(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    bad = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "a", "dependsOn": ["b"]}, {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]}],
    })
    assert bad["ok"] is False and bad["errorType"] == "InvalidTaskGraph"
    agent._subagents_hard_disabled = True
    disabled = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    assert disabled["ok"] is False and disabled["errorType"] == "TaskGraphUnavailable"


@pytest.mark.asyncio
async def test_task_graph_create_is_not_wrapped_by_normal_tool_timeout(tmp_path: Path) -> None:
    """M1: the graph owns per-task watchdogs; tools.timeoutSec must not kill it."""
    import asyncio

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    assert agent._effective_tool_timeout("task_graph_create", {}, 0.05) is None

    async def slow_graph(args: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.2)
        return {"ok": True, "graphId": "g1", "executed": True, "finished": True}

    agent._task_graph_create = slow_graph  # type: ignore[method-assign]
    result = await agent._execute_tool_by_name(
        "task_graph_create", {"tasks": [{"id": "a", "title": "A", "description": "a"}]}, timeout_sec=0.05,
    )
    assert result["ok"] is True
    assert result["graphId"] == "g1"


@pytest.mark.asyncio
async def test_task_graph_status_invalid_page_returns_structured_error(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    bad = await agent._execute_tool_by_name(
        "task_graph_status", {"graphId": created["graphId"], "limit": 999},
    )
    assert bad["ok"] is False and bad["errorType"] == "InvalidTaskGraphPage"


@pytest.mark.asyncio
async def test_graph_owned_run_finalizes_failed_state_and_clears_executor(tmp_path: Path) -> None:
    """M2: a failed graph run is recorded as FAILED and the live executor is cleared."""
    import asyncio

    from one.core.run_context import NodeState

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    agent.session_manager = __import__("one.core.session_manager", fromlist=["SessionManager"]).SessionManager.create(
        str(tmp_path), str(tmp_path / "sessions")
    )
    agent.session_manager.append_message({"role": "user", "content": "seed"})

    async def failing_run(_args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "graphId": "g", "executed": True, "finished": True}

    agent._task_graph_create = failing_run  # type: ignore[method-assign]
    # Drive the same lifecycle helper directly: final_state maps a failed
    # summary to NodeState.FAILED and the context is finalized.
    from one.core.agent_session import _task_graph_node_state

    outcome = await agent._run_operation(
        lambda: asyncio.sleep(0, result={"ok": False}), final_state=_task_graph_node_state,
    )
    assert outcome["ok"] is False
    assert agent._last_run_context is not None
    assert agent._last_run_context.node(agent._last_run_context.root_id).state is NodeState.FAILED

    # Real executor is cleared from the session after _run_task_graph returns.
    from one.core.session_manager import SessionManager
    agent.session_manager = SessionManager.create(str(tmp_path / "s2"), str(tmp_path / "s2" / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})

    class _FakeExecutor:
        graph = None

        async def run_graph(self, graph: Any) -> dict[str, Any]:
            return {"finished": True, "statusCounts": {"completed": 1}, "states": {},
                    "tasks": [], "dependencies": [], "attempts": []}

    import one.core.task_graph_executor as executor_module

    original = executor_module.TaskGraphExecutor
    executor_module.TaskGraphExecutor = lambda *a, **k: _FakeExecutor()  # type: ignore[assignment]
    try:
        from one.core.task_graph import build_graph

        summary = await agent._run_task_graph(build_graph("s", [{"id": "a", "title": "A", "description": "a"}]))
    finally:
        executor_module.TaskGraphExecutor = original
    assert summary["ok"] is True
    assert agent._task_graph_executor is None


def test_fanin_context_labels_prose_unverified_and_lists_artifacts() -> None:
    from one.core.task_dispatcher import fanin_context
    from one.core.task_graph import ArtifactRef, TaskAttempt, TaskDependency, TaskGraph, TaskNode

    attempt = TaskAttempt("at1", "impl", 1, status=TaskStatus.COMPLETED, artifacts=(
        ArtifactRef("file", "out/x.py", size_bytes=10, sha256="d" * 64,
                    task_id="impl", attempt_id="at1"),
    ))
    graph = TaskGraph(
        "g", "s",
        tasks=(TaskNode("impl", "Impl", status=TaskStatus.COMPLETED, result_summary="done"),
               TaskNode("tests", "Tests", status=TaskStatus.COMPLETED),
               TaskNode("report", "Report")),
        dependencies=(TaskDependency("tests", "impl"), TaskDependency("report", "impl"),
                      TaskDependency("report", "tests")),
        attempts=(attempt,),
    )
    context = fanin_context(graph, "report")
    assert "UNVERIFIED" in context
    assert "out/x.py" in context and "sha256=" + "d" * 16 in context
    assert "task impl" in context and "task tests" in context


@pytest.mark.asyncio
async def test_task_graph_create_preflight_rejects_unknown_tools_before_write(tmp_path: Path) -> None:
    """T090: static spec errors fail before any graph is persisted."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a", "tools": ["writer-not-installed"]}],
    })
    assert created["ok"] is False and created["errorType"] == "InvalidTaskGraph"
    assert "Unknown tools: writer-not-installed" in created["error"]
    assert load_task_graph(agent) is None
    assert agent.session_manager.task_graph_store().list_graphs() == []


@pytest.mark.asyncio
async def test_task_graph_create_preflight_rejects_missing_description_and_policy_tools(tmp_path: Path) -> None:
    """T090/L1: empty description and tools outside the parent set are rejected."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    no_desc = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A"}],
    })
    assert no_desc["ok"] is False and "non-empty description" in no_desc["error"]
    # `read` is a known built-in but not part of this session's active tools.
    outside = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a", "tools": ["read"]}],
    })
    assert outside["ok"] is False and "outside the parent tool set" in outside["error"]
    bad_preset = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a", "preset": "missing-preset"}],
    })
    assert bad_preset["ok"] is False and "Invalid preset" in bad_preset["error"]
    bad_model = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a", "model": "missing-slash"}],
    })
    assert bad_model["ok"] is False and "Model is invalid" in bad_model["error"]


@pytest.mark.asyncio
async def test_task_graph_replan_preflight_rejects_unknown_tools_before_write(tmp_path: Path) -> None:
    """T090: replan addition is preflighted and the old revision stays intact."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "do a"}],
    })
    assert created["ok"] is True
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False,
        "addTasks": [{"id": "b", "title": "B", "description": "do b", "tools": ["nope"]}],
    })
    assert outcome["ok"] is False and outcome["errorType"] == "InvalidTaskGraphReplan"
    assert "Unknown tools: nope" in outcome["error"]
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None and stored.revision == created["revision"]
    assert [t.task_id for t in stored.tasks] == ["a"]


@pytest.mark.asyncio
async def test_task_graph_dependencies_depends_on_list_expands_to_edges(tmp_path: Path) -> None:
    """T091: dependencies[].dependsOn accepts a list and expands to one edge per id."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "do a"},
            {"id": "b", "title": "B", "description": "do b"},
            {"id": "c", "title": "C", "description": "do c"},
        ],
        "dependencies": [{"taskId": "c", "dependsOn": ["a", "b"]}],
    })
    assert created["ok"] is True
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None
    assert sorted((d.task_id, d.depends_on) for d in stored.dependencies) == [("c", "a"), ("c", "b")]
    # A malformed list value gives a clear message, never "invalid characters".
    bad = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a"}],
        "dependencies": [{"taskId": "a", "dependsOn": [123]}],
    })
    assert bad["ok"] is False and "must be a string or a list of task id strings" in bad["error"]


@pytest.mark.asyncio
async def test_task_graph_status_exposes_truncated_and_next_page_instruction(tmp_path: Path) -> None:
    """T096: a page smaller than the graph carries hasMore/nextOffset and guidance."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": f"t{i}", "title": f"T{i}", "description": f"do {i}"} for i in range(5)],
    })
    assert created["ok"] is True
    first = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "offset": 0, "limit": 2,
    })
    assert first["ok"] is True
    assert first["truncated"] is True and first["hasMore"] is True
    assert first["nextOffset"] == 2
    assert first["page"]["hasMore"] is True and first["page"]["nextOffset"] == 2
    assert len(first["page"]["tasks"]) == 2
    assert "offset=2" in first["pageInstruction"]
    assert "offset=2" in first["content"][0]["text"]
    # Last page: no truncation and no instruction.
    last = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "offset": 4, "limit": 2,
    })
    assert last["truncated"] is False and last["hasMore"] is False
    assert last["nextOffset"] is None and last["pageInstruction"] is None
    assert len(last["page"]["tasks"]) == 1


@pytest.mark.asyncio
async def test_task_graph_status_dependencies_not_silently_emptied(tmp_path: Path) -> None:
    """T096: dependency paging flags are explicit, never an accidental empty list."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "a"},
            {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        ],
    })
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": created["graphId"]})
    page = status["page"]
    assert page["dependenciesTruncated"] is False
    assert page["totalDependencies"] == 1
    assert page["dependencies"][0]["taskId"] == "b"


@pytest.mark.asyncio
async def test_task_graph_status_text_keeps_tasks_when_payload_is_large(tmp_path: Path) -> None:
    """Graph-run regression: a normal 8-node graph with long prompts must not
    lose its task list or mislabel the page as text-truncated."""
    import json as _json

    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    tasks = [
        {"id": f"t{i}", "title": f"Task {i}",
         "description": ("detailed prompt " * 40) + f" id={i}", "maxAttempts": 2,
         "tools": ["bash", "finish"]}
        for i in range(8)
    ]
    created = await agent._execute_tool_by_name("task_graph_create", {"execute": False, "tasks": tasks})
    assert created["ok"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": created["graphId"], "limit": 20})
    text = status["content"][0]["text"]
    assert len(text) <= 8000
    doc = _json.loads(text)
    assert doc["truncated"] is False and doc["hasMore"] is False
    assert [row["taskId"] for row in doc["tasks"]] == [f"t{i}" for i in range(8)]
    assert doc["totalTasks"] == 8
    assert "states" in doc and doc["states"]["t0"]["derived"] == "ready"
    assert doc["tasks"][0]["description"] if "description" in doc["tasks"][0] else True
    # Per-task rows stay bounded (attempts collapse into a digest).
    assert "attempts" not in doc["tasks"][0] or isinstance(doc["tasks"][0]["attempts"], int)


@pytest.mark.asyncio
async def test_task_graph_status_text_distinguishes_has_more_from_text_truncation(tmp_path: Path) -> None:
    """The JSON text marks page truncation as hasMore and instruction, never as
    the generic output-size cap (textTruncated)."""
    import json as _json

    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": f"t{i}", "title": f"T{i}", "description": f"do {i}"} for i in range(8)],
    })
    page = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "offset": 0, "limit": 5,
    })
    doc = _json.loads(page["content"][0]["text"])
    assert doc["hasMore"] is True and doc["truncated"] is True
    assert doc["nextOffset"] == 5
    assert "offset=5" in doc["pageInstruction"]
    assert "textTruncated" not in doc
    assert [row["taskId"] for row in doc["tasks"]] == [f"t{i}" for i in range(5)]


@pytest.mark.asyncio
async def test_task_graph_status_text_shortens_task_list_explicitly_when_oversize(tmp_path: Path) -> None:
    """An extreme graph remains valid JSON: omitted rows are counted and named."""
    import json as _json

    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    tasks = [
        {"id": f"b{i}", "title": f"B{i}", "description": "x" * 2600, "maxAttempts": 1,
         "tools": ["bash", "finish"], "dependsOn": [f"b{i-1}"] if i else []}
        for i in range(40)
    ]
    created = await agent._execute_tool_by_name("task_graph_create", {"execute": False, "tasks": tasks})
    assert created["ok"] is True
    status = await agent._execute_tool_by_name("task_graph_status", {
        "graphId": created["graphId"], "limit": 50,
    })
    text = status["content"][0]["text"]
    assert len(text) <= 8000
    doc = _json.loads(text)
    assert doc["totalTasks"] == 40
    # T104: the page stays valid JSON and bounded; either it fits after
    # shrinking per-row heavy fields, or omitted rows are counted and named.
    assert doc["tasks"], "at least one task row must remain visible"
    assert doc.get("textTruncated") is True
    if "tasksOmitted" in doc:
        assert doc["tasksOmitted"] >= 1
        assert doc["firstOmittedTaskId"] in {f"b{i}" for i in range(40)}
    assert doc["hasMore"] is False and doc["truncated"] is False


@pytest.mark.asyncio
async def test_task_graph_replan_text_carries_execution_contract(tmp_path: Path) -> None:
    """The model-visible replan text must include scheduled/dispatched/readyCount."""
    import json as _json

    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "do a"}],
    })
    replan = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False,
        "addTasks": [{"id": "b", "title": "B", "description": "do b"}],
    })
    assert replan["ok"] is True
    doc = _json.loads(replan["content"][0]["text"])
    for key in ("graphId", "revision", "statusCounts", "scheduled", "dispatched",
                "readyCount", "finished", "executionState", "reason"):
        assert key in doc, key


def _status_page(n: int = 64, *, heavy: bool = False) -> dict:
    tasks = []
    for i in range(n):
        row = {"taskId": f"t{i}", "title": f"Task {i}", "status": "pending", "derived": "ready",
               "attempts": [{"attemptId": "a" * 60, "taskId": f"t{i}", "number": 1, "status": "failed"}]}
        if heavy:
            row.update(resultSummary="x" * 300, errorSummary="y" * 300,
                       tools=[f"tool_{k}" * 10 for k in range(30)],
                       mcpServers=[f"srv_{k}" * 10 for k in range(30)])
        tasks.append(row)
    return {"available": True, "graphId": "g1", "revision": 3, "totalTasks": n, "offset": 0,
            "limit": n, "nextOffset": None, "hasMore": False, "statusCounts": {"pending": n},
            "tasks": tasks,
            "states": {f"t{i}": {"derived": "ready", "reason": None, "status": "pending"} for i in range(n)},
            "dependencies": [{"taskId": f"t{i}", "dependsOn": "t0", "condition": "success"}
                             for i in range(1, n)],
            "totalDependencies": n - 1, "dependenciesTruncated": False}


def test_t104_status_text_is_always_valid_bounded_json() -> None:
    """T104: 64 tasks/63 deps and heavy rows never produce sliced JSON."""
    from one.core.agent_session import _bounded_graph_status_text, _bounded_graph_summary_text

    for page in (_status_page(64), _status_page(64, heavy=True), _status_page(8, heavy=True)):
        text = _bounded_graph_status_text(page)
        assert len(text) <= 8000
        doc = json.loads(text)
        assert doc["ok"] is True
        assert doc["totalTasks"] == page["totalTasks"]
        # textTruncated (size cap) and truncated/hasMore (page) are disjoint concepts.
        assert doc["hasMore"] is False and doc["truncated"] is False
        assert doc.get("textTruncated") is True
        assert "tasks" in doc

    # Header-only fallback is still valid JSON and explicit about the cap.
    page = _status_page(2)
    page["graphId"] = "g" * 9000
    text = _bounded_graph_status_text(page, limit=200)
    doc = json.loads(text)
    assert len(text) <= 200 and doc.get("textTruncated") is True

    # The summary fallback for oversize payloads is also valid JSON.
    fallback = json.loads(_bounded_graph_summary_text({"ok": True, "graphId": "g1", "tasks": [{"x": "y" * 9000}]}, limit=500))
    assert fallback["textTruncated"] is True


@pytest.mark.asyncio
async def test_t103_max_attempts_boundaries_identical_in_create_and_replan(tmp_path: Path) -> None:
    """T103: maxAttempts 1..5 accepted, invalid values rejected identically."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    for value, ok in ((1, True), (5, True), (0, False), (6, False), (9, False), (5.0, False),
                      ("5", False), (True, False)):
        created = await agent._execute_tool_by_name("task_graph_create", {
            "execute": False,
            "tasks": [{"id": "a", "title": "A", "description": "a", "maxAttempts": value}],
        })
        assert created["ok"] is ok, (value, created)
        if not ok:
            assert "task max_attempts must be an integer between 1 and 5" in created["error"]

    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    assert created["ok"] is True
    from one.core.task_graph_service import load_task_graph

    graph = load_task_graph(agent, created["graphId"])
    assert graph is not None and graph.task("a").max_attempts == 1
    for value, ok in ((5, True), (6, False), (0, False), ("5", False)):
        replan = await agent._execute_tool_by_name("task_graph_replan", {
            "graphId": created["graphId"], "execute": False,
            "updateTasks": [{"id": "a", "maxAttempts": value}],
        })
        assert replan["ok"] is ok, (value, replan)
        if not ok:
            assert "task max_attempts must be an integer between 1 and 5" in replan["error"]


@pytest.mark.asyncio
async def test_t122_replan_addtasks_preflight_matches_create_for_every_static_error(tmp_path: Path) -> None:
    """T122/D-011: addTasks gets exactly the same preflight as task_graph_create."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "do a", "tools": ["bash"]}],
    })
    assert created["ok"] is True
    graph_id = created["graphId"]

    cases = [
        ({"id": "b", "title": "B"}, "non-empty description"),
        ({"id": "b", "title": "B", "description": "do b", "tools": ["nope"]}, "Unknown tools: nope"),
        ({"id": "b", "title": "B", "description": "do b", "tools": ["read"]}, "outside the parent tool set"),
        ({"id": "b", "title": "B", "description": "do b", "tools": []}, "must not be empty"),
        ({"id": "b", "title": "B", "description": "do b", "preset": "missing-preset"}, "Invalid preset"),
        ({"id": "b", "title": "B", "description": "do b", "model": "missing-slash"}, "Model is invalid"),
        ({"id": "b", "title": "B", "description": "do b", "mcpServers": ["ghost"]}, "Unknown MCP servers: ghost"),
    ]
    for spec, expected in cases:
        outcome = await agent._execute_tool_by_name("task_graph_replan", {
            "graphId": graph_id, "execute": False, "addTasks": [spec],
        })
        assert outcome["ok"] is False, (spec, outcome)
        assert outcome["errorType"] == "InvalidTaskGraphReplan"
        assert expected in outcome["error"], (spec, outcome["error"])
        stored = load_task_graph(agent, graph_id)
        assert stored is not None and stored.revision == created["revision"]
        assert [t.task_id for t in stored.tasks] == ["a"]
    # The same specs fail create with the same messages (no weaker path exists).
    for spec, expected in cases:
        outcome = await agent._execute_tool_by_name("task_graph_create", {
            "execute": False, "tasks": [spec],
        })
        assert outcome["ok"] is False and outcome["errorType"] == "InvalidTaskGraph"
        assert expected in outcome["error"], (spec, outcome["error"])


@pytest.mark.asyncio
async def test_t122_replan_update_tasks_is_preflighted_and_history_is_protected(tmp_path: Path) -> None:
    """T122/D-011: updateTasks validation and the per-task history guard."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskStatus
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "bash", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "do a"},
            {"id": "b", "title": "B", "description": "do b", "dependsOn": ["a"]},
        ],
    })
    graph_id = created["graphId"]

    bad_tools = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "tools": ["nope"]}],
    })
    assert bad_tools["ok"] is False and "Unknown tools: nope" in bad_tools["error"]
    bad_desc = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "description": "   "}],
    })
    assert bad_desc["ok"] is False and "non-empty description" in bad_desc["error"]

    # Pending task without attempt history: updating it is allowed.
    allowed = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "description": "do b revised"}],
    })
    assert allowed["ok"] is True, allowed
    stored = load_task_graph(agent, graph_id)
    assert stored is not None and stored.revision == allowed["revision"]
    assert stored.task("b").description == "do b revised"

    # Task with attempt history: rewriting its dependsOn is rejected (and a
    # task without attempts may still change it).
    import pytest as _pytest

    from one.core.task_graph import TaskAttempt, TaskGraph, TaskNode
    from one.core.task_graph_validator import GraphValidationError, validate_replan

    stored.tasks = tuple(
        TaskNode.from_dict({**task.to_dict(), "status": TaskStatus.FAILED.value,
                            "externalState": "known"})
        if task.task_id == "b" else task
        for task in stored.tasks
    )
    stored.attempts = (*stored.attempts, TaskAttempt(
        "at-b1", "b", 1, status=TaskStatus.FAILED, external_state="known"))
    agent.session_manager.task_graph_store().save_graph(stored)
    tracked = TaskGraph.from_dict({
        **stored.to_dict(),
        "revision": stored.revision + 1,
        "dependencies": [],
    })
    with _pytest.raises(GraphValidationError, match="attempt history"):
        validate_replan(stored, tracked)
    # Same dependency removal on a task without attempt history is accepted.
    untracked = TaskGraph.from_dict({**stored.to_dict(), "attempts": [],
                                     "tasks": [
                                         TaskNode.from_dict({**task.to_dict(),
                                                             "status": TaskStatus.PENDING.value}).to_dict()
                                         for task in stored.tasks
                                     ]})
    validate_replan(untracked, tracked)


@pytest.mark.asyncio
async def test_quickcheck_unknown_top_level_arguments_rejected_not_silent_noop(tmp_path: Path) -> None:
    """Quickcheck fix: unsupported top-level args fail before any write/revision."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    gid = created["graphId"]
    rev = created["revision"]

    bad_create = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "titleIdFormat_override": "x",
        "tasks": [{"id": "b", "title": "B", "description": "b"}],
    })
    assert bad_create["ok"] is False and bad_create["errorType"] == "InvalidTaskGraph"
    assert "Unsupported arguments for task_graph_create: titleIdFormat_override" in bad_create["error"]

    bad_replan = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": gid, "tasks": "[{\"id\": \"x\"}]",
    })
    assert bad_replan["ok"] is False and bad_replan["errorType"] == "InvalidTaskGraphReplan"
    assert "Unsupported arguments for task_graph_replan: tasks" in bad_replan["error"]
    stored = await agent._execute_tool_by_name("task_graph_status", {"graphId": gid})
    assert stored["page"]["revision"] == rev


@pytest.mark.asyncio
async def test_quickcheck_duplicate_dependency_and_history_removal_have_clear_errors(tmp_path: Path) -> None:
    """Quickcheck fixes: duplicate (task, dependency) pairs are rejected and
    removing a task with attempt history explains the real reason."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskAttempt, TaskNode, TaskStatus
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    gid = created["graphId"]
    duplicate = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": gid, "execute": False,
        "addTasks": [{"id": "b", "title": "B", "description": "b"}],
        "dependencies": [
            {"taskId": "b", "dependsOn": "a", "condition": "success"},
            {"taskId": "b", "dependsOn": "a", "condition": "failed"},
        ],
    })
    assert duplicate["ok"] is False and duplicate["errorType"] == "InvalidTaskGraphReplan"
    assert "duplicate dependency edge: b -> a" in duplicate["error"]

    stored = load_task_graph(agent, gid)
    assert stored is not None
    stored.tasks = tuple(
        TaskNode.from_dict({**task.to_dict(), "status": TaskStatus.INTERRUPTED.value,
                            "externalState": "known"}) if task.task_id == "a" else task
        for task in stored.tasks
    )
    stored.attempts = (*stored.attempts, TaskAttempt(
        "at-a1", "a", 1, status=TaskStatus.INTERRUPTED, external_state="known"))
    agent.session_manager.task_graph_store().save_graph(stored)
    removed = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": gid, "execute": False, "removeTasks": ["a"],
    })
    assert removed["ok"] is False and removed["errorType"] == "InvalidTaskGraphReplan"
    assert "cannot remove task a: it has attempt history" in removed["error"]


@pytest.mark.asyncio
async def test_quickcheck_status_text_carries_capacity_and_diagnostics(tmp_path: Path) -> None:
    """Quickcheck fix: model-visible status text includes capacity + key metrics."""
    import json as _json

    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "a"}],
    })
    page = await agent._execute_tool_by_name("task_graph_status", {"graphId": created["graphId"]})
    doc = _json.loads(page["content"][0]["text"])
    assert isinstance(doc.get("capacity"), dict)
    assert "effectiveMaxConcurrent" in doc["capacity"]
    assert "reloadContract" in doc["capacity"]
    assert isinstance(doc.get("metrics"), dict)
    for key in ("outcome", "attemptCount", "retryCount", "readyCount"):
        assert key in doc["metrics"]


def test_bounded_status_text_includes_block_details_and_sheds_them_before_metrics() -> None:
    """Model-visible status keeps actionable block details unless the size cap forces shedding."""
    import json

    from one.core.agent_session import _bounded_graph_status_text

    failure_row = {
        "taskId": "report", "derived": "blocked_by_failure",
        "reason": "dependency_failed:bench", "predecessorTaskId": "bench",
        "rootCauseTaskId": "bench", "condition": "success",
    }
    condition_row = {
        "taskId": "cleanup", "derived": "blocked_by_condition",
        "reason": "condition_not_met:verify:success", "predecessorTaskId": "verify",
        "rootCauseTaskId": "verify", "condition": "success",
    }
    interrupted_row = {
        "taskId": "extra", "derived": "blocked_by_interrupted",
        "reason": "dependency_interrupted:merge", "predecessorTaskId": "merge",
        "rootCauseTaskId": "merge", "condition": "success",
    }
    compact = json.loads(_bounded_graph_status_text({
        "graphId": "graph-1",
        "metrics": {
            "blockedByFailure": 1,
            "blockedByInterrupted": 1,
            "blockedByCondition": 1,
            "blockedByFailureTasks": [failure_row],
            "blockedByInterruptedTasks": [interrupted_row],
            "blockedByConditionTasks": [condition_row],
        },
    }))
    assert compact["metrics"]["blockedByFailureTasks"][0]["rootCauseTaskId"] == "bench"
    assert compact["metrics"]["blockedByInterruptedTasks"][0]["rootCauseTaskId"] == "merge"
    assert compact["metrics"]["blockedByConditionTasks"][0]["predecessorTaskId"] == "verify"

    long_rows = [{
        "taskId": f"blocked-{index}-" + "t" * 60,
        "derived": "blocked_by_failure",
        "reason": "dependency_failed:" + "r" * 140,
        "predecessorTaskId": "predecessor-" + "p" * 120,
        "rootCauseTaskId": "root-" + "c" * 120,
        "condition": "success",
    } for index in range(8)]
    oversized = json.loads(_bounded_graph_status_text({
        "graphId": "graph-2",
        "states": {"task": {"derived": "blocked_by_failure", "reason": "dependency_failed"}},
        "dependencies": [{"taskId": "task", "dependsOn": "root", "condition": "success"}],
        "metrics": {
            "blockedByFailure": 8,
            "blockedByInterrupted": 8,
            "blockedByCondition": 8,
            "attemptCount": 24,
            "blockedByFailureTasks": long_rows,
            "blockedByInterruptedTasks": long_rows,
            "blockedByConditionTasks": long_rows,
        },
    }, limit=1200))
    assert oversized["textTruncated"] is True
    assert oversized["blockedTaskDetailsOmittedForSize"] is True
    assert oversized["metrics"]["blockedByFailure"] == 8
    assert oversized["metrics"]["blockedByInterrupted"] == 8
    assert oversized["metrics"]["blockedByCondition"] == 8
    assert "blockedByFailureTasks" not in oversized["metrics"]
    assert "blockedByInterruptedTasks" not in oversized["metrics"]
    assert "blockedByConditionTasks" not in oversized["metrics"]


def test_bounded_status_text_surfaces_file_conflicts_and_sheds_rows_before_counts() -> None:
    """Issue #109: stale-read/write-race rows reach Main Agent text and shed like detail."""
    import json

    from one.core.agent_session import _bounded_graph_status_text

    conflict = {
        "kind": "staleArtifactRead", "ref": "repo/seg.py", "reason": "stale_artifact:repo/seg.py",
        "readerTaskId": "audit", "readerAttemptId": "at-audit", "readSha256": "a" * 64, "readAt": 1450.0,
        "writerTaskId": "impl-seg", "writerAttemptId": "at-seg", "writtenSha256": "b" * 64,
        "writtenAt": 1610.0, "contentChanged": True, "concurrent": True, "unlinkedWriter": True,
        "parties": [{"taskId": "x", "attemptId": "at-x"}],
    }
    metrics = {
        "fileConflicts": [conflict], "fileConflictCount": 1, "staleArtifactReadCount": 1,
        "fileConflictKindCounts": {"staleArtifactRead": 1},
        "tasksAwaitingStaleArtifactWarning": ["report"],
        "fileConflictHint": "Findings about those paths are UNVERIFIED.",
    }
    compact = json.loads(_bounded_graph_status_text({"graphId": "graph-1", "metrics": dict(metrics)}))
    row = compact["metrics"]["fileConflicts"][0]
    assert row["ref"] == "repo/seg.py"
    assert row["reason"] == "stale_artifact:repo/seg.py"
    # Full digests never belong in status text: the prefix is enough to compare.
    assert row["readSha256"] == "a" * 16 and row["writtenSha256"] == "b" * 16
    assert row["unlinkedWriter"] is True and row["concurrent"] is True
    assert "parties" not in row
    assert compact["metrics"]["fileConflictCount"] == 1
    assert compact["metrics"]["fileConflictHint"]

    flooded = [{**conflict, "ref": f"repo/long/{index}-" + "p" * 150} for index in range(12)]
    oversized = json.loads(_bounded_graph_status_text({
        "graphId": "graph-2",
        "states": {"task": {"derived": "ready", "status": "pending"}},
        "metrics": {**metrics, "fileConflicts": flooded, "fileConflictCount": 12,
                    "staleArtifactReadCount": 12,
                    "fileConflictKindCounts": {"staleArtifactRead": 12}},
    }, limit=1400))
    assert oversized["textTruncated"] is True
    assert oversized["blockedTaskDetailsOmittedForSize"] is True
    assert "fileConflicts" not in oversized["metrics"]
    # The count and the hint survive: the Main Agent must still know a conflict exists.
    assert oversized["metrics"]["fileConflictCount"] == 12
    assert oversized["metrics"]["staleArtifactReadCount"] == 12
    assert oversized["metrics"]["fileConflictHint"]


@pytest.mark.asyncio
async def test_quickcheck_status_text_exposes_block_predecessor_and_root_cause(tmp_path: Path) -> None:
    """The actual task_graph_status tool text must carry block diagnostics to Main Agent."""
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskNode, TaskStatus
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "root", "title": "Root", "description": "root"},
            {"id": "middle", "title": "Middle", "description": "middle", "dependsOn": ["root"]},
            {"id": "leaf", "title": "Leaf", "description": "leaf", "dependsOn": ["middle"]},
        ],
    })
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None
    stored.tasks = tuple(
        TaskNode.from_dict({**task.to_dict(), "status": TaskStatus.FAILED.value})
        if task.task_id == "root" else task
        for task in stored.tasks
    )
    agent.session_manager.task_graph_store().save_graph(stored)

    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": created["graphId"]})
    document = _json.loads(status["content"][0]["text"])
    failures = document["metrics"]["blockedByFailureTasks"]
    middle = next(item for item in failures if item["taskId"] == "middle")
    leaf = next(item for item in failures if item["taskId"] == "leaf")
    assert middle["predecessorTaskId"] == "root"
    assert middle["rootCauseTaskId"] == "root"
    assert leaf["predecessorTaskId"] == "middle"
    assert leaf["rootCauseTaskId"] == "root"


@pytest.mark.asyncio
async def test_task_graph_status_surfaces_interrupted_predecessor_diagnostics(tmp_path: Path) -> None:
    import json as _json

    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskNode, TaskStatus
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "merge", "title": "Merge", "description": "merge"},
            {"id": "extra", "title": "Extra", "description": "extra", "dependsOn": ["merge"]},
            {"id": "tail", "title": "Tail", "description": "tail", "dependsOn": ["extra"]},
        ],
    })
    stored = load_task_graph(agent, created["graphId"])
    assert stored is not None
    stored.tasks = tuple(
        TaskNode.from_dict({
            **task.to_dict(),
            "status": TaskStatus.INTERRUPTED.value,
            "externalState": "unknown",
        }) if task.task_id == "merge" else task
        for task in stored.tasks
    )
    agent.session_manager.task_graph_store().save_graph(stored)

    status = await agent._execute_tool_by_name("task_graph_status", {"graphId": created["graphId"]})
    document = _json.loads(status["content"][0]["text"])
    assert document["metrics"]["blockedByInterrupted"] == 2
    rows = {item["taskId"]: item for item in document["metrics"]["blockedByInterruptedTasks"]}
    assert rows["extra"]["predecessorTaskId"] == "merge"
    assert rows["extra"]["rootCauseTaskId"] == "merge"
    assert rows["tail"]["predecessorTaskId"] == "extra"
    assert rows["tail"]["rootCauseTaskId"] == "merge"
    assert document["states"]["extra"]["derived"] == "blocked_by_interrupted"


@pytest.mark.asyncio
async def test_quickcheck_replan_rejects_silent_persisted_dependency_condition_change(tmp_path: Path) -> None:
    """Changing an existing edge condition is a visible refusal and persists no revision."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "a"},
            {"id": "b", "title": "B", "description": "b", "dependsOn": ["a"]},
        ],
    })
    graph_id = created["graphId"]
    before = load_task_graph(agent, graph_id)
    assert before is not None
    revision = before.revision

    repeated = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "dependencies": [{"taskId": "b", "dependsOn": "a", "condition": "success"}],
    })
    assert repeated["ok"] is True, repeated
    after_repeated = load_task_graph(agent, graph_id)
    assert after_repeated is not None
    assert after_repeated.task("b") is not None
    assert {(dep.task_id, dep.depends_on, dep.condition) for dep in after_repeated.dependencies} == {
        ("b", "a", "success"),
    }
    revision = after_repeated.revision

    refused = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "dependencies": [{"taskId": "b", "dependsOn": "a", "condition": "completed"}],
    })
    assert refused["ok"] is False
    assert refused["errorType"] == "InvalidTaskGraphReplan"
    assert "cannot change condition of existing dependency edge b -> a: success -> completed" in refused["error"]
    after_refusal = load_task_graph(agent, graph_id)
    assert after_refusal is not None
    assert after_refusal.revision == revision
    assert {(dep.task_id, dep.depends_on, dep.condition) for dep in after_refusal.dependencies} == {
        ("b", "a", "success"),
    }


@pytest.mark.asyncio
async def test_quickcheck_replan_update_tasks_depends_on_rewires_pending_task(tmp_path: Path) -> None:
    """Quickcheck gap: the tool schema advertises ``updateTasks.dependsOn``; a
    pending task without attempt history must be rewirable through it (D-002)
    instead of failing as 'unsupported fields'."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskAttempt, TaskNode, TaskStatus
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "do a"},
            {"id": "b", "title": "B", "description": "do b", "dependsOn": ["a"]},
            {"id": "c", "title": "C", "description": "do c"},
        ],
    })
    graph_id = created["graphId"]

    rewired = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "maxAttempts": 3, "timeoutSec": 600, "dependsOn": ["c"]}],
    })
    assert rewired["ok"] is True, rewired
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    assert {(dep.task_id, dep.depends_on, dep.condition) for dep in stored.dependencies} == {("b", "c", "success")}
    assert stored.task("b").max_attempts == 3 and stored.task("b").timeout_sec == 600

    # The rewritten edges keep the same static rejection as ``dependencies`` and
    # a rejection never persists a revision.
    revision_after_rewire = load_task_graph(agent, graph_id).revision
    bad_edge = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "dependsOn": ["nie-istnieje"]}],
    })
    assert bad_edge["ok"] is False and bad_edge["errorType"] == "InvalidTaskGraphReplan"
    assert "unknown dependency reference: b -> nie-istnieje" in bad_edge["error"]
    assert load_task_graph(agent, graph_id).revision == revision_after_rewire

    # Rewiring a task that already ran fails with the history-protection reason.
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    stored.tasks = tuple(
        TaskNode.from_dict({**task.to_dict(), "status": TaskStatus.INTERRUPTED.value,
                            "externalState": "known"}) if task.task_id == "b" else task
        for task in stored.tasks
    )
    stored.attempts = (*stored.attempts, TaskAttempt(
        "at-b1", "b", 1, status=TaskStatus.INTERRUPTED, external_state="known"))
    agent.session_manager.task_graph_store().save_graph(stored)
    blocked = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "dependsOn": ["a"]}],
    })
    assert blocked["ok"] is False and blocked["errorType"] == "InvalidTaskGraphReplan"
    assert "with attempt history" in blocked["error"] and "unsupported fields" not in blocked["error"]
    assert load_task_graph(agent, graph_id).revision == revision_after_rewire


@pytest.mark.asyncio
async def test_quickcheck_replan_rejects_duplicate_update_tasks_entries(tmp_path: Path) -> None:
    """One ``updateTasks`` entry per task id: a repeated entry is refused with a
    readable reason, persists no revision, and is never merged field-by-field."""
    from one.core.session_manager import SessionManager
    from one.core.task_graph_service import load_task_graph

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "task_graph_status", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [
            {"id": "a", "title": "A", "description": "do a"},
            {"id": "b", "title": "B", "description": "do b", "dependsOn": ["a"]},
            {"id": "c", "title": "C", "description": "do c"},
        ],
    })
    graph_id = created["graphId"]
    revision = load_task_graph(agent, graph_id).revision

    refused = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "maxAttempts": 3}, {"id": "b", "dependsOn": ["c"]}],
    })
    assert refused["ok"] is False and refused["errorType"] == "InvalidTaskGraphReplan"
    assert "duplicate update_tasks entry for task b" in refused["error"]
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    assert stored.revision == revision
    # Neither half was applied: no merge, no rewire, no new revision.
    assert {(dep.task_id, dep.depends_on) for dep in stored.dependencies} == {("b", "a")}
    assert stored.task("b").max_attempts == 1

    # Distinct task ids in one call stay accepted, rewire and field update together.
    accepted = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": graph_id, "execute": False,
        "updateTasks": [{"id": "b", "maxAttempts": 3, "dependsOn": ["c"]}, {"id": "c", "title": "C2"}],
    })
    assert accepted["ok"] is True, accepted
    stored = load_task_graph(agent, graph_id)
    assert stored is not None
    assert stored.revision == revision + 1
    assert {(dep.task_id, dep.depends_on) for dep in stored.dependencies} == {("b", "c")}
    assert stored.task("b").max_attempts == 3 and stored.task("c").title == "C2"


@pytest.mark.asyncio
async def test_replan_preflight_names_the_add_tasks_entry_the_caller_sent(tmp_path: Path) -> None:
    """Live test fix: a one-element addTasks list must not report a merged index.

    Before the fix the error read ``tasks[3] (probe2)`` for a graph that already
    held three tasks, pointing at a position the caller never sent.
    """
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a"},
                  {"id": "b", "title": "B", "description": "do b"},
                  {"id": "c", "title": "C", "description": "do c"}],
    })
    assert created["ok"] is True
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False,
        "addTasks": [
            {"id": "probe2", "title": "Probe", "description": "do probe", "tools": ["totally_fake_tool"]},
            {"id": "fine", "title": "Fine", "description": "do fine"},
        ],
    })
    assert outcome["ok"] is False and outcome["errorType"] == "InvalidTaskGraphReplan"
    assert "addTasks[0] (probe2): Unknown tools: totally_fake_tool" in outcome["error"]
    assert "tasks[3]" not in outcome["error"]
    assert "fine" not in outcome["error"]  # only the failing entry is named


@pytest.mark.asyncio
async def test_replan_preflight_names_the_update_tasks_entry_the_caller_sent(tmp_path: Path) -> None:
    """An updated pending task is named as updateTasks[i], not as a merged index."""
    from one.core.session_manager import SessionManager

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False,
        "tasks": [{"id": "a", "title": "A", "description": "do a"},
                  {"id": "b", "title": "B", "description": "do b"}],
    })
    assert created["ok"] is True
    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False,
        "updateTasks": [{"id": "b", "tools": ["not_a_real_tool"]}],
    })
    assert outcome["ok"] is False and outcome["errorType"] == "InvalidTaskGraphReplan"
    assert "updateTasks[0] (b): Unknown tools: not_a_real_tool" in outcome["error"]


@pytest.mark.asyncio
async def test_task_graph_create_reports_a_graph_max_concurrent_that_was_clamped(tmp_path: Path) -> None:
    """The session child limit overrides a graph ceiling; the response says so."""
    from one.core.session_manager import SessionManager
    from one.core.task_dispatcher import capacity_diagnostics

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    effective = capacity_diagnostics(agent)["effectiveMaxConcurrent"]
    assert effective >= 1

    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "maxConcurrent": effective + 7,
        "tasks": [{"id": "a", "title": "A", "description": "do a"}],
    })
    assert created["ok"] is True
    capacity = created["capacity"]
    assert capacity["requestedMaxConcurrent"] == effective + 7
    assert capacity["effectiveMaxConcurrent"] == effective
    assert "clamped" in capacity["note"]
    assert capacity["reloadContract"] == "next_session_or_run"

    honoured = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "maxConcurrent": 1,
        "tasks": [{"id": "b", "title": "B", "description": "do b"}],
    })
    assert honoured["ok"] is True
    assert "capacity" not in honoured  # nothing to explain


@pytest.mark.asyncio
async def test_task_graph_replan_reports_a_clamped_graph_max_concurrent(tmp_path: Path) -> None:
    """A replan that raises the graph ceiling past the session limit is explicit too."""
    from one.core.session_manager import SessionManager
    from one.core.task_dispatcher import capacity_diagnostics

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "task_graph_replan", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    effective = capacity_diagnostics(agent)["effectiveMaxConcurrent"]
    created = await agent._execute_tool_by_name("task_graph_create", {
        "execute": False, "tasks": [{"id": "a", "title": "A", "description": "do a"}],
    })
    assert created["ok"] is True and "capacity" not in created

    outcome = await agent._execute_tool_by_name("task_graph_replan", {
        "graphId": created["graphId"], "execute": False, "maxConcurrent": effective + 4,
    })
    assert outcome["ok"] is True
    assert outcome["capacity"]["requestedMaxConcurrent"] == effective + 4
    assert outcome["capacity"]["effectiveMaxConcurrent"] == effective


def test_graph_task_row_text_marks_a_completion_with_no_captured_effect() -> None:
    """``artifactCount: 0`` is stated; silence used to read as 'unknown'."""
    from one.core.agent_session import _graph_task_row_text

    silent = _graph_task_row_text({
        "taskId": "audit", "status": "completed", "resultSummary": "wrote the audit file",
        "attempts": [{"number": 1, "status": "completed", "artifacts": [], "externalEffects": []}],
    })
    assert silent["lastAttempt"]["artifactCount"] == 0
    assert silent["lastAttempt"]["effectCount"] == 0
    assert silent["lastAttempt"]["noCapturedArtifacts"] is True
    assert silent["lastAttempt"]["noCapturedEffects"] is True

    # The live `audit` node itself: two effecting `bash` calls, no artifact. The
    # counts stay separate and the artifact signal is not hidden by the effects.
    ran_but_wrote_nothing = _graph_task_row_text({
        "taskId": "audit", "status": "completed", "resultSummary": "RESULT findings=3",
        "attempts": [{"number": 1, "status": "completed", "artifacts": [],
                      "externalEffects": [{"tool": "bash", "status": "completed"},
                                          {"tool": "bash", "status": "completed"}]}],
    })
    assert ran_but_wrote_nothing["lastAttempt"]["artifactCount"] == 0
    assert ran_but_wrote_nothing["lastAttempt"]["effectCount"] == 2
    assert ran_but_wrote_nothing["lastAttempt"]["noCapturedArtifacts"] is True
    assert ran_but_wrote_nothing["lastAttempt"].get("noCapturedEffects") is None
    assert "sideEffects" not in ran_but_wrote_nothing["lastAttempt"]  # a closed attempt is not an unclosed one

    verified = _graph_task_row_text({
        "taskId": "impl", "status": "completed",
        "attempts": [{"number": 1, "status": "completed",
                      "artifacts": [{"kind": "file", "ref": "out/02.md"}],
                      "externalEffects": [{"tool": "write", "status": "completed"}]}],
    })
    assert verified["lastAttempt"]["artifactCount"] == 1
    assert verified["lastAttempt"]["effectCount"] == 1
    assert verified["lastAttempt"].get("noCapturedArtifacts") is None
    assert verified["lastAttempt"].get("noCapturedEffects") is None

    running = _graph_task_row_text({
        "taskId": "any", "status": "running",
        "attempts": [{"number": 1, "status": "running", "artifacts": [], "externalEffects": []}],
    })
    # An unfinished attempt has no verdict yet: no zero counts, no flag.
    assert running["lastAttempt"].get("artifactCount") is None
    assert running["lastAttempt"].get("noCapturedEffects") is None


def test_oversized_graph_summary_text_is_complete_json_with_the_contract_fields() -> None:
    """The size fallback shortens content, never the JSON syntax.

    The old fallback returned ``json.dumps(compact)[:limit]``, which could end
    inside a value: the text was unparseable and could drop ``capacity`` mid-word.
    """
    from one.core.agent_session import _bounded_graph_summary_text

    payload = {
        "ok": True,
        "graphId": "graph-" + ("a" * 9000),
        "revision": 29,
        "finished": True,
        "outcome": "success",
        "statusCounts": {"completed": 7},
        "capacity": {
            "requestedMaxConcurrent": 4,
            "effectiveMaxConcurrent": 2,
            "note": "the graph maxConcurrent ceiling was clamped to the session child-concurrency limit",
            "reloadContract": "next_session_or_run",
        },
        "tasks": [{"taskId": f"t{index}", "resultSummary": "x" * 4000} for index in range(64)],
        "metrics": {"attemptsWithSideEffects": [{"taskId": f"t{index}", "detail": "y" * 500} for index in range(30)]},
    }
    text = _bounded_graph_summary_text(payload, limit=1200)
    assert len(text) <= 1200
    doc = json.loads(text)  # never a sliced fragment
    assert doc["ok"] is True and doc["revision"] == 29
    assert doc["outcome"] == "success" and doc["finished"] is True
    assert doc["textTruncated"] is True
    # capacity survives, structurally intact, with shortened text if needed.
    assert doc["capacity"]["requestedMaxConcurrent"] == 4
    assert doc["capacity"]["effectiveMaxConcurrent"] == 2
    assert "maxConcurrent" in doc["capacity"]["note"]
    # An omitted optional field is stated, not silently missing.
    assert "metrics" not in doc
    assert "metrics" in doc["fieldsOmitted"]

    # A very small limit still yields parseable JSON that says what happened.
    tiny = json.loads(_bounded_graph_summary_text(payload, limit=90))
    assert tiny["textTruncated"] is True
    assert tiny["ok"] is True

    # An error payload keeps its errorType and a shortened error text.
    failure = json.loads(_bounded_graph_summary_text({
        "ok": False, "error": "boom " + ("z" * 9000), "errorType": "InvalidTaskGraphReplan",
        "tasks": [{"id": f"t{index}", "description": "d" * 3000} for index in range(40)],
    }, limit=600))
    assert failure["ok"] is False
    assert failure["errorType"] == "InvalidTaskGraphReplan"
    assert failure["error"].startswith("boom ") and len(failure["error"]) < 9005

    # Non-dict payloads are bounded too, and the wrapper stays valid JSON.
    listed = json.loads(_bounded_graph_summary_text(["w" * 9000] * 4, limit=400))
    assert listed["textTruncated"] is True and len(json.dumps(listed)) <= 400


def test_small_graph_summary_text_is_returned_verbatim() -> None:
    """Nothing is shortened while the payload already fits the limit."""
    from one.core.agent_session import _bounded_graph_summary_text

    payload = {"ok": True, "graphId": "g1", "revision": 3, "capacity": {"note": "kept whole"}}
    assert json.loads(_bounded_graph_summary_text(payload)) == payload
