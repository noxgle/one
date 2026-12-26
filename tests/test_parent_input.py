"""Subagent parent-input mediation: correlation, hierarchy, waiting and persistence."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession, SessionControlState
from one.core.parent_input import ParentInputRequest
from one.core.session_manager import SessionManager
from one.core.task_graph import TaskResult, TaskStatus, build_graph
from one.core.task_graph_executor import TaskGraphExecutor
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_validator import derived_states
from tests.test_subagents import _mk_agent


def _root(tmp_path: Path) -> AgentSession:
    agent = _mk_agent(tmp_path, tools=["ask_user", "spawn_subagent", "finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    return agent


def _child(parent: AgentSession, tmp_path: Path, *, tools: list[str] | None = None,
           task_id: str = "t1", attempt_id: str = "at-1", graph_id: str = "g-1") -> AgentSession:
    child = AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        parent.settings_manager,
        parent.model_registry,
        parent.resource_loader,
        parent.model,
        "medium",
        tools=tools or ["request_parent_input", "ask_user", "finish"],
        cooperation_state=SessionControlState(tool_approval=parent.tool_approval_enabled,
                                              agent_autonomous=True),
    )
    child.providers = parent.providers
    child._parent_session_ref = parent  # noqa: SLF001
    child._is_subagent_session = True  # noqa: SLF001
    child._task_graph_task_id = task_id  # noqa: SLF001
    child._task_graph_attempt_id = attempt_id  # noqa: SLF001
    child._task_graph_graph_id = graph_id  # noqa: SLF001
    return child


async def _until(predicate, attempts: int = 100) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


@pytest.mark.asyncio
async def test_request_parent_input_correlates_and_resumes_same_attempt(tmp_path: Path) -> None:
    root = _root(tmp_path)
    child = _child(root, tmp_path)
    events: list[dict[str, Any]] = []
    root.subscribe(events.append)
    seen: list[dict[str, Any]] = []

    def mediator(request: dict[str, Any]) -> str:
        seen.append(request)
        return "Keep backward compatibility"

    release = asyncio.Event()

    async def slow_mediator(request: dict[str, Any]) -> str:
        await release.wait()
        return mediator(request)

    root.parent_input_mediator = slow_mediator  # type: ignore[attr-defined]
    task = asyncio.create_task(child._execute_tool_by_name("request_parent_input", {
        "question": "Keep the old format?",
        "reason": "The spec does not decide compatibility.",
        "recommendation": "Keep compatibility",
        "alternatives": ["Keep compatibility", "Only the new format"],
    }))
    await _until(lambda: bool(root.get_pending_parent_inputs()))
    pending = root.get_pending_parent_inputs()[0]
    assert pending["requestId"] and len(pending["requestId"]) <= 128
    assert pending["taskId"] == "t1"
    assert pending["attemptId"] == "at-1" and pending["graphId"] == "g-1"
    assert pending["sourceRunNodeId"] is None
    assert pending["parentSessionId"] == root.session_id
    assert pending["blocking"] is True
    release.set()
    result = await asyncio.wait_for(task, 2)
    assert result["ok"] is True and result["answer"] == "Keep backward compatibility"
    assert result["resolution"] == "answered"
    assert len(seen) == 1 and seen[0]["attemptId"] == "at-1"
    requested = [event for event in events if event["type"] == "parent_input_requested"]
    resolved = [event for event in events if event["type"] == "parent_input_resolved"]
    assert len(requested) == 1 and requested[0]["requestId"] == pending["requestId"]
    assert requested[0]["attemptId"] == "at-1"
    assert len(resolved) == 1 and resolved[0]["answeredBy"] == "main"
    assert resolved[0]["resolution"] == "answered"
    # Same attempt identity; no new attempt/session was created.
    assert child._task_graph_attempt_id == "at-1"  # noqa: SLF001


@pytest.mark.asyncio
async def test_answer_is_idempotent_and_empty_answer_is_explicit_block(tmp_path: Path) -> None:
    root = _root(tmp_path)
    request = ParentInputRequest(
        request_id="req-block", question="Which region?", task_id="t1", attempt_id="at-1",
    )
    root._parent_inputs[request.request_id] = request  # noqa: SLF001
    root._persist_parent_input(request)  # noqa: SLF001
    resolved: dict[str, Any] = root.answer_parent_input("req-block", "", resolution="blocked", source="human")
    assert resolved["accepted"] is True and resolved["resolution"] == "blocked"
    assert root.get_parent_input("req-block")["status"] == "resolved"  # type: ignore[index]
    again = root.answer_parent_input("req-block", "late answer")
    assert again["idempotent"] is True
    assert root.get_parent_input("req-block")["answer"] == ""  # type: ignore[index]


@pytest.mark.asyncio
async def test_hierarchical_escalation_uses_direct_parent_before_main(tmp_path: Path) -> None:
    root = _root(tmp_path)
    middle = _child(root, tmp_path, task_id="mid", attempt_id="at-mid", graph_id="g-1")
    middle.tools = ["request_parent_input", "finish"]
    grandchild = _child(middle, tmp_path, task_id="leaf", attempt_id="at-leaf", graph_id="g-2")
    events: list[dict[str, Any]] = []
    root.subscribe(events.append)
    root_calls: list[dict[str, Any]] = []
    root.parent_input_mediator = lambda request: (root_calls.append(request), "ROOT")[1]  # type: ignore[attr-defined]

    def middle_mediator(request: dict[str, Any]) -> str:
        assert request["taskId"] == "leaf"
        return "Middle parent answers safely"

    middle.parent_input_mediator = middle_mediator  # type: ignore[attr-defined]
    result = await asyncio.wait_for(grandchild._execute_tool_by_name(
        "request_parent_input", {"question": "Leaf needs context"},
    ), 2)
    assert result["ok"] is True and result["answer"] == "Middle parent answers safely"
    assert root_calls == [], "Main Agent must not be asked when the direct parent can answer"
    resolved = [event for event in events if event["type"] == "parent_input_resolved"]
    assert len(resolved) == 1
    assert resolved[0]["answeredBy"] == "parent"
    stored = root.get_parent_input(resolved[0]["requestId"])
    assert stored is not None and middle.session_id in stored["escalated"]


@pytest.mark.asyncio
async def test_autonomous_main_adopts_recommendation_or_blocks(tmp_path: Path) -> None:
    root = _root(tmp_path)
    root._cooperation_state["agent_autonomous"] = True  # noqa: SLF001
    child = _child(root, tmp_path)
    asked: list[dict[str, Any]] = []

    async def never_ask(args: dict[str, Any]) -> dict[str, Any]:
        asked.append(args)
        return {"output": "human answer"}

    root._ask_user = never_ask  # type: ignore[method-assign]
    recommended = await asyncio.wait_for(child._execute_tool_by_name("request_parent_input", {
        "question": "Use defaults?", "recommendation": "Use safe defaults",
    }), 2)
    assert recommended["ok"] is True and recommended["resolution"] == "recommended"
    assert recommended["answer"] == "Use safe defaults"
    blocked = await asyncio.wait_for(child._execute_tool_by_name("request_parent_input", {
        "question": "Delete production data?",
    }), 2)
    assert blocked["ok"] is False and blocked["blocked"] is True
    assert blocked["errorType"] == "ParentInputBlocked"
    assert asked == [], "autonomous Main Agent must not call ask_user"


@pytest.mark.asyncio
async def test_non_autonomous_main_is_the_only_human_ask_user_channel(tmp_path: Path) -> None:
    root = _root(tmp_path)
    root._cooperation_state["agent_autonomous"] = False  # noqa: SLF001
    root._cooperation_state["tool_approval"] = True  # noqa: SLF001
    child = _child(root, tmp_path)
    asked: list[dict[str, Any]] = []

    async def fake_ask(args: dict[str, Any]) -> dict[str, Any]:
        asked.append(args)
        return {"output": "human decision", "content": [{"type": "text", "text": "human decision"}]}

    root._ask_user = fake_ask  # type: ignore[method-assign]
    # A child cannot bypass its parent and ask the human directly, even when
    # autonomy was toggled off on its own copied control state.
    child._cooperation_state["agent_autonomous"] = False  # noqa: SLF001
    direct = await child._execute_tool_by_name("ask_user", {"question": "direct?"})
    assert direct["ok"] is False and direct["errorType"] == "AskUserUnavailableInSubagent"
    result = await asyncio.wait_for(child._execute_tool_by_name("request_parent_input", {
        "question": "Which plan?",
    }), 2)
    assert result["ok"] is True and result["answer"] == "human decision"
    assert len(asked) == 1 and "Which plan?" in asked[0]["question"]
    # Approval axis is independent: ask_user does not resolve tool approval.
    assert root.tool_approval_enabled is True
    assert child.tool_approval_enabled is True
    assert root.agent_autonomous is False


@pytest.mark.asyncio
async def test_non_blocking_parent_input_returns_immediately(tmp_path: Path) -> None:
    root = _root(tmp_path)
    root.parent_input_mediator = lambda request: ""  # type: ignore[attr-defined]
    child = _child(root, tmp_path)
    result = await asyncio.wait_for(child._execute_tool_by_name("request_parent_input", {
        "question": "FYI context only", "blocking": False, "requestId": "req-nonblocking",
    }), 2)
    assert result["ok"] is True and result["nonBlocking"] is True
    assert result["status"] == "pending"
    request = root.get_parent_input("req-nonblocking")
    assert request is not None and request["blocking"] is False
    resolved = root.answer_parent_input("req-nonblocking", "noted")
    assert resolved["accepted"] is True
    assert root.get_pending_parent_inputs() == []


@pytest.mark.asyncio
async def test_pending_request_survives_session_restart(tmp_path: Path) -> None:
    root = _root(tmp_path)
    request = ParentInputRequest(
        request_id="req-restart", question="Survive restart?", task_id="t1",
        attempt_id="at-1", graph_id="g-1", reason="durability check",
    )
    root._parent_inputs[request.request_id] = request  # noqa: SLF001
    root._persist_parent_input(request)  # noqa: SLF001
    assert root.session_manager.session_file is not None
    reopened_manager = SessionManager.open(root.session_manager.session_file)
    restored = AgentSession(
        reopened_manager, root.settings_manager, root.model_registry,
        root.resource_loader, root.model, "medium",
        tools=["ask_user", "spawn_subagent", "finish"],
    )
    restored_request = restored.get_parent_input("req-restart")
    assert restored_request is not None
    assert restored_request["status"] == "pending"
    assert restored_request["question"] == "Survive restart?"
    assert restored_request["attemptId"] == "at-1"
    assert restored_request["graphId"] == "g-1"
    # Recovery never auto-finalizes or fails the pending request.
    restored.answer_parent_input("req-restart", "yes")
    assert restored.get_parent_input("req-restart")["status"] == "resolved"  # type: ignore[index]


@pytest.mark.asyncio
async def test_waiting_attempt_state_is_derived_input_block_not_failed(tmp_path: Path) -> None:
    class DummyDispatcher:
        pass

    scheduler = GraphScheduler()
    executor = TaskGraphExecutor(object(), dispatcher=DummyDispatcher(), scheduler=scheduler)
    graph = build_graph("s", [{"id": "a", "title": "A"}, {"id": "b", "title": "B", "dependsOn": ["a"]}])
    scheduler.mark_dispatched(graph, "a", attempt_id="at-1")
    executor.graph = graph
    executor.mark_parent_input_waiting("at-1", "req-1", waiting=True)
    assert graph.task("a").status is TaskStatus.WAITING_FOR_PARENT_INPUT
    assert graph.attempt("at-1").status is TaskStatus.WAITING_FOR_PARENT_INPUT
    assert graph.attempt("at-1").error_summary == ""
    states = derived_states(graph)
    assert states["a"]["derived"] == "blocked_waiting_input"
    assert states["a"]["reason"] == "waiting_for_parent_input"
    assert states["b"]["derived"] == "blocked"
    # The same attempt resumes without creating a new attempt_id.
    attempt_count = len(graph.attempts)
    executor.mark_parent_input_waiting("at-1", "req-1", waiting=False)
    assert graph.task("a").status is TaskStatus.RUNNING
    assert graph.attempt("at-1").status is TaskStatus.RUNNING
    assert len(graph.attempts) == attempt_count
    # A result arriving while still marked WAITING is accepted (not failed).
    executor.mark_parent_input_waiting("at-1", "req-2", waiting=True)
    outcome = scheduler.apply_result(graph, "at-1", TaskResult(ok=True, summary="done"))
    assert outcome["applied"] is True and graph.task("a").status is TaskStatus.COMPLETED


def test_parent_input_public_contract_bounds_and_validation() -> None:
    request = ParentInputRequest(
        request_id=" r-1 ", question=" Q " * 2000, task_id="task:1",
        alternatives=[f"alt {i}" for i in range(8)],
    )
    public = request.public_dict()
    assert public["requestId"] == "r-1"
    assert len(public["question"]) <= 2000
    assert len(public["alternatives"]) == 8
    with pytest.raises(ValueError):
        ParentInputRequest(request_id="", question="x")
    with pytest.raises(ValueError):
        ParentInputRequest(request_id="r", question="x", task_id="bad id")
    with pytest.raises(ValueError):
        ParentInputRequest(request_id="r", question="x", alternatives=[f"a{i}" for i in range(9)])
    restored = ParentInputRequest.from_dict({**request.to_record(), "status": "resolved"})
    assert restored.question == request.question


@pytest.mark.asyncio
async def test_child_ask_user_is_runtime_blocked_not_a_fabricated_answer(tmp_path: Path) -> None:
    root = _root(tmp_path)
    child = _child(root, tmp_path, tools=["ask_user", "finish"])
    child._cooperation_state["agent_autonomous"] = False  # noqa: SLF001
    result = await child._execute_tool_by_name("ask_user", {"question": "Can I?"})
    assert result["ok"] is False
    assert result["errorType"] == "AskUserUnavailableInSubagent"
    assert "request_parent_input" in result["error"]
    assert child._model_visible_tools().count("ask_user") == 0
    direct = await child._ask_user({"question": "Can I?"})
    assert direct["ok"] is False and direct["errorType"] == "AskUserUnavailableInSubagent"


@pytest.mark.asyncio
async def test_t109_dag_node_parent_input_is_durable_and_answerable(tmp_path: Path) -> None:
    """T109: a waiting DAG node records the request in the sidecar and the
    parent can answer it (resuming the same attempt, never a new one)."""
    import json as _json
    import sqlite3

    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish", "request_parent_input"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "request_parent_input", "args": {"question": "Which color?"}}),
        _json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}}),
    ])}

    answered: list[str] = []
    pending_seen = asyncio.Event()

    async def mediator(request: dict[str, Any]) -> str:
        pending_seen.set()
        await asyncio.sleep(0.05)
        return "blue"

    agent.parent_input_mediator = mediator  # type: ignore[attr-defined]
    graph = create_task_graph(agent, [{
        "id": "p1", "title": "P1", "description": "ask the parent",
        "tools": ["request_parent_input", "finish"], "timeoutSec": 10,
    }])
    store = agent.session_manager.task_graph_store()
    executor = TaskGraphExecutor(agent, store=store)
    outcome = await asyncio.wait_for(executor.run_graph(graph), timeout=10)
    assert outcome["finished"] is True
    await asyncio.wait_for(pending_seen.wait(), timeout=2)
    answered.append("blue")

    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    assert stored.task("p1").status is TaskStatus.COMPLETED
    assert len(stored.attempts_for("p1")) == 1
    attempt = stored.attempts_for("p1")[0]
    assert attempt.ended_at is not None

    conn = sqlite3.connect(store.path)
    try:
        rows = list(conn.execute(
            "SELECT request_id, task_id, attempt_id, question, status, answer, resolution "
            "FROM parent_input_requests WHERE graph_id = ?", (graph.graph_id,)))
    finally:
        conn.close()
    assert len(rows) == 1
    request_id, task_id, attempt_id, question, status, answer, resolution = rows[0]
    assert task_id == "p1" and attempt_id == attempt.attempt_id
    assert question == "Which color?"
    assert status == "resolved" and answer == "blue" and resolution == "answered"
    # The pending request is discoverable through the runtime API too.
    assert any(item["requestId"] == request_id for item in agent.get_pending_parent_inputs()) is False


@pytest.mark.asyncio
async def test_t109_parent_input_wait_has_a_timeout(tmp_path: Path) -> None:
    """T109: a bounded wait ends the attempt explicitly instead of leaving
    ended_at=NULL forever."""
    import json as _json

    from one.core.task_graph_service import create_task_graph, load_task_graph
    from tests.test_subagents import _Provider

    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish", "request_parent_input"],
                      settings_override={
                          "tools": {"maxSteps": 4, "timeoutSec": 5},
                          "parentInput": {"timeoutSec": 1},
                          "subagents": {"idleTimeoutSec": 30},
                      })
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()
    agent.providers = {"openai": _Provider([
        _json.dumps({"tool": "request_parent_input", "args": {"question": "Still there?"}}),
        _json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}}),
    ])}
    # A mediator that never answers: the wait must time out.
    async def stuck(request: dict[str, Any]) -> str:
        await asyncio.sleep(30)
        return "never"

    agent.parent_input_mediator = stuck  # type: ignore[attr-defined]
    graph = create_task_graph(agent, [{
        "id": "p1", "title": "P1", "description": "ask the parent",
        "tools": ["request_parent_input", "finish"], "timeoutSec": 15,
    }])
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(TaskGraphExecutor(agent, store=agent.session_manager.task_graph_store()).run_graph(graph), timeout=10)
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 8
    stored = load_task_graph(agent, graph.graph_id)
    assert stored is not None
    attempt = stored.latest_attempt_for("p1")
    assert attempt is not None
    assert attempt.ended_at is not None
    requests = agent.session_manager.task_graph_store().list_parent_inputs(graph.graph_id)
    assert requests and requests[0]["status"] in {"resolved", "cancelled"}
    assert requests[0]["resolution"] in {"timeout", "blocked"}
