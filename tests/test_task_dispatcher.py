"""TaskDispatcher contracts: static preflight (T090) and capacity diagnostics (T092)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path

import pytest

from one.core.task_dispatcher import TaskDispatcher, capacity_diagnostics, validate_task_spec
from one.core.task_graph import TaskNode
from tests.test_subagents import _mk_agent


def _task(**overrides: object) -> TaskNode:
    payload: dict[str, object] = {"task_id": "a", "title": "A", "description": "write out/a.txt"}
    payload.update(overrides)
    return TaskNode(**payload)  # type: ignore[arg-type]


def test_validate_task_spec_requires_description_and_known_active_tools(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "bash", "finish"])
    validate_task_spec(agent, _task())
    with pytest.raises(ValueError, match="non-empty description"):
        validate_task_spec(agent, _task(description="   "))
    with pytest.raises(ValueError, match="Unknown tools: nope"):
        validate_task_spec(agent, _task(tools=("nope",)))
    # A globally known tool that this session does not expose is static-rejected.
    with pytest.raises(ValueError, match="outside the parent tool set: read"):
        validate_task_spec(agent, _task(tools=("read",)))
    validate_task_spec(agent, _task(tools=("bash",)))
    with pytest.raises(ValueError, match="must not be empty"):
        validate_task_spec(agent, _task(tools=()))


def test_validate_task_spec_rejects_bad_preset_model_and_mcp_server(tmp_path: Path) -> None:
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "finish"])
    with pytest.raises(ValueError, match="Invalid preset"):
        validate_task_spec(agent, _task(preset="does-not-exist"))
    with pytest.raises(ValueError, match="Model is invalid"):
        validate_task_spec(agent, _task(model="not-a-provider-model"))
    with pytest.raises(ValueError, match="Unknown MCP servers: ghost"):
        validate_task_spec(agent, _task(mcp_servers=("ghost",)))


def test_validate_task_spec_is_independent_of_child_session_creation(tmp_path: Path) -> None:
    """Preflight never allocates a child session or touches the provider."""
    agent = _mk_agent(tmp_path, tools=["task_graph_create", "bash", "finish"])
    before = list(agent.session_manager.session_dir.iterdir()) if agent.session_manager.session_dir else []
    validate_task_spec(agent, _task(tools=("bash",)))
    after = list(agent.session_manager.session_dir.iterdir()) if agent.session_manager.session_dir else []
    assert before == after


@pytest.mark.asyncio
async def test_capacity_diagnostics_reports_min_of_settings_and_run_limit(tmp_path: Path) -> None:
    from one.core.run_context import RunContext, RunLimits

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 4},
    })
    dispatcher = TaskDispatcher(agent)
    plain = dispatcher.capacity_diagnostics()
    assert plain["settingsMaxConcurrent"] == 4
    assert plain["configuredMaxConcurrent"] == 4
    assert plain["runMaxActiveSubagents"] == 0  # no RunContext → no extra ceiling
    assert plain["effectiveMaxConcurrent"] == 4
    assert plain["reloadContract"] == "next_session_or_run"
    assert plain["configurationReloadedAt"] and plain["configurationReloadedAt"].endswith("Z")

    context = RunContext("session-1", RunLimits(max_active_subagents=2))
    agent._run_context = context
    diagnostics = dispatcher.capacity_diagnostics()
    assert diagnostics["configuredMaxConcurrent"] == 4
    assert diagnostics["runMaxActiveSubagents"] == 2
    assert diagnostics["effectiveMaxConcurrent"] == 2
    assert dispatcher.capacity_limit() == 2
    assert capacity_diagnostics(agent)["effectiveMaxConcurrent"] == 2


@pytest.mark.asyncio
async def test_capacity_diagnostics_zero_run_limit_means_unlimited(tmp_path: Path) -> None:
    from one.core.run_context import RunContext, RunLimits

    agent = _mk_agent(tmp_path, settings_override={
        "tools": {"maxSteps": 4, "timeoutSec": 5},
        "subagents": {"maxConcurrent": 3},
    })
    agent._run_context = RunContext("session-1", RunLimits(max_active_subagents=0))
    diagnostics = TaskDispatcher(agent).capacity_diagnostics()
    assert diagnostics["runMaxActiveSubagents"] == 0
    assert diagnostics["effectiveMaxConcurrent"] == 3


def test_settings_write_after_load_is_reported_without_mutating_live_manager(tmp_path: Path) -> None:
    """T092: a settings.json change by another process applies next session/run."""
    from one.core.settings_manager import SettingsManager

    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    settings_path = agent_dir / "settings.json"
    settings_path.write_text(json.dumps({"subagents": {"maxConcurrent": 2}}), encoding="utf-8")
    manager = SettingsManager(str(tmp_path), str(agent_dir))
    assert manager.get_subagents_max_concurrent() == 2
    agent = _mk_agent(tmp_path, settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}})
    agent.settings_manager = manager
    before = TaskDispatcher(agent).capacity_diagnostics()
    assert before["configuredMaxConcurrent"] == 2
    assert before["settingsFileChangedAfterLoad"] is False
    # Another process writes a new value (mtime moved forward explicitly to avoid
    # filesystem timestamp granularity in the test).
    settings_path.write_text(json.dumps({"subagents": {"maxConcurrent": 4}}), encoding="utf-8")
    import os

    stat = settings_path.stat()
    os.utime(settings_path, (stat.st_atime, stat.st_mtime + 5))
    after = TaskDispatcher(agent).capacity_diagnostics()
    assert after["configuredMaxConcurrent"] == 2  # live manager unchanged: no reload mid-session
    assert after["settingsFileChangedAfterLoad"] is True
    # A fresh manager (next session) picks the new value up.
    relabeled = SettingsManager(str(tmp_path), str(agent_dir))
    assert relabeled.get_subagents_max_concurrent() == 4


@pytest.mark.asyncio
async def test_capacity_refusal_in_execute_task_is_typed_and_consumes_no_budget(tmp_path: Path) -> None:
    """T094: RunContext capacity exhaustion is an admission refusal, not a task failure."""
    from one.core.run_context import RunContext, RunLimits
    from one.core.session_manager import SessionManager
    from one.core.task_graph import TaskNode

    agent = _mk_agent(tmp_path, tools=["finish"])
    agent.session_manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent.session_manager.append_message({"role": "user", "content": "seed"})
    agent.session_manager.ensure_run_session()

    context = RunContext("s", RunLimits(max_active_subagents=1))
    context.register(context._root_id, "other-session")
    agent._run_context = context
    agent._run_node_id = context._root_id
    dispatcher = TaskDispatcher(agent)
    node = TaskNode("a", "A", description="do a", tools=("finish",))
    result = await dispatcher.execute_task(node, graph_id="g", revision=1, attempt_id="at-a1")
    assert result.ok is False and result.error_type == "RunCapacityExceeded"
    assert result.external_state == "none"
