"""Cross-mode activation contracts for tool approval and agent autonomy."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager


class _Loader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a coding agent."


class _Provider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0

    async def chat(
        self, api_key: str, model: str, messages: list[dict[str, Any]], thinking_level: str,
        headers: dict[str, str] | None = None, **_: Any,
    ) -> Any:
        from one.providers.base import ChatResult

        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _Host:
    def __init__(self, session: AgentSession) -> None:
        self.session = session

    async def dispose(self) -> None:
        return None


def _agent(
    tmp_path: Path,
    settings: dict[str, Any],
    *,
    tools: list[str] | None = None,
    responses: list[str] | None = None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)),
        SettingsManager.in_memory({"tools": {"maxSteps": 4}, **settings}),
        registry,
        _Loader(),
        model,
        "medium",
        tools=tools or ["bash", "finish"],
    )
    if responses:
        agent.providers = {"openai": _Provider(responses)}  # type: ignore[assignment]
    return agent


@pytest.mark.asyncio
async def test_configured_approval_is_fail_closed_in_every_direct_call(tmp_path: Path):
    agent = _agent(tmp_path, {"tools": {"approval": True}})
    assert agent.tool_approval_enabled is True
    assert agent.approval_callback is None
    target = tmp_path / "gated.txt"

    result = await agent._run_tool_call("bash", {"command": f"echo gated > {target}"})
    assert result["ok"] is False
    assert result["errorType"] == "ApprovalUnavailable"
    assert not target.exists()


@pytest.mark.asyncio
async def test_transport_binding_never_changes_axes(tmp_path: Path):
    agent = _agent(tmp_path, {})
    agent.set_tool_approval_enabled(True)

    async def deny(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return False, "no"

    agent.bind_approval_callback(deny)
    assert agent.tool_approval_enabled is True
    assert agent.agent_autonomous is True

    agent.bind_approval_callback(None)
    assert agent.tool_approval_enabled is True
    assert agent.agent_autonomous is True


@pytest.mark.asyncio
async def test_autonomy_axis_releases_questions_and_hides_ask_user(tmp_path: Path):
    agent = _agent(tmp_path, {"agent": {"autonomous": False}}, tools=["ask_user", "finish"])
    assert agent.agent_autonomous is False
    assert "ask_user" in agent._model_visible_tools()

    task = asyncio.create_task(agent._ask_user({"question": "continue?"}))
    await asyncio.sleep(0)
    assert agent.get_pending_questions()

    agent.set_agent_autonomous(True)
    result = await task
    assert result["output"]
    assert agent.get_pending_questions() == []
    assert "ask_user" not in agent._model_visible_tools()
    # Approval stayed untouched by the autonomy toggle.
    assert agent.tool_approval_enabled is False


@pytest.mark.asyncio
async def test_print_mode_json_keeps_stdout_valid_with_approval_channel(tmp_path: Path, capsys):
    from one.modes.print_mode import run_print_mode

    agent = _agent(
        tmp_path,
        {"tools": {"approval": True}, "agent": {"autonomous": True}},
        responses=[
            f'{{"tool":"bash","args":{{"command":"echo blocked > {tmp_path / "json.txt"}"}}}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
        ],
    )
    code = await run_print_mode(_Host(agent), {"mode": "json", "messages": ["go"]})
    captured = capsys.readouterr()
    assert code == 0
    assert not (tmp_path / "json.txt").exists()
    # stdout is the machine-readable session document, not a prompt.
    payload = json.loads(captured.out.strip().splitlines()[-1])
    assert "messages" in payload and "run" in payload


@pytest.mark.asyncio
async def test_detached_host_accepts_structured_answers_and_snapshot_questions(tmp_path: Path):
    from one.core.tui_runtime_host import TuiRuntimeHost

    agent = _agent(tmp_path, {"agent": {"autonomous": False}}, tools=["ask_user", "finish"])
    host = TuiRuntimeHost(_Host(agent), None)  # type: ignore[arg-type]
    try:
        task = asyncio.create_task(
            agent._ask_user(
                {"questions": [{"question": "A?", "recommendation": "yes", "recommendation_reason": "r"}]}
            )
        )
        await asyncio.sleep(0)
        snapshot = await host.snapshot()
        pending = snapshot["questions"][0]
        assert pending["legacy"] is False
        assert pending["questions"][0]["recommendation"] == "yes"

        payload = {
            "answers": [{"questionId": pending["questions"][0]["id"], "answer": "no", "recommended_answer": "yes"}],
            "additional_text": "own words",
        }
        result = await host.answer_question(pending["id"], payload, snapshot["epoch"])
        assert result["accepted"] is True
        assert "own words" in (await task)["output"]
    finally:
        await host.dispose()


@pytest.mark.asyncio
async def test_rpc_reports_effective_axes_including_flags(tmp_path: Path):
    import builtins
    import contextlib
    import io

    from one.cli.main import _apply_control_overrides
    from one.modes.rpc_mode import run_rpc_mode

    agent = _agent(tmp_path, {"tools": {"approval": False}})
    _apply_control_overrides(agent, True, False, None)

    feed = iter([
        json.dumps({"type": "get_tool_approval", "id": "1"}),
        json.dumps({"type": "get_agent_autonomy", "id": "2"}),
    ])

    def fake_input(*_args: Any) -> str:
        try:
            return next(feed)
        except StopIteration:
            raise EOFError from None

    original = builtins.input
    builtins.input = fake_input
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            await asyncio.wait_for(run_rpc_mode(_Host(agent)), timeout=5)  # type: ignore[arg-type]
    finally:
        builtins.input = original

    responses = [json.loads(line) for line in buf.getvalue().splitlines() if line.startswith("{")]
    approval = next(r for r in responses if r.get("command") == "get_tool_approval")
    autonomy = next(r for r in responses if r.get("command") == "get_agent_autonomy")
    assert approval["data"]["enabled"] is True
    assert approval["data"]["agentAutonomous"] is False
    assert autonomy["data"]["enabled"] is False
    # RPC itself is the approval channel, so an armed gate is bound to it.
    assert agent.approval_callback is not None
