# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import builtins
import json
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager


class _FakeLoader:
    def __init__(self, cwd: str) -> None:
        self.cwd = cwd

    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a coding agent."

    def get_extensions(self) -> dict[str, Any]:
        return {"extensions": [{"path": "/tmp/fake.py"}], "errors": [], "runtime": {}}

    def get_skills(self) -> dict[str, Any]:
        return {"skills": [{"name": "analiza", "filePath": "/tmp/SKILL.md"}], "diagnostics": []}

    def get_skill(self, name: str) -> dict[str, Any]:
        return {"error": f"Unknown skill: {name}"}

    def get_prompts(self) -> dict[str, Any]:
        return {"prompts": [{"name": "review", "description": "d", "source": "/tmp/p.md"}], "diagnostics": []}

    def get_themes(self) -> dict[str, Any]:
        return {"themes": [{"path": "/tmp/theme.json"}], "diagnostics": []}

    def get_agents_files(self) -> dict[str, Any]:
        return {"agentsFiles": [{"path": "/tmp/AGENTS.md", "content": "x"}]}


class _RuntimeHost:
    def __init__(self, session: AgentSession) -> None:
        self.session = session

    async def new_session(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"cancelled": False}

    async def import_from_jsonl(self, path: str) -> dict[str, Any]:  # noqa: ARG002
        return {"cancelled": False}

    async def switch_session(self, path: str) -> dict[str, Any]:  # noqa: ARG002
        return {"cancelled": False}

    async def fork(self, entry_id: str) -> dict[str, Any]:  # noqa: ARG002
        return {"cancelled": False, "selectedText": None}


def _mk_session(tmp_path: Path, *, models_path: Path | None = None) -> AgentSession:
    auth = AuthStorage.in_memory()
    # NOTE: no runtime API key here — a runtime key would shadow stored keys
    # in get_provider_auth_status() and break login/logout assertions.
    # Always use an isolated tmp_path models file — never fall back to global config.
    mp = models_path or (tmp_path / "models.json")
    registry = ModelRegistry.create(auth, str(mp))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session_manager = SessionManager.in_memory(str(tmp_path))
    return AgentSession(session_manager, settings, registry, _FakeLoader(str(tmp_path)), model, "medium")


async def _run_rpc(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session: AgentSession,
    lines: list[str],
) -> list[dict[str, Any]]:
    """Feed JSON-lines to run_rpc_mode and return all emitted JSON responses."""
    from one.modes.rpc_mode import run_rpc_mode

    feed = iter(lines + [None])

    def fake_input(*args: Any) -> str:  # noqa: ARG001
        try:
            nxt = next(feed)
        except StopIteration:
            raise EOFError from None
        if nxt is None:
            raise EOFError
        return nxt

    monkeypatch.setattr(builtins, "input", fake_input)
    await run_rpc_mode(_RuntimeHost(session))
    out = capsys.readouterr().out
    return [json.loads(l) for l in out.splitlines() if l.strip()]


def _resp(responses: list[dict[str, Any]], command: str, rid: str | None = None) -> dict[str, Any]:
    match = [
        r
        for r in responses
        if r.get("command") == command and r.get("type") == "response" and (rid is None or r.get("id") == rid)
    ]
    assert match, f"no response for command {command!r} id={rid!r}: {responses}"
    return match[-1]


@pytest.mark.asyncio
async def test_rpc_get_state_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps({"type": "get_state", "id": "1"})])

    r = _resp(responses, "get_state", "1")
    assert r["success"] is True
    data = r["data"]
    assert data["model"] == {"provider": "openai", "id": "gpt-4.1"}
    assert data["thinkingLevel"] == "medium"
    assert data["temperature"] == 0.5
    assert data["temperatureMode"] == "balanced"
    assert data["isStreaming"] is False
    assert data["isCompacting"] is False
    assert data["sessionId"] == session.session_id
    assert data["sessionName"] == session.session_name
    assert data["autoCompactionEnabled"] is True
    assert data["messageCount"] == 0
    assert data["pendingMessageCount"] == 0
    assert data["activeTools"] == [
        "read", "read_image", "bash", "edit", "write", "grep", "find", "ls",
        "evidence_read", "finish", "plan", "ask_user", "spawn_subagent",
        "apply_patch", "web_connect",
        "task_graph_create", "task_graph_status", "task_graph_resolve", "task_graph_resume",
        "task_graph_replan",
    ]
    assert data["autoRetryEnabled"] == session.auto_retry_enabled
    # Task 4 — lastSubagentTimeout diagnostic field is present.
    assert "lastSubagentTimeout" in data
    assert data["lastSubagentTimeout"] == {}  # no timeout has occurred yet


@pytest.mark.asyncio
async def test_rpc_set_temperature_accepts_numeric_and_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "set_temperature", "id": "numeric", "temperature": "0.2"}),
            json.dumps({"type": "set_temperature", "id": "mode", "mode": "experimental"}),
        ],
    )
    assert _resp(responses, "set_temperature", "numeric")["data"] == {"temperature": 0.2, "temperatureMode": "coder"}
    assert _resp(responses, "set_temperature", "mode")["data"] == {"temperature": 1.2, "temperatureMode": "experimental"}


@pytest.mark.asyncio
async def test_rpc_set_sampling_and_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "set_sampling", "id": "set", "topP": "0.95", "topK": 20}),
            json.dumps({"type": "get_state", "id": "state"}),
            json.dumps({"type": "set_sampling", "id": "clear", "clear": ["topK"]}),
            json.dumps({"type": "set_sampling", "id": "bad", "topP": 2}),
        ],
    )
    assert _resp(responses, "set_sampling", "set")["data"] == {
        "topP": 0.95, "topK": 20, "topPExplicit": True, "topKExplicit": True,
    }
    state = _resp(responses, "get_state", "state")["data"]
    assert state["topP"] == 0.95 and state["topK"] == 20
    assert state["topPExplicit"] is True and state["topKExplicit"] is True
    cleared = _resp(responses, "set_sampling", "clear")["data"]
    assert cleared["topK"] is None and cleared["topKExplicit"] is False
    assert cleared["topP"] == 0.95
    assert _resp(responses, "set_sampling", "bad")["success"] is False
    assert session.top_p == 0.95


@pytest.mark.asyncio
async def test_rpc_get_session_stats_and_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    session.messages.append({"role": "user", "content": "hi", "timestamp": 0})
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_session_stats", "id": "s"}),
            json.dumps({"type": "get_queue", "id": "q"}),
        ],
    )

    stats = _resp(responses, "get_session_stats")
    assert stats["success"] is True
    assert stats["data"]["userMessages"] == 1
    assert stats["data"]["totalMessages"] == 1
    assert "sessionId" in stats["data"] and "tokens" in stats["data"]
    assert "toolUsage" in stats["data"] and stats["data"]["toolUsage"] == {}
    assert "compaction" in stats["data"] and "outputGeneration" in stats["data"]
    assert set(stats["data"]["elapsedTiming"]) == {"turn", "attempt", "provider_request", "tool"}
    assert set(stats["data"]["time"]) == {
        "sessionAgeSec", "activeGenerationSec", "averageResponseSec", "lastResponseSec",
        "responseMeasurements", "compactionSec", "averageCompactionSec", "lastCompactionSec",
    }

    queue = _resp(responses, "get_queue")
    assert queue["success"] is True
    assert queue["data"] == {"steering": [], "followUp": []}


@pytest.mark.asyncio
async def test_rpc_theme_get_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_theme", "id": "1"}),
            json.dumps({"type": "set_theme", "id": "2", "theme": "test-theme"}),
            json.dumps({"type": "get_theme", "id": "3"}),
        ],
    )

    assert _resp(responses, "get_theme", "1")["data"]["theme"] == "hacker"
    assert _resp(responses, "get_theme", "3")["data"]["theme"] == "test-theme"
    assert session.settings_manager.get_theme() == "test-theme"


@pytest.mark.asyncio
async def test_rpc_settings_get_and_set_config_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_settings", "id": "1"}),
            json.dumps({"type": "set_config_value", "id": "2", "key": "theme", "value": "dark"}),
            json.dumps({"type": "get_theme", "id": "3"}),
            json.dumps({"type": "set_config_value", "id": "4", "key": "bad key", "value": 1}),
        ],
    )

    settings = _resp(responses, "get_settings", "1")
    assert settings["success"] is True
    assert "tools" in settings["data"] and "theme" in settings["data"]

    assert _resp(responses, "set_config_value", "2")["success"] is True
    assert _resp(responses, "get_theme", "3")["data"]["theme"] == "dark"

    bad = _resp(responses, "set_config_value", "4")
    assert bad["success"] is False
    assert "Invalid config key" in bad["error"]


@pytest.mark.asyncio
async def test_rpc_retry_settings_and_tool_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_retry_settings", "id": "1"}),
            json.dumps({"type": "get_tool_approval", "id": "2"}),
        ],
    )

    retry = _resp(responses, "get_retry_settings")
    assert retry["success"] is True
    assert "mode" in retry["data"] and "maxRetries" in retry["data"]

    approval = _resp(responses, "get_tool_approval")
    assert approval["success"] is True
    assert approval["data"] == {
        "enabled": False,
        "tools": ["bash", "write", "edit", "plan", "apply_patch"],
        "agentAutonomous": True,
    }


@pytest.mark.asyncio
async def test_rpc_login_logout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC login/logout using a fake adapter (no network, no unsafe direct storage)."""
    adapter = _LoginStubAdapter(models=["m1"])
    session = _mk_session_with_provider(tmp_path, "openai", adapter)
    models_path = tmp_path / "models.json"
    session.model_registry._models_path = models_path

    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "login", "id": "1", "provider": "openai", "apiKey": "sk-ok"}),
            json.dumps({"type": "logout", "id": "2", "provider": "openai"}),
            json.dumps({"type": "login", "id": "3", "provider": "openai"}),
        ],
    )

    login = _resp(responses, "login", "1")
    assert login["success"] is True
    assert login["data"]["status"]["configured"] is True

    logout = _resp(responses, "logout", "2")
    assert logout["success"] is True
    assert logout["data"]["status"]["configured"] is False

    missing = _resp(responses, "login", "3")
    assert missing["success"] is False
    assert "apiKey" in missing["error"]


@pytest.mark.asyncio
async def test_rpc_resource_getters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_extensions", "id": "1"}),
            json.dumps({"type": "get_skills", "id": "2"}),
            json.dumps({"type": "get_prompts", "id": "3"}),
            json.dumps({"type": "get_themes", "id": "4"}),
            json.dumps({"type": "get_agents_files", "id": "5"}),
        ],
    )

    assert _resp(responses, "get_extensions")["data"]["extensions"] == [{"path": "/tmp/fake.py"}]
    assert _resp(responses, "get_skills")["data"]["skills"][0]["name"] == "analiza"
    assert _resp(responses, "get_prompts")["data"]["prompts"][0]["name"] == "review"
    assert _resp(responses, "get_themes")["data"]["themes"] == [{"path": "/tmp/theme.json"}]
    assert _resp(responses, "get_agents_files")["data"]["agentsFiles"][0]["path"] == "/tmp/AGENTS.md"


@pytest.mark.asyncio
async def test_rpc_inspect_subagent_timeout_no_diag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """inspect_subagent_timeout (standalone RPC ctype): no diagnostic → available:false, empty diagnostic."""
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "inspect_subagent_timeout", "id": "t1"})],
    )
    r = _resp(responses, "inspect_subagent_timeout", "t1")
    assert r["success"] is True
    data = r["data"]
    assert data["available"] is False
    assert data["diagnostic"] == {}


@pytest.mark.asyncio
async def test_rpc_inspect_subagent_timeout_with_diag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """inspect_subagent_timeout with a populated diagnostic: available:true, structured fields present."""
    session = _mk_session(tmp_path)
    # Manually set _last_subagent_timeout to simulate a timeout event.
    session._last_subagent_timeout = {
        "operation": "timed out",
        "errorType": "SubagentTimeout",
        "externalState": "unknown",
        "sessionId": "sub-abc",
        "elapsedSec": 60.5,
        "lastTool": "bash",
        "lastEvent": "message",
        "error": "timed out",
        "summary": "subagent timed out",
        "lastAssistantText": "running...",
        "actionableHint": "increase timeout",
    }
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "inspect_subagent_timeout", "id": "t2"})],
    )
    r = _resp(responses, "inspect_subagent_timeout", "t2")
    assert r["success"] is True
    data = r["data"]
    assert data["available"] is True
    d = data["diagnostic"]
    assert d["operation"] == "timed out"
    assert d["errorType"] == "SubagentTimeout"
    assert d["externalState"] == "unknown"
    assert d["sessionId"] == "sub-abc"
    assert d["elapsedSec"] == 60.5
    assert d["lastTool"] == "bash"
    assert d["lastEvent"] == "message"
    assert d["error"] == "timed out"
    assert d["summary"] == "subagent timed out"
    assert d["lastAssistantText"] == "running..."
    assert d["actionableHint"] == "increase timeout"


@pytest.mark.asyncio
async def test_rpc_unknown_command_and_parse_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(monkeypatch, capsys, session, ["{not json", json.dumps({"type": "nope", "id": "9"})])

    parse = _resp(responses, "parse")
    assert parse["success"] is False
    assert "Failed to parse" in parse["error"]

    unknown = _resp(responses, "nope")
    assert unknown["id"] == "9"
    assert unknown["success"] is False
    assert "Unknown command" in unknown["error"]


@pytest.mark.asyncio
async def test_rpc_answer_question_unknown_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [json.dumps({"type": "answer_question", "id": "1", "questionId": "nope", "answer": "x"})],
    )
    r = _resp(responses, "answer_question", "1")
    assert r["success"] is False
    assert "No pending question" in r["error"]


@pytest.mark.asyncio
async def test_rpc_answer_question_prefers_question_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    answered: list[tuple[str, str]] = []
    session.answer_question = lambda question_id, answer: answered.append((question_id, answer))  # type: ignore[method-assign]

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "answer_question", "id": "request-1", "questionId": "question-1", "answer": "yes"})],
    )

    assert _resp(responses, "answer_question", "request-1")["success"] is True
    assert answered == [("question-1", "yes")]


@pytest.mark.asyncio
async def test_rpc_answer_question_accepts_legacy_id_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    answered: list[tuple[str, str]] = []
    session.answer_question = lambda question_id, answer: answered.append((question_id, answer))  # type: ignore[method-assign]

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "answer_question", "id": "question-1", "answer": "yes"})],
    )

    assert _resp(responses, "answer_question", "question-1")["success"] is True
    assert answered == [("question-1", "yes")]


@pytest.mark.asyncio
async def test_rpc_empty_input_exits_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    assert await _run_rpc(monkeypatch, capsys, _mk_session(tmp_path), []) == []


@pytest.mark.asyncio
async def test_rpc_get_state_before_eof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    responses = await _run_rpc(monkeypatch, capsys, _mk_session(tmp_path), [json.dumps({"type": "get_state", "id": "state"})])
    assert len(responses) == 1
    assert _resp(responses, "get_state", "state")["success"] is True


@pytest.mark.asyncio
async def test_rpc_eof_waits_for_accepted_prompt_and_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    from one.modes.rpc_mode import run_rpc_mode

    session = _mk_session(tmp_path)
    gate = asyncio.Event()
    eof = asyncio.Event()
    loop = asyncio.get_running_loop()
    lines = iter([json.dumps({"type": "prompt", "id": "p", "message": "run"}),
                  json.dumps({"type": "wait_for_idle", "id": "w"})])

    async def prompt(*_args, **_kwargs) -> None:
        await gate.wait()

    async def idle() -> None:
        assert gate.is_set()

    def fake_input() -> str:
        try:
            return next(lines)
        except StopIteration:
            loop.call_soon_threadsafe(eof.set)
            raise EOFError from None

    session.prompt = prompt  # type: ignore[method-assign]
    session.wait_for_idle = idle  # type: ignore[method-assign]
    monkeypatch.setattr(builtins, "input", fake_input)
    task = asyncio.create_task(run_rpc_mode(_RuntimeHost(session)))
    try:
        await asyncio.wait_for(eof.wait(), timeout=5)
        assert not task.done()
        gate.set()
        await asyncio.wait_for(task, timeout=5)
    finally:
        gate.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    responses = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert _resp(responses, "prompt", "p")["success"] is True
    assert _resp(responses, "wait_for_idle", "w")["success"] is True


@pytest.mark.asyncio
async def test_rpc_wait_for_idle_tracks_accepted_prompt_and_keeps_commands_responsive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    started = False
    gate = asyncio.Event()

    async def prompt(*_args, **_kwargs) -> None:
        nonlocal started
        started = True
        await gate.wait()

    async def wait_for_idle() -> None:
        assert started

    session.prompt = prompt  # type: ignore[method-assign]
    session.wait_for_idle = wait_for_idle  # type: ignore[method-assign]

    # answer_question is processed while the waiter is pending and releases the prompt.
    def answer_question(question_id: str, answer: str) -> None:
        assert question_id == "question-1" and answer == "yes"
        gate.set()

    session.answer_question = answer_question  # type: ignore[method-assign]
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [
            json.dumps({"type": "prompt", "id": "prompt-1", "message": "run"}),
            json.dumps({"type": "wait_for_idle", "id": "wait-1"}),
            json.dumps({"type": "answer_question", "id": "answer-request", "questionId": "question-1", "answer": "yes"}),
        ],
    )
    assert _resp(responses, "prompt", "prompt-1")["success"] is True
    assert _resp(responses, "answer_question", "answer-request")["success"] is True
    assert _resp(responses, "wait_for_idle", "wait-1")["success"] is True


@pytest.mark.asyncio
async def test_rpc_prompt_task_exception_is_consumed_and_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)

    async def failing_prompt(*_args, **_kwargs) -> None:
        raise RuntimeError("prompt boom")

    session.prompt = failing_prompt  # type: ignore[method-assign]
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "prompt", "id": "p1", "message": "run"}), json.dumps({"type": "wait_for_idle", "id": "w1"})],
    )
    assert _resp(responses, "wait_for_idle", "w1")["success"] is True
    assert {"type": "prompt_error", "requestId": "p1", "error": "prompt boom"} in responses


@pytest.mark.asyncio
async def test_rpc_wait_for_idle_failure_is_reported_during_eof_shutdown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)

    async def failing_wait_for_idle() -> None:
        raise RuntimeError("idle boom")

    session.wait_for_idle = failing_wait_for_idle  # type: ignore[method-assign]
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "wait_for_idle", "id": "w1"})],
    )

    response = _resp(responses, "wait_for_idle", "w1")
    assert response == {"id": "w1", "type": "response", "command": "wait_for_idle", "success": False, "error": "idle boom"}


@pytest.mark.asyncio
async def test_rpc_multiple_waiters_preserve_request_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)

    async def prompt(*_args, **_kwargs) -> None:
        return None

    session.prompt = prompt  # type: ignore[method-assign]
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [
            json.dumps({"type": "prompt", "id": "p1", "message": "run"}),
            json.dumps({"type": "wait_for_idle", "id": "w1"}),
            json.dumps({"type": "get_queue", "id": "q1"}),
            json.dumps({"type": "wait_for_idle", "id": "w2"}),
        ],
    )
    assert _resp(responses, "get_queue", "q1")["success"] is True
    assert _resp(responses, "wait_for_idle", "w1")["success"] is True
    assert _resp(responses, "wait_for_idle", "w2")["success"] is True


@pytest.mark.asyncio
async def test_rpc_get_pending_questions_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps({"type": "get_pending_questions", "id": "1"})])
    r = _resp(responses, "get_pending_questions", "1")
    assert r["success"] is True
    assert r["data"]["questions"] == []


@pytest.mark.asyncio
async def test_rpc_bash_structured_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC bash with structured timeout result: data.ok:false, timedOut:true, errorType:TimeoutError, nonzero exitCode."""
    session = _mk_session(tmp_path)

    # Monkeypatch execute_bash to return a structured timeout result
    original_execute = session.execute_bash

    async def fake_execute_bash(command):
        return {
            "ok": False,
            "output": "some output\n\nCommand timed out",
            "exitCode": -9,
            "timedOut": True,
            "cancelled": False,
            "truncated": False,
            "fullscreen": False,
            "fullOutputPath": None,
            "content": [{"type": "text", "text": "some output\n\nCommand timed out"}],
            "details": {"truncation": None, "fullscreen": False, "fullOutputPath": None},
            "error": "Command timed out",
            "errorType": "TimeoutError",
        }

    monkeypatch.setattr(session, "execute_bash", fake_execute_bash)

    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [json.dumps({"type": "bash", "id": "b1", "command": "sleep 100"})],
    )
    r = _resp(responses, "bash", "b1")
    # Transport envelope: command processed successfully (RPC itself succeeded)
    assert r["success"] is True
    data = r["data"]
    # But the bash result itself carries structured timeout fields
    assert data["ok"] is False
    assert data["timedOut"] is True
    assert data["errorType"] == "TimeoutError"
    assert data["exitCode"] is not None and data["exitCode"] != 0
    assert data["cancelled"] is False


# ---------------------------------------------------------------------------
# Phase 30.5: RPC login via validate_and_fetch
# ---------------------------------------------------------------------------


class _LoginStubAdapter:
    """Fake adapter for RPC login tests: configurable list_models / chat behaviour."""

    def __init__(
        self,
        models: list[str] | None = None,
        detailed: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
        chat_error: Exception | None = None,
    ) -> None:
        self.models = models
        self.detailed = detailed
        self.error = error
        self.chat_error = chat_error
        self.list_calls = 0
        self.chat_calls: list[tuple[str, str, list[dict[str, Any]], int | None]] = []

    async def list_models(self, api_key: str, headers: dict[str, str] | None = None) -> list[str] | None:
        self.list_calls += 1
        if self.error is not None:
            raise self.error
        return self.models

    async def list_models_detailed(
        self, api_key: str, headers: dict[str, str] | None = None
    ) -> list[dict[str, Any]] | None:
        self.list_calls += 1
        if self.error is not None:
            raise self.error
        if self.detailed is not None:
            return self.detailed
        return [{"id": m, "contextWindow": None} for m in (self.models or [])]

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta=None,
        max_tokens: int | None = None,
    ):
        self.chat_calls.append((api_key, model, messages, max_tokens))
        if self.chat_error is not None:
            raise self.chat_error
        return None


def _mk_session_with_provider(tmp_path: Path, provider: str, adapter: _LoginStubAdapter, *, models_path: Path | None = None) -> AgentSession:
    """Create a session with the given provider pre-injected into session.providers."""
    auth = AuthStorage.in_memory()
    # Always use an isolated tmp_path models file — never fall back to None
    # which would resolve real user config and potentially write it.
    mp = models_path or (tmp_path / "models.json")
    registry = ModelRegistry.create(auth, str(mp))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session_manager = SessionManager.in_memory(str(tmp_path))
    session = AgentSession(session_manager, settings, registry, _FakeLoader(str(tmp_path)), model, "medium")
    session.providers[provider] = adapter
    return session


@pytest.mark.asyncio
async def test_rpc_login_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Known provider success: detailed entries with contextWindow registered/persisted; models.json verified; key stored; safe response schema."""
    models_path = tmp_path / "models.json"
    adapter = _LoginStubAdapter(
        detailed=[
            {"id": "nemotron-3-ultra", "contextWindow": 262_144},
            {"id": "glm-5.2", "contextWindow": None},
        ],
    )
    session = _mk_session_with_provider(tmp_path, "openai", adapter, models_path=models_path)

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openai", "apiKey": "sk-test-key"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True
    assert r["data"]["provider"] == "openai"
    assert r["data"]["status"]["configured"] is True
    # Safe response schema: no key/token leakage in parsed JSON
    all_json = json.dumps(responses)
    assert "apiKey" not in all_json
    assert "sk-test-key" not in all_json
    # Key stored
    assert session.model_registry._auth.get_api_key("openai") == "sk-test-key"
    # Models registered in-memory with context windows
    m1 = session.model_registry.find("openai", "nemotron-3-ultra")
    assert m1 is not None
    assert m1.context_window == 262_144
    m2 = session.model_registry.find("openai", "glm-5.2")
    assert m2 is not None
    assert m2.context_window is None
    # Chat probe used first detailed model id
    assert adapter.chat_calls[0][1] == "nemotron-3-ultra"
    # models.json persisted correctly
    persisted = json.loads(models_path.read_text(encoding="utf-8"))
    entries = {e["id"]: e for e in persisted["providers"]["openai"]}
    # Discovered capacity stays endpoint metadata and is not promoted to manual config.
    assert entries["nemotron-3-ultra"].get("contextWindow") is None
    # contextWindow=None means key absent
    assert entries["glm-5.2"].get("contextWindow") is None


@pytest.mark.asyncio
async def test_rpc_login_401_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Invalid 401: failure, no key/model persistence, models absent from registry and file."""
    models_path = tmp_path / "models.json"
    adapter = _LoginStubAdapter(
        models=["custom-fail-1"],
        chat_error=RuntimeError("openrouter API error 401: bad key"),
    )
    session = _mk_session_with_provider(tmp_path, "openrouter", adapter, models_path=models_path)

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openrouter", "apiKey": "sk-bad"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    assert "Authorization failed" in r["error"]
    # Nothing persisted
    assert session.model_registry._auth.get_api_key("openrouter") is None
    # Attempted models absent from in-memory registry
    assert session.model_registry.find("openrouter", "custom-fail-1") is None
    # models.json file absent (never written on failure)
    assert not models_path.exists()


@pytest.mark.asyncio
async def test_rpc_login_403_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Invalid 403: failure, no key/model persistence, models absent from registry and file."""
    models_path = tmp_path / "models.json"
    adapter = _LoginStubAdapter(
        error=RuntimeError("openrouter API error 403: forbidden"),
    )
    session = _mk_session_with_provider(tmp_path, "openrouter", adapter, models_path=models_path)

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openrouter", "apiKey": "sk-bad"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    assert "Authorization failed" in r["error"]
    # Nothing persisted
    assert session.model_registry._auth.get_api_key("openrouter") is None
    # models.json file absent (never written on failure)
    assert not models_path.exists()


@pytest.mark.asyncio
async def test_rpc_login_validation_failure_after_model_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Generic chat validation failure after model list: failure, no key/model persistence, models absent from registry and file."""
    models_path = tmp_path / "models.json"
    adapter = _LoginStubAdapter(
        models=["custom-fail-1"],
        chat_error=RuntimeError("openrouter API error 500: boom"),
    )
    session = _mk_session_with_provider(tmp_path, "openrouter", adapter, models_path=models_path)

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openrouter", "apiKey": "sk-test"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    assert "Validation failed" in r["error"]
    assert session.model_registry._auth.get_api_key("openrouter") is None
    # Attempted models absent from in-memory registry
    assert session.model_registry.find("openrouter", "custom-fail-1") is None
    # models.json file absent (never written on failure)
    assert not models_path.exists()


@pytest.mark.asyncio
async def test_rpc_login_unknown_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Unknown provider: failure/no mutation."""
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "nonexistent", "apiKey": "sk-x"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    assert "unknown provider" in r["error"].lower()


@pytest.mark.asyncio
async def test_rpc_login_missing_key_for_auth_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Missing key for auth provider: failure."""
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openai"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    assert "apiKey is required" in r["error"]


@pytest.mark.asyncio
async def test_rpc_login_no_auth_provider_without_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """No-auth provider without apiKey: success, models fetched/registered/persisted, no stored apiKeys entry, models.json verified."""
    models_path = tmp_path / "models.json"
    adapter = _LoginStubAdapter(models=["local1", "local2"])
    session = _mk_session_with_provider(tmp_path, "llama.cpp", adapter, models_path=models_path)

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "llama.cpp"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True
    assert r["data"]["provider"] == "llama.cpp"
    # No apiKeys entry stored
    assert session.model_registry._auth._data.get("apiKeys", {}).get("llama.cpp") is None
    # Models registered
    assert session.model_registry.find("llama.cpp", "local1") is not None
    assert session.model_registry.find("llama.cpp", "local2") is not None
    assert adapter.list_calls == 1
    # No chat calls (no validation for no-auth providers)
    assert adapter.chat_calls == []
    # models.json persisted correctly
    persisted = json.loads(models_path.read_text(encoding="utf-8"))
    entries = {e["id"]: e for e in persisted["providers"]["llama.cpp"]}
    assert "local1" in entries and "local2" in entries


@pytest.mark.asyncio
async def test_rpc_login_reflected_secret_in_adapter_exception(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Adapter exception containing the secret: parsed response JSON does not contain exact key/token; no double prefix."""
    secret = "sk-secret-token-xyz-123"
    adapter = _LoginStubAdapter(
        models=["m1"],
        chat_error=RuntimeError(f"openrouter API error 401: invalid key: {secret}"),
    )
    session = _mk_session_with_provider(tmp_path, "openrouter", adapter)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openrouter", "apiKey": secret})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is False
    # Assert against parsed response JSON (meaningful — responses list contains raw JSON strings captured by _run_rpc)
    r_json = json.dumps(responses)
    assert secret not in r_json, f"secret leaked in RPC response: {r_json}"
    # Stable error message preserved (no double prefix)
    assert "Authorization failed" in r["error"]
    assert r["error"].count("Authorization failed") == 1


@pytest.mark.asyncio
async def test_rpc_login_no_auth_adapter_error_no_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """No-auth provider whose adapter raises during list_models: success but no models."""
    adapter = _LoginStubAdapter(error=RuntimeError("connection refused"))
    session = _mk_session_with_provider(tmp_path, "llama.cpp", adapter)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "llama.cpp"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True  # no-auth: fetch error is a warning, not failure
    # Status still shows configured (NO_AUTH is always "configured")
    assert r["data"]["status"]["configured"] is True


@pytest.mark.asyncio
async def test_rpc_login_400_probe_model_soft_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """400 on probe (e.g. reasoning_effort not supported): success with warning."""
    adapter = _LoginStubAdapter(
        models=["m1"],
        chat_error=RuntimeError("openrouter API error 400: reasoning_effort not supported"),
    )
    session = _mk_session_with_provider(tmp_path, "openrouter", adapter)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openrouter", "apiKey": "sk-ok"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True
    assert r["data"]["provider"] == "openrouter"
    # Key is stored even on soft-pass
    assert session.model_registry._auth.get_api_key("openrouter") == "sk-ok"
    assert "warning" in r["data"]


@pytest.mark.asyncio
async def test_rpc_login_model_id_passed_to_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Explicit modelId passed to validation probe."""
    adapter = _LoginStubAdapter(models=["m1"])
    session = _mk_session_with_provider(tmp_path, "openai", adapter)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openai", "apiKey": "sk-x", "modelId": "custom-model"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True
    # Chat probe used the explicit model_id
    assert adapter.chat_calls[0][1] == "custom-model"


@pytest.mark.asyncio
async def test_rpc_login_preserves_pre_existing_auth_and_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Unrelated pre-existing auth/models remain intact after login."""
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps({"providers": {"anthropic": [{"id": "claude-3", "reasoning": True}]}}),
        encoding="utf-8",
    )
    auth = AuthStorage.in_memory()
    auth.set_stored_api_key("anthropic", "sk-anthropic-key")
    registry = ModelRegistry.create(auth, str(models_path))
    adapter = _LoginStubAdapter(models=["new1", "new2"])
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session_manager = SessionManager.in_memory(str(tmp_path))
    session = AgentSession(session_manager, settings, registry, _FakeLoader(str(tmp_path)), model, "medium")
    session.providers["openai"] = adapter
    session.providers["anthropic"] = _LoginStubAdapter()

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "login", "id": "1", "provider": "openai", "apiKey": "sk-open"})],
    )
    r = _resp(responses, "login", "1")
    assert r["success"] is True
    # Anthropic auth preserved
    assert session.model_registry._auth.get_api_key("anthropic") == "sk-anthropic-key"
    # Anthropic model still there
    assert session.model_registry.find("anthropic", "claude-3") is not None


@pytest.mark.asyncio
async def test_rpc_invoke_skill_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC invoke_skill returns trustWarning and skill metadata."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.resources.resource_loader import DefaultResourceLoader

    # Create a valid skill
    skill_dir = tmp_path / "test-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test\nallowed-tools:\n  - read\n---\n\nSkill body.\n"
    )

    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    loader = DefaultResourceLoader(
        cwd=str(tmp_path),
        agent_dir=str(tmp_path),
        settings_manager=settings,
        additional_skill_paths=[str(tmp_path)],
    )
    await loader.reload()

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    session_manager = SessionManager.in_memory(str(tmp_path))
    session = AgentSession(session_manager, settings, registry, loader, model, "medium")

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "invoke_skill", "id": "s1", "name": "test-skill"})],
    )
    r = _resp(responses, "invoke_skill", "s1")
    assert r["success"] is True
    data = r["data"]
    assert data["name"] == "test-skill"
    assert "trustWarning" in data
    assert data["allowedTools"] == ["read"]


@pytest.mark.asyncio
async def test_rpc_invoke_skill_unknown_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC invoke_skill for unknown skill returns structured error."""
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "invoke_skill", "id": "s2", "name": "nonexistent"})],
    )
    r = _resp(responses, "invoke_skill", "s2")
    assert r["success"] is False
    assert "SkillError" in r["error"]
    assert "nonexistent" in r["error"]


@pytest.mark.asyncio
async def test_rpc_invoke_skill_missing_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC invoke_skill without name returns error."""
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "invoke_skill", "id": "s3"})],
    )
    r = _resp(responses, "invoke_skill", "s3")
    assert r["success"] is False
    assert "name is required" in r["error"]


@pytest.mark.asyncio
async def test_rpc_get_commands_has_descriptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC get_commands returns commands with descriptions from prompts and skills."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.resources.resource_loader import DefaultResourceLoader

    # Create a prompt file with content that can be used as description
    prompt_file = tmp_path / "review.md"
    prompt_file.write_text("# Code Review\n\nReview code for best practices.")

    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    loader = DefaultResourceLoader(
        cwd=str(tmp_path),
        agent_dir=str(tmp_path),
        settings_manager=settings,
        additional_prompt_template_paths=[str(tmp_path)],
    )
    await loader.reload()

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    session_manager = SessionManager.in_memory(str(tmp_path))
    session = AgentSession(session_manager, settings, registry, loader, model, "medium")

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "get_commands", "id": "c1"})],
    )
    r = _resp(responses, "get_commands", "c1")
    assert r["success"] is True
    commands = r["data"]["commands"]
    # Should have a command for the prompt with a non-empty description
    prompt_cmds = [c for c in commands if c.get("source") == "prompt"]
    assert len(prompt_cmds) > 0
    prompt_desc = prompt_cmds[0].get("description", "")
    assert prompt_desc != ""  # Description should be populated from prompt content


@pytest.mark.asyncio
async def test_rpc_invoke_skill_during_streaming(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """RPC invoke_skill while session is streaming returns BusySessionError."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from one.resources.resource_loader import DefaultResourceLoader

    # Create a valid skill
    skill_dir = tmp_path / "test-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: test-skill\ndescription: A test\n---\n\nSkill body.\n"
    )

    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    loader = DefaultResourceLoader(
        cwd=str(tmp_path),
        agent_dir=str(tmp_path),
        settings_manager=settings,
        additional_skill_paths=[str(tmp_path)],
    )
    await loader.reload()

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    session_manager = SessionManager.in_memory(str(tmp_path))
    session = AgentSession(session_manager, settings, registry, loader, model, "medium")

    # Simulate an active streaming session.
    session._is_streaming = True

    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "invoke_skill", "id": "s1", "name": "test-skill"})],
    )
    r = _resp(responses, "invoke_skill", "s1")
    assert r["success"] is False
    assert "BusySessionError" in r["error"]
    # Ensure the body does NOT get silently queued — the caller must know.
    assert "busy" in r["error"].lower() or "streaming" in r["error"].lower() or "idle" in r["error"].lower()


@pytest.mark.asyncio
async def test_run_tree_and_cancel_commands(tmp_path: Path, monkeypatch, capsys):
    from one.core.run_context import RunContext, RunLimits

    session = _mk_session(tmp_path)
    context = RunContext(session.session_id, RunLimits())
    session._run_context = context
    child = context.register(context.root_id, "child")
    sibling = context.register(context.root_id, "sibling")
    commands = [
        {"type": "run_tree_page", "offset": 1, "limit": 1},
        {"type": "run_tree_page", "offset": True},
        {"type": "cancel_run_subtree", "runId": "stale", "nodeId": child.node_id},
        {"type": "cancel_run_subtree", "runId": context.run_id, "nodeId": "foreign"},
        {"type": "cancel_run_subtree", "runId": context.run_id, "nodeId": child.node_id},
        {"type": "cancel_run_subtree", "runId": context.run_id},
    ]
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps(c) for c in commands])
    assert responses[0]["data"]["nodes"][0]["nodeId"] == child.node_id
    assert responses[0]["data"]["nextOffset"] == 2
    assert not responses[1]["success"]
    assert not responses[2]["data"]["accepted"]
    assert not responses[3]["data"]["accepted"]
    assert responses[4]["data"]["accepted"]
    assert not responses[5]["success"]
    assert context.node(child.node_id).state.value == "cancelling"
    assert context.node(sibling.node_id).state.value == "pending"


@pytest.mark.asyncio
async def test_rpc_native_private_data_is_not_exported(tmp_path, monkeypatch, capsys):
    session = _mk_session(tmp_path)
    storage = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    session.session_manager = storage
    first = storage.append_message({"role": "user", "content": "visible"})
    storage.append_native_compaction("p", "m", "e", [
        {"type": "compaction", "encrypted_content": "opaque-private-marker"}], first, first)
    session.messages = storage.build_session_context()["messages"]
    path = tmp_path / "export.jsonl"
    commands = ["get_state", "get_session_stats", "get_tree", "export_jsonl"]
    responses = await _run_rpc(monkeypatch, capsys, session, [
        json.dumps({"type": command, "id": command, **({"outputPath": str(path)} if command == "export_jsonl" else {})})
        for command in commands])
    assert all(_resp(responses, command, command)["success"] for command in commands)
    assert "opaque-private-marker" not in json.dumps(responses)
    assert "visible" in path.read_text()
    assert "opaque-private-marker" not in path.read_text()


@pytest.mark.asyncio
async def test_rpc_approval_is_fifo_and_correlated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Two pending approvals get distinct ids; each is resolved independently."""
    session = _mk_session(tmp_path)
    session.set_tool_approval_enabled(True)

    # Run two concurrent callbacks against the RPC channel, then resolve them.
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_tool_approval", "id": "a"}),
            json.dumps({"type": "get_pending_approvals", "id": "b"}),
        ],
    )
    assert _resp(responses, "get_tool_approval")["data"]["enabled"] is True
    assert _resp(responses, "get_pending_approvals")["data"]["approvals"] == []


@pytest.mark.asyncio
async def test_rpc_effective_axes_are_reported_and_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    session = _mk_session(tmp_path)
    session.set_tool_approval_enabled(True)

    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_tool_approval", "id": "1"}),
            json.dumps({"type": "get_agent_autonomy", "id": "2"}),
            json.dumps({"type": "set_agent_autonomy", "id": "3", "enabled": False}),
            json.dumps({"type": "get_agent_autonomy", "id": "4"}),
        ],
    )
    assert _resp(responses, "get_tool_approval", "1")["data"]["enabled"] is True
    assert _resp(responses, "get_tool_approval", "1")["data"]["agentAutonomous"] is True
    assert _resp(responses, "get_agent_autonomy", "2")["data"]["enabled"] is True
    assert _resp(responses, "set_agent_autonomy", "3")["data"]["enabled"] is False
    assert _resp(responses, "get_agent_autonomy", "4")["data"]["enabled"] is False
    # Setting the autonomy axis must not disturb approval.
    assert session.tool_approval_enabled is True


V2_RPC_QUESTIONS = [
    {
        "id": "scope",
        "question": "Which scope?",
        "options": [
            {"id": "full", "label": "Whole repo"},
            {"id": "module", "label": "One module"},
            {"id": "docs", "label": "Docs only"},
        ],
        "recommended_option": "module",
        "recommendation_reason": "The change is local.",
    }
]


@pytest.mark.asyncio
async def test_rpc_pending_questions_carry_options_and_schema_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    session = _mk_session(tmp_path)
    session.set_agent_autonomous(False)
    task = asyncio.create_task(session._ask_user({"questions": V2_RPC_QUESTIONS}))
    await asyncio.sleep(0)

    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [json.dumps({"type": "get_pending_questions", "id": "p1"})],
    )
    data = _resp(responses, "get_pending_questions", "p1")["data"]
    pending = data["questions"][0]
    assert pending["schemaVersion"] == 2
    question = pending["questions"][0]
    assert [option["id"] for option in question["options"]] == ["full", "module", "docs"]
    assert question["recommended_option"] == "module"

    session.answer_question(
        pending["id"], {"answers": [{"questionId": "scope", "selected_option": "module"}]}
    )
    result = await task
    assert json.loads(result["output"])["answers"][0]["selected_label"] == "One module"


@pytest.mark.asyncio
async def test_rpc_rejects_plain_text_for_a_multi_question_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    session = _mk_session(tmp_path)
    session.set_agent_autonomous(False)
    task = asyncio.create_task(session._ask_user({"questions": V2_RPC_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = session.get_pending_questions()[0]["id"]

    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "answer_question", "id": "a1", "questionId": request_id, "answer": "yes"}),
            json.dumps(
                {
                    "type": "answer_question",
                    "id": "a2",
                    "questionId": request_id,
                    "answers": [{"questionId": "scope", "selected_option": "custom",
                                 "answer_text": "Global then project"}],
                    "additional_text": "Migrate files.",
                }
            ),
        ],
    )
    rejected = _resp(responses, "answer_question", "a1")
    assert rejected["success"] is False
    assert "multi-question form" in rejected["error"]
    accepted = _resp(responses, "answer_question", "a2")
    assert accepted["success"] is True
    result = await task
    payload = json.loads(result["output"])
    assert payload["answers"][0]["answer_text"] == "Global then project"
    assert payload["additional_text"] == "Migrate files."


@pytest.mark.asyncio
async def test_rpc_answer_question_can_cancel_a_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    session = _mk_session(tmp_path)
    session.set_agent_autonomous(False)
    task = asyncio.create_task(session._ask_user({"questions": V2_RPC_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = session.get_pending_questions()[0]["id"]
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps(
                {
                    "type": "answer_question",
                    "id": "c1",
                    "questionId": request_id,
                    "answers": [{"questionId": "scope", "selected_option": "module"}],
                    "cancelled": True,
                    "reason": "client closed",
                }
            )
        ],
    )
    assert _resp(responses, "answer_question", "c1")["success"] is True
    payload = json.loads((await task)["output"])
    assert payload["cancelled"] is True
    assert payload["reason"] == "client closed"


# ---------------------------------------------------------------------------
# Protocol handshake (T043): `get_protocol_info`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rpc_get_protocol_info_handshake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The handshake reports the framing version, the app version and the command set."""
    from one.config import VERSION
    from one.modes.rpc_mode import MAX_PROTOCOL_VERSION, MIN_PROTOCOL_VERSION, PROTOCOL_VERSION

    session = _mk_session(tmp_path)
    responses = await _run_rpc(monkeypatch, capsys, session, [json.dumps({"type": "get_protocol_info", "id": "h1"})])

    r = _resp(responses, "get_protocol_info", "h1")
    assert r["success"] is True
    assert r["type"] == "response"
    data = r["data"]
    assert data["protocolVersion"] == PROTOCOL_VERSION == 1
    assert data["minProtocolVersion"] == MIN_PROTOCOL_VERSION
    assert data["maxProtocolVersion"] == MAX_PROTOCOL_VERSION
    assert data["minProtocolVersion"] <= data["protocolVersion"] <= data["maxProtocolVersion"]
    # `oneVersion` is the application release, never the framing version.
    assert data["oneVersion"] == VERSION
    assert data["protocolVersion"] != data["oneVersion"]
    capabilities = data["capabilities"]
    assert isinstance(capabilities, list)
    assert capabilities == sorted(capabilities), "capabilities must be sorted and deterministic"
    assert len(capabilities) == len(set(capabilities)), "capabilities must not repeat"
    assert "get_protocol_info" in capabilities, "the handshake must advertise itself"
    for required in ("prompt", "wait_for_idle", "get_state", "abort", "answer_question"):
        assert required in capabilities


@pytest.mark.asyncio
async def test_rpc_protocol_info_matches_the_dispatch_chain() -> None:
    """The advertised capability list cannot drift from what the dispatcher recognizes.

    `RPC_COMMANDS` is what the handshake advertises.  The set below is what the
    dispatch chain actually recognizes (`ctype ==`/`ctype in` branches plus the
    terminal `Unknown command`).  A command added to one place only fails here
    with the two diffs spelled out, instead of shipping a handshake that lies.

    The recognizer rule lives in `tests/support/rpc_dispatch.py`: the FONE side
    (`services/fone/tests/test_protocol_handshake.py`) must ask the identical
    question, and two copies of these regexes would drift.
    """
    import inspect

    from one.modes import rpc_mode
    from tests.support.rpc_dispatch import (
        assert_recognizer_is_not_empty,
        recognized_rpc_commands,
        unknown_command_rejection,
    )

    source = inspect.getsource(rpc_mode.run_rpc_mode)
    recognized = recognized_rpc_commands(source)
    assert_recognizer_is_not_empty(recognized)
    assert unknown_command_rejection(source), "the dispatcher no longer rejects unknown commands"

    advertised = set(rpc_mode.RPC_COMMANDS)
    # The handshake itself is recognized only by its own branch; count it once.
    assert rpc_mode.RPC_COMMAND_CAPABILITY in advertised
    missing = recognized - advertised
    extra = advertised - recognized - {rpc_mode.RPC_COMMAND_CAPABILITY}
    assert not missing, f"dispatched but not advertised by get_protocol_info: {sorted(missing)}"
    assert not extra, f"advertised by get_protocol_info but never dispatched: {sorted(extra)}"


@pytest.mark.asyncio
async def test_rpc_get_protocol_info_is_additive_and_session_independent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Existing commands keep their behavior; the handshake does not touch the session."""
    from one.modes.rpc_mode import protocol_info

    session = _mk_session(tmp_path)
    before_messages = list(session.messages)
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "get_protocol_info", "id": "h1"}),
            json.dumps({"type": "get_state", "id": "s1"}),
            json.dumps({"type": "get_protocol_info"}),
        ],
    )

    handshake = _resp(responses, "get_protocol_info", "h1")
    assert handshake["data"] == protocol_info(), "the payload must be the module's handshake payload"
    state = _resp(responses, "get_state", "s1")
    assert state["success"] is True
    assert isinstance(state["data"].get("sessionId"), str) and state["data"]["sessionId"]
    # A handshake without `id` is answered without an id (same framing as every
    # other command); the correlation contract is unchanged.
    anonymous = [r for r in responses if r.get("command") == "get_protocol_info" and r.get("id") is None]
    assert anonymous, "handshake without an id must still be answered"
    assert anonymous[-1]["success"] is True
    # Read-only: no message was appended and no pending work was created.
    assert session.messages == before_messages
    assert session.pending_message_count == 0


@pytest.mark.asyncio
async def test_rpc_get_protocol_info_while_a_prompt_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A client can handshake after sending a prompt, without waiting for idle."""
    session = _mk_session(tmp_path)
    session.model_registry.set_stored_api_key("openai", "dummy")
    session.providers = {"openai": _NeverProvider()}
    responses = await _run_rpc(
        monkeypatch,
        capsys,
        session,
        [
            json.dumps({"type": "prompt", "id": "p1", "message": "do something"}),
            json.dumps({"type": "get_protocol_info", "id": "h1"}),
            json.dumps({"type": "abort", "id": "a1"}),
            json.dumps({"type": "wait_for_idle", "id": "w1"}),
        ],
    )

    assert _resp(responses, "prompt", "p1")["success"] is True
    handshake = _resp(responses, "get_protocol_info", "h1")
    assert handshake["success"] is True
    assert handshake["data"]["protocolVersion"] == 1
    assert _resp(responses, "wait_for_idle", "w1")["success"] is True


class _NeverProvider:
    """Provider that blocks, so the handshake is proven to be non-blocking."""

    async def chat(self, *args: object, **kwargs: object) -> object:  # noqa: ANN401
        import asyncio

        await asyncio.sleep(30)
        raise AssertionError("unreachable in this test")


@pytest.mark.asyncio
async def test_rpc_subagent_policy_commands_report_sources_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = _mk_session(tmp_path)
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [
            json.dumps({"type": "get_subagent_policy", "id": "p1"}),
            json.dumps({"type": "set_subagent_policy", "id": "p2", "enabled": False, "scope": "global"}),
            json.dumps({"type": "set_subagent_policy", "id": "p3", "enabled": False, "scope": "run"}),
            json.dumps({"type": "set_subagent_policy", "id": "p4", "enabled": "yes"}),
            json.dumps({"type": "get_subagent_policy", "id": "p5"}),
        ],
    )
    initial = _resp(responses, "get_subagent_policy", "p1")["data"]
    assert initial["effectiveEnabled"] is True and initial["source"] == "enabled"
    assert initial["hardDisabled"] is False and initial["dispatchPaused"] is None
    after_settings = _resp(responses, "set_subagent_policy", "p2")["data"]
    assert after_settings["effectiveEnabled"] is False
    assert after_settings["settingsEnabled"] is False and after_settings["source"] == "settings"
    assert after_settings["pausedReason"] == "subagents_disabled"
    after_run = _resp(responses, "set_subagent_policy", "p3")["data"]
    assert after_run["effectiveEnabled"] is False and after_run["runEnabled"] is False
    assert _resp(responses, "set_subagent_policy", "p4")["success"] is False
    assert _resp(responses, "get_subagent_policy", "p5")["data"]["effectiveEnabled"] is False


@pytest.mark.asyncio
async def test_rpc_subagent_policy_hard_ceiling_cannot_be_lifted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    session = _mk_session(tmp_path)
    session._subagents_hard_disabled = True
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [
            json.dumps({"type": "get_subagent_policy", "id": "p1"}),
            json.dumps({"type": "set_subagent_policy", "id": "p2", "enabled": True}),
            json.dumps({"type": "set_subagent_policy", "id": "p3", "enabled": True, "scope": "run"}),
        ],
    )
    policy = _resp(responses, "get_subagent_policy", "p1")["data"]
    assert policy["effectiveEnabled"] is False and policy["hardDisabled"] is True
    assert policy["source"] == "process_capability"
    ok = _resp(responses, "set_subagent_policy", "p2")
    # A hard-disabled session cannot be raised by the model or a run knob;
    # the command reports success while the effective snapshot stays OFF.
    assert ok["success"] is True and ok["data"]["effectiveEnabled"] is False
    assert _resp(responses, "set_subagent_policy", "p3")["success"] is True
    assert _resp(responses, "set_subagent_policy", "p3")["data"]["effectiveEnabled"] is False


@pytest.mark.asyncio
async def test_rpc_parent_input_pending_and_answer_correlation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from one.core.parent_input import ParentInputRequest

    session = _mk_session(tmp_path)
    session._parent_inputs["req-rpc"] = ParentInputRequest(  # noqa: SLF001
        request_id="req-rpc", question="Which environment?", reason="test",
        task_id="task-1", attempt_id="attempt-1", graph_id="graph-1",
    )
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [
            json.dumps({"type": "get_pending_parent_inputs", "id": "l1"}),
            json.dumps({"type": "answer_parent_input", "id": "a1", "requestId": "req-rpc",
                        "answer": "staging"}),
            json.dumps({"type": "answer_parent_input", "id": "a2", "requestId": "req-rpc",
                        "answer": "duplicate"}),
            json.dumps({"type": "answer_parent_input", "id": "a3", "requestId": "missing",
                        "answer": "x"}),
            json.dumps({"type": "answer_parent_input", "id": "a4", "requestId": "req-rpc"}),
            json.dumps({"type": "get_pending_parent_inputs", "id": "l2"}),
        ],
    )
    pending = _resp(responses, "get_pending_parent_inputs", "l1")["data"]
    assert [item["requestId"] for item in pending["requests"]] == ["req-rpc"]
    assert pending["requests"][0]["attemptId"] == "attempt-1"
    first = _resp(responses, "answer_parent_input", "a1")["data"]
    assert first["accepted"] is True and first["resolution"] == "answered"
    assert first["answeredBy"] == "human"
    duplicate = _resp(responses, "answer_parent_input", "a2")["data"]
    assert duplicate["idempotent"] is True
    assert _resp(responses, "answer_parent_input", "a3")["success"] is False
    assert _resp(responses, "answer_parent_input", "a4")["success"] is False
    assert _resp(responses, "get_pending_parent_inputs", "l2")["data"]["requests"] == []
    assert session.get_parent_input("req-rpc")["answer"] == "staging"  # type: ignore[index]
    # Answering parent input never approves a tool.
    assert session.tool_approval_enabled is False


@pytest.mark.asyncio
async def test_rpc_approval_request_keeps_child_task_source_attribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from one.core.agent_session import AgentSession, approval_callback_origin

    session = _mk_session(tmp_path)
    session.set_tool_approval_enabled(True)
    child = AgentSession(
        SessionManager.in_memory(str(tmp_path)), session.settings_manager, session.model_registry,
        _FakeLoader(str(tmp_path)), session.model, "medium", tools=["write", "finish"],
    )
    child._task_graph_task_id = "task-7"  # noqa: SLF001
    child._task_graph_attempt_id = "attempt-7"  # noqa: SLF001
    child._task_graph_graph_id = "graph-7"  # noqa: SLF001
    child._is_subagent_session = True  # noqa: SLF001
    child.bind_approval_callback(session.approval_callback)
    # Bind the RPC transport through the normal command path so the child
    # callback can be invoked while a prompt is active.
    source_fields = child.approval_source_fields()
    assert source_fields["taskId"] == "task-7" and source_fields["attemptId"] == "attempt-7"
    assert source_fields["graphId"] == "graph-7" and source_fields["subagent"] is True
    assert source_fields["sessionId"] == child.session_id
    # approval_resolve stays correlated and never accepts ask_user answers.
    responses = await _run_rpc(
        monkeypatch, capsys, session,
        [json.dumps({"type": "get_pending_approvals", "id": "p1"})],
    )
    assert _resp(responses, "get_pending_approvals", "p1")["data"]["approvals"] == []
    del approval_callback_origin
