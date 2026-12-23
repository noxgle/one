"""Phase 0 baseline: existing spawn_subagent lifecycle contracts before TaskDispatcher."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from one.core.run_context import NodeState, RunContext, RunLimits
from tests.test_subagents import _mk_agent, _Provider


def _tool(name: str, **args: Any) -> str:
    return json.dumps({"tool": name, "args": args})


@pytest.mark.asyncio
async def test_spawn_subagent_single_records_run_node_and_monitor(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([
        _tool("spawn_subagent", task="child one"),
        _tool("finish", summary="child done", goal_success=True),
        _tool("finish", summary="parent done", goal_success=True),
    ])}
    await agent.prompt("go")
    context = agent._last_run_context
    assert context is not None
    nodes = list(context._nodes.values())
    assert len(nodes) == 2
    assert nodes[1].depth == 1
    assert all(node.state == NodeState.COMPLETED for node in nodes)
    children = agent.subagent_monitor.snapshot()["children"]
    assert len(children) == 1
    assert children[0]["status"] == "completed"
    assert children[0]["outputTail"] == "child done"


@pytest.mark.asyncio
async def test_spawn_subagent_tasks_registers_two_run_nodes(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([
        _tool("spawn_subagent", tasks=["left", "right"]),
        _tool("finish", summary="left done", goal_success=True),
        _tool("finish", summary="right done", goal_success=True),
        _tool("finish", summary="parent done", goal_success=True),
    ])}
    await agent.prompt("go")
    context = agent._last_run_context
    assert context is not None
    assert sum(1 for n in context._nodes.values() if n.depth == 1) == 2
    assert len(agent.subagent_monitor.snapshot()["children"]) == 2


@pytest.mark.asyncio
async def test_spawn_subagent_failure_is_reported_without_success(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["spawn_subagent", "finish"])
    agent.providers = {"openai": _Provider([
        _tool("spawn_subagent", task="failing child"),
        "not a finish call",
        "still not a finish call",
        _tool("finish", summary="parent done", goal_success=True),
    ])}
    from one.core.settings_manager import SettingsManager
    agent.settings_manager = SettingsManager.in_memory({"tools": {"maxSteps": 2, "timeoutSec": 5}})
    await agent._run_subagent("failing child", agent.model, ["finish"], 0)
    children = agent.subagent_monitor.snapshot()["children"]
    assert children[-1]["status"] == "failed"
    assert children[-1]["status"] != "completed"
    assert "error" in children[-1]


@pytest.mark.asyncio
async def test_run_context_registration_rejects_duplicate_and_maps_session() -> None:
    context = RunContext("root", RunLimits(max_active_subagents=2))
    first = context.register(context.root_id, "session-a", node_id="node-a")
    assert first.session_id == "session-a"
    assert first.node_id == "node-a"
    with pytest.raises(ValueError, match="duplicate"):
        context.register(context.root_id, "session-b", node_id="node-a")
    with pytest.raises(ValueError, match="limit"):
        context.register_batch(context.root_id, [("s1", None), ("s2", None)])
