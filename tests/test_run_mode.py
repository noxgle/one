# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.modes.run_mode import run_run_mode


class _Loader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a coding agent."


class _Provider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None,
        storage_dir: str = "",
    ) -> Any:
        from one.providers.base import ChatResult

        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _MessageCapturingProvider:
    """Provider that captures the messages it receives (for resume testing)."""

    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.captured_messages: list[list[dict[str, Any]]] = []
        self.calls = 0

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None,
        storage_dir: str = "",
    ) -> Any:
        from one.providers.base import ChatResult

        self.captured_messages.append(list(messages))
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


class _MockHost:
    """Minimal host-like object with a .session property for run_mode tests."""

    def __init__(self, session: AgentSession) -> None:
        self.session = session


class _SteerableSession:
    def __init__(self) -> None:
        self.steered: list[str] = []
        self._steer_seen = asyncio.Event()

    def subscribe(self, fn) -> None:  # noqa: ARG002
        pass

    def answer_question(self, qid: str, answer: str) -> None:  # noqa: ARG002
        pass

    async def steer(self, text: str) -> None:
        self.steered.append(text)
        self._steer_seen.set()

    async def prompt(self, task: str, images: list | None = None) -> None:  # noqa: ARG002
        await asyncio.wait_for(self._steer_seen.wait(), timeout=10)

    def get_last_finish_result(self) -> dict:
        return {"summary": "done", "goalSuccess": True, "finished": True}

    def get_last_assistant_text(self) -> str:
        return "done"


def _mk_host(
    tmp_path: Path,
    responses: list[str],
    tools: list[str] | None = None,
    cooperation: bool = False,
) -> _MockHost:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(session, settings, registry, _Loader(), model, "medium", tools=tools)
    if cooperation:
        async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
            return True, ""
        agent.approval_callback = approve
    agent.providers = {"openai": _Provider(responses)}
    return _MockHost(agent)


@pytest.mark.asyncio
async def test_run_mode_finish_success_returns_zero(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true}}', "DONE"])
    code = await run_run_mode(host, {"task": "go"})
    assert code == 0
    captured = capsys.readouterr()
    assert "done" in captured.out


@pytest.mark.asyncio
async def test_run_mode_finish_failure_returns_one(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"failed task","goal_success":false}}', "DONE"])
    code = await run_run_mode(host, {"task": "go"})
    assert code == 1
    captured = capsys.readouterr()
    assert "failed task" in captured.out


@pytest.mark.asyncio
async def test_run_mode_no_finish_returns_one(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ["DONE"])
    code = await run_run_mode(host, {"task": "go"})
    assert code == 1
    captured = capsys.readouterr()
    assert "DONE" in captured.out


@pytest.mark.asyncio
async def test_run_mode_json_output(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true,"report":{"findings":[],"findingsCount":0}}}', "DONE"])
    code = await run_run_mode(host, {"task": "go", "json": True})
    assert code == 0
    captured = capsys.readouterr()
    import json

    data = json.loads(captured.out)
    assert data["goalSuccess"] is True
    assert data["finished"] is True
    assert data["summary"] == "done"
    assert data["finish"] == {
        "finished": True,
        "goalSuccess": True,
        "summary": "done",
        "report": {"findings": [], "findingsCount": 0},
    }
    assert data["run"]["runId"]
    assert data["run"]["nodes"][0]["state"] == "completed"
    assert "unknownCost" in data["run"]["nodes"][0]["subtreeUsage"]


@pytest.mark.asyncio
async def test_run_mode_resume_reruns_last_user_message(tmp_path: Path):
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(session, settings, registry, _Loader(), model, "medium")
    agent.providers = {"openai": _MessageCapturingProvider(
        ['{"tool":"finish","args":{"summary":"replayed","goal_success":true}}', "DONE"])}
    host = _MockHost(agent)

    # Pre-populate a user message into the session context.
    agent.messages.append({"role": "user", "content": "original task"})

    code = await run_run_mode(host, {"task": "", "resume": True})
    assert code == 0
    # Verify the provider received the original task in the messages.
    captured = host.session.providers["openai"].captured_messages
    assert len(captured) >= 1
    last_msgs = captured[-1]
    last_content = " ".join(m.get("content", "") for m in last_msgs)
    assert "original task" in last_content


@pytest.mark.asyncio
async def test_run_mode_empty_task_usage_error(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ["DONE"])
    code = await run_run_mode(host, {"task": ""})
    assert code == 2
    captured = capsys.readouterr()
    assert "Usage: one run" in captured.out


def test_get_last_finish_result_helpers(tmp_path: Path):
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory({})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(session, settings, registry, _Loader(), model, "medium")

    # No finish message yet.
    result = agent.get_last_finish_result()
    assert result == {"finished": False, "goalSuccess": False, "summary": ""}

    # Manually append a finish assistant message.
    agent.messages.append({
        "role": "assistant",
        "content": [{"type": "text", "text": "ok"}],
        "goalSuccess": True,
    })
    result = agent.get_last_finish_result()
    assert result["finished"] is True
    assert result["goalSuccess"] is True
    assert result["summary"] == "ok"

    # Test get_last_user_text.
    agent.messages.append({"role": "user", "content": "hello world"})
    assert agent.get_last_user_text() == "hello world"
    agent.messages.append({"role": "user", "content": "  "})  # empty-ish
    assert agent.get_last_user_text() == "hello world"


@pytest.mark.asyncio
async def test_run_mode_answer_file(tmp_path: Path):
    """ask_user in headless mode: question written to the answer file, answer read back."""
    host = _mk_host(
        tmp_path,
        [
            '{"tool":"ask_user","args":{"question":"which dir?"}}',
            '{"tool":"finish","args":{"summary":"answered","goal_success":true}}',
            "DONE",
        ], cooperation=True,
    )
    answer_file = tmp_path / "answers.txt"
    task = asyncio.create_task(run_run_mode(host, {"task": "go", "answer_file": str(answer_file)}))
    # Wait until the question appears in the file, then write the answer.
    for _ in range(200):
        if answer_file.exists() and "which dir?" in answer_file.read_text(encoding="utf-8"):
            break
        await asyncio.sleep(0.05)
    answer_file.write_text("/tmp", encoding="utf-8")
    code = await asyncio.wait_for(task, timeout=10)
    assert code == 0
    # The answer reached the model context.
    tool_results = [m for m in host.session.messages if m.get("role") == "toolResult"]
    assert any("which dir?" in m.get("content", "") and "/tmp" in m.get("content", "") for m in tool_results)


@pytest.mark.asyncio
async def test_run_mode_no_answer_file_canned(tmp_path: Path, capsys):
    """Without --answer-file, ask_user gets a deterministic canned answer (no hang)."""
    host = _mk_host(
        tmp_path,
        [
            '{"tool":"ask_user","args":{"question":"q?"}}',
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
            "DONE",
        ], cooperation=True,
    )
    code = await run_run_mode(host, {"task": "go"})
    assert code == 0
    tool_results = [m for m in host.session.messages if m.get("role") == "toolResult"]
    assert any("No answer channel" in m.get("content", "") for m in tool_results)


@pytest.mark.asyncio
async def test_run_mode_steer_file_injects_message(tmp_path: Path):
    steer_file = tmp_path / "steer.txt"
    steer_file.write_text("", encoding="utf-8")
    session = _SteerableSession()
    host = _MockHost(session)
    run_task = asyncio.create_task(run_run_mode(host, {"task": "go", "steer_file": str(steer_file)}))
    await asyncio.sleep(0.2)
    steer_file.write_text("please use python", encoding="utf-8")
    code = await asyncio.wait_for(run_task, timeout=15)
    assert code == 0
    assert session.steered == ["please use python"]
    assert steer_file.read_text(encoding="utf-8") == ""


@pytest.mark.asyncio
async def test_run_mode_report_written(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true}}', "DONE"])
    agent_dir = tmp_path / "agentdir"
    code = await run_run_mode(host, {"task": "go", "agentDir": str(agent_dir)})
    assert code == 0
    report = agent_dir / "reports.jsonl"
    assert report.exists()
    lines = report.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["goalSuccess"] is True
    assert entry["finished"] is True
    assert entry["summary"] == "done"
    assert entry["finish"]["summary"] == "done"
    assert entry["task"] == "go"
    assert entry["exitCode"] == 0
    out = capsys.readouterr().out
    assert f"[report] {report}" in out


@pytest.mark.asyncio
async def test_run_mode_json_report_no_extra_output(tmp_path: Path, capsys):
    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true}}', "DONE"])
    agent_dir = tmp_path / "agentdir"
    code = await run_run_mode(host, {"task": "go", "json": True, "agentDir": str(agent_dir)})
    assert code == 0
    out = capsys.readouterr().out.strip()
    data = json.loads(out)
    assert data["goalSuccess"] is True
    assert data["finish"]["finished"] is True


@pytest.mark.asyncio
async def test_print_json_exposes_last_run(tmp_path: Path, capsys):
    from one.modes.print_mode import run_print_mode

    host = _mk_host(tmp_path, ["DONE"])
    assert await run_print_mode(host, {"initialMessage": "go", "mode": "json"}) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["run"]["runId"]
    assert data["run"]["nodes"][0]["subtreeUsage"]["unknownCost"] >= 0


@pytest.mark.asyncio
async def test_run_mode_rejects_armed_approval_without_transport(tmp_path: Path, capsys):
    """An armed gate without a channel must not silently execute gated tools."""
    host = _mk_host(
        tmp_path,
        ['{"tool":"finish","args":{"summary":"done","goal_success":true}}'],
    )
    host.session.set_tool_approval_enabled(True)
    code = await run_run_mode(host, {"task": "go"})
    assert code == 2
    assert "no approval channel" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_configured_approval_uses_stdin_transport_in_run_mode(tmp_path: Path):
    host = _mk_host(
        tmp_path,
        ['{"tool":"bash","args":{"command":"echo gated > %s"}}' % (tmp_path / "gated.txt"),
         '{"tool":"finish","args":{"summary":"done","goal_success":true}}'],
    )
    host.session.settings_manager.set_tool_approval(True)
    host.session.set_tool_approval_enabled(True)
    host.session.bind_approval_callback(lambda *_: asyncio.sleep(0, result=(False, "denied by test")))
    code = await run_run_mode(host, {"task": "go"})
    assert code == 0
    assert not (tmp_path / "gated.txt").exists()


@pytest.mark.asyncio
async def test_print_mode_honours_configured_approval_and_fails_closed(tmp_path: Path, capsys):
    from one.modes.print_mode import run_print_mode

    host = _mk_host(
        tmp_path,
        ['{"tool":"bash","args":{"command":"echo gated > %s"}}' % (tmp_path / "print.txt"),
         '{"tool":"finish","args":{"summary":"done","goal_success":true}}'],
    )
    host.session.settings_manager.set_tool_approval(True)
    code = await run_print_mode(host, {"mode": "text", "messages": ["go"]})
    assert code == 0
    assert not (tmp_path / "print.txt").exists()


@pytest.mark.asyncio
async def test_print_mode_rejects_non_autonomous_configuration(tmp_path: Path, capsys):
    from one.modes.print_mode import run_print_mode

    host = _mk_host(tmp_path, ['{"tool":"finish","args":{"summary":"done","goal_success":true}}'])
    host.session.set_agent_autonomous(False)
    code = await run_print_mode(host, {"mode": "text", "messages": ["go"]})
    assert code == 2
    assert "no answer channel" in capsys.readouterr().err


V2_RUN_QUESTIONS = [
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
    },
    {
        "id": "tests",
        "question": "Which tests?",
        "options": [
            {"id": "unit", "label": "Unit only"},
            {"id": "integration", "label": "Integration only"},
            {"id": "both", "label": "Unit and integration"},
        ],
        "recommended_option": "both",
        "recommendation_reason": "The change crosses a boundary.",
    },
]


@pytest.mark.asyncio
async def test_run_mode_answer_file_carries_the_full_v2_form(tmp_path: Path):
    """The question document includes options, ids and the schema version."""
    from one.modes.run_mode import HeadlessAnswerFile, _question_document

    event = {
        "type": "ask_user",
        "id": "req-1",
        "schemaVersion": 2,
        "legacy": False,
        "question": "Agent needs to clarify 2 decisions.",
        "questions": V2_RUN_QUESTIONS,
    }
    document = _question_document(event)
    assert document["schemaVersion"] == 2
    assert document["additional_text_allowed"] is True
    assert [q["id"] for q in document["questions"]] == ["scope", "tests"]
    assert [len(q["options"]) for q in document["questions"]] == [3, 3]
    assert document["questions"][0]["recommended_option"] == "module"

    path = tmp_path / "question.json"
    HeadlessAnswerFile(path).write_question(document)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["kind"] == "question"
    assert written["questions"][1]["options"][2] == {"id": "both", "label": "Unit and integration"}


@pytest.mark.asyncio
async def test_run_mode_answer_file_round_trips_a_structured_answer(tmp_path: Path):
    host = _mk_host(
        tmp_path,
        [
            json.dumps({"tool": "ask_user", "args": {"questions": V2_RUN_QUESTIONS}}),
            '{"tool":"finish","args":{"summary":"answered","goal_success":true}}',
            "DONE",
        ],
        cooperation=True,
    )
    host.session.set_agent_autonomous(False)
    answer_file = tmp_path / "answers.json"
    task = asyncio.create_task(run_run_mode(host, {"task": "go", "answer_file": str(answer_file)}))
    for _ in range(200):
        if answer_file.exists() and "Which scope?" in answer_file.read_text(encoding="utf-8"):
            break
        await asyncio.sleep(0.05)
    answer_file.write_text(
        json.dumps(
            {
                "answers": [
                    {"questionId": "scope", "selected_option": "docs"},
                    {"questionId": "tests", "selected_option": "custom", "answer_text": "Smoke only"},
                ],
                "additional_text": "Keep it minimal.",
            }
        ),
        encoding="utf-8",
    )
    code = await asyncio.wait_for(task, timeout=10)
    assert code == 0
    tool_results = [m for m in host.session.messages if m.get("role") == "toolResult"]
    payload = None
    for message in tool_results:
        content = json.loads(message.get("content", "{}"))
        if content.get("tool") == "ask_user":
            payload = json.loads(content["result"])
    assert payload is not None
    assert [a["selected_option"] for a in payload["answers"]] == ["docs", "custom"]
    assert payload["answers"][1]["answer_text"] == "Smoke only"
    assert payload["additional_text"] == "Keep it minimal."


@pytest.mark.asyncio
async def test_run_mode_no_answer_file_releases_a_form_with_recommendations(tmp_path: Path):
    host = _mk_host(
        tmp_path,
        [
            json.dumps({"tool": "ask_user", "args": {"questions": V2_RUN_QUESTIONS}}),
            '{"tool":"finish","args":{"summary":"done","goal_success":true}}',
            "DONE",
        ],
        cooperation=True,
    )
    host.session.set_agent_autonomous(False)
    code = await run_run_mode(host, {"task": "go"})
    assert code == 0
    tool_results = [m for m in host.session.messages if m.get("role") == "toolResult"]
    payload = None
    for message in tool_results:
        content = json.loads(message.get("content", "{}"))
        if content.get("tool") == "ask_user":
            payload = json.loads(content["result"])
    assert payload is not None
    assert payload["cancelled"] is True
    assert [a["selected_option"] for a in payload["answers"]] == ["module", "both"]


@pytest.mark.asyncio
async def test_run_mode_answer_file_rewrites_an_invalid_answer(tmp_path: Path):
    """A validation error is reported back instead of silently using the default."""
    host = _mk_host(
        tmp_path,
        [
            json.dumps({"tool": "ask_user", "args": {"questions": V2_RUN_QUESTIONS[:1]}}),
            '{"tool":"finish","args":{"summary":"answered","goal_success":true}}',
            "DONE",
        ],
        cooperation=True,
    )
    host.session.set_agent_autonomous(False)
    answer_file = tmp_path / "answers.json"
    task = asyncio.create_task(run_run_mode(host, {"task": "go", "answer_file": str(answer_file)}))
    for _ in range(200):
        if answer_file.exists() and "Which scope?" in answer_file.read_text(encoding="utf-8"):
            break
        await asyncio.sleep(0.05)
    answer_file.write_text(
        json.dumps({"answers": [{"questionId": "scope", "selected_option": "zzz"}]}), encoding="utf-8"
    )
    for _ in range(200):
        document = json.loads(answer_file.read_text(encoding="utf-8"))
        if document.get("error"):
            break
        await asyncio.sleep(0.05)
    assert "not one of its options" in json.loads(answer_file.read_text(encoding="utf-8"))["error"]
    answer_file.write_text(
        json.dumps({"answers": [{"questionId": "scope", "selected_option": "docs"}]}), encoding="utf-8"
    )
    code = await asyncio.wait_for(task, timeout=10)
    assert code == 0
    payload = None
    for message in host.session.messages:
        if message.get("role") == "toolResult":
            content = json.loads(message.get("content", "{}"))
            if content.get("tool") == "ask_user":
                payload = json.loads(content["result"])
    assert payload is not None
    assert payload["answers"][0]["selected_option"] == "docs"
    assert "cancelled" not in payload
