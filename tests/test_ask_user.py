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
from one.resources.resource_loader import DefaultResourceLoader


class _Loader:
    def __init__(self) -> None:
        self.selected_tools: list[str] | None = None

    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        self.selected_tools = selected_tools
        return "You are a coding agent."


class _Provider:
    def __init__(self, responses: list[str]) -> None:
        self.responses = responses
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
    ) -> Any:
        from one.providers.base import ChatResult

        self.requests.append(messages)
        idx = min(self.calls, len(self.responses) - 1)
        self.calls += 1
        return ChatResult(text=self.responses[idx], raw={}, usage={}, stop_reason="stop")


def _mk_agent(
    tmp_path: Path,
    tools: list[str] | None = None,
    settings_override: dict[str, Any] | None = None,
    cooperation: bool = False,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(settings_override or {"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    agent = AgentSession(session, settings, registry, _Loader(), model, "medium", tools=tools)
    if cooperation:
        async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
            return True, ""
        agent.approval_callback = approve
    return agent


@pytest.mark.asyncio
async def test_ask_user_returns_answer(tmp_path: Path):
    """Provider calls ask_user, session waits, we answer, then finish."""
    ask_user_json = json.dumps({"tool": "ask_user", "args": {"question": "which dir?"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})

    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.providers = {"openai": _Provider([ask_user_json, finish_json])}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    question_event = asyncio.Event()
    qid = None

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            nonlocal qid
            qid = event["id"]
            question_event.set()

    agent.subscribe(on_event)

    prompt_task = asyncio.create_task(agent.prompt("go"))
    await question_event.wait()

    assert qid is not None
    ask_user_events = [e for e in events if e.get("type") == "ask_user"]
    assert len(ask_user_events) == 1
    assert ask_user_events[0]["question"] == "which dir?"

    agent.answer_question(qid, "the answer")
    await prompt_task

    # Tool result for ask_user contains the answer
    tool_results = [m for m in agent.messages if m.get("role") == "toolResult"]
    ask_user_result = next(m for m in tool_results if json.loads(m["content"]).get("tool") == "ask_user")
    content = json.loads(ask_user_result["content"])
    assert "the answer" in content.get("result", "")

    assert agent.get_last_finish_result()["finished"] is True

    answered_events = [e for e in events if e.get("type") == "ask_user_answered"]
    assert len(answered_events) == 1
    assert answered_events[0]["answer"] == "the answer"


@pytest.mark.asyncio
async def test_cooperative_text_prompt_resumes_with_safe_read_after_answer(tmp_path: Path) -> None:
    """Text-only calls receive the dynamic guidance and resume the same task."""
    (tmp_path / "chosen.txt").write_text("confirmed\n", encoding="utf-8")
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    loader = DefaultResourceLoader(
        cwd=str(tmp_path), agent_dir=str(tmp_path / "agent"), settings_manager=SettingsManager.in_memory()
    )
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, loader, model, "medium",
        tools=["read", "ask_user", "finish"],
    )

    async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    agent.approval_callback = approve
    provider = _Provider([
        json.dumps({"tool": "ask_user", "args": {"question": "Which file? I recommend chosen.txt."}}),
        json.dumps({"tool": "read", "args": {"path": "chosen.txt"}}),
        json.dumps({"tool": "finish", "args": {"summary": "read it", "goal_success": True}}),
    ])
    agent.providers = {"openai": provider}  # type: ignore[assignment]
    question = asyncio.Event()
    question_id: str | None = None

    def answer(event: dict[str, Any]) -> None:
        nonlocal question_id
        if event.get("type") == "ask_user":
            question_id = str(event["id"])
            question.set()

    agent.subscribe(answer)
    task = asyncio.create_task(agent.prompt("inspect the chosen file"))
    await question.wait()
    assert question_id is not None
    agent.answer_question(question_id, "chosen.txt")
    await task

    assert "Agent autonomy is OFF, so you may ask the human to decide." in provider.requests[0][0]["content"]
    assert any("confirmed" in message.get("content", "") for message in agent.messages if message["role"] == "toolResult")
    assert agent.get_last_finish_result()["goalSuccess"] is True


@pytest.mark.asyncio
async def test_ask_user_timeout(tmp_path: Path):
    """No answer provided within timeout; tool_call_end shows error, session continues."""
    ask_user_json = json.dumps({"tool": "ask_user", "args": {"question": "timeout?"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})

    agent = _mk_agent(
        tmp_path,
        tools=["ask_user", "finish"],
        settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}, "askUser": {"timeoutSec": 1}},
        cooperation=True,
    )
    agent.providers = {"openai": _Provider([ask_user_json, finish_json])}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    question_event = asyncio.Event()
    qid = None

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            nonlocal qid
            qid = event["id"]
            question_event.set()

    agent.subscribe(on_event)

    await agent.prompt("go")

    # No answer was ever provided; timeout should have triggered
    ask_user_end = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "ask_user"]
    assert len(ask_user_end) >= 1
    assert ask_user_end[-1]["ok"] is False
    assert "No answer received" in ask_user_end[-1].get("result", {}).get("error", "")

    assert agent.get_last_finish_result()["finished"] is True


@pytest.mark.asyncio
async def test_ask_user_requires_question(tmp_path: Path):
    """ask_user with empty args should error."""
    empty_json = json.dumps({"tool": "ask_user", "args": {}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})

    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.providers = {"openai": _Provider([empty_json, finish_json])}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")

    ask_user_end = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "ask_user"]
    assert len(ask_user_end) >= 1
    assert ask_user_end[-1]["ok"] is False
    assert "non-empty" in ask_user_end[-1].get("result", {}).get("error", "")


@pytest.mark.asyncio
async def test_ask_user_off_returns_deterministic_result_without_event_or_wait(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"])
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    result = await asyncio.wait_for(agent._run_tool_call("ask_user", {"question": "stale context?"}), timeout=0.1)

    assert result["ok"] is True
    assert result["result"] == "Agent autonomy is enabled, so ask_user is unavailable; proceed with best judgment using safe, reasonable defaults and never guess credentials or authorization."
    assert agent.get_pending_questions() == []
    assert not [event for event in events if event["type"] == "ask_user"]


def test_ask_user_is_hidden_from_prompt_when_cooperation_is_off(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["read", "ask_user", "finish"])
    loader = agent.resource_loader

    agent._build_runtime_system_prompt()
    assert loader.selected_tools == ["read", "finish"]

    async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    agent.approval_callback = approve
    agent._build_runtime_system_prompt()
    assert loader.selected_tools == ["read", "ask_user", "finish"]


def test_default_prompt_has_mode_aware_cooperation_guidance(tmp_path: Path) -> None:
    """The default prompt never contradicts the current ask_user capability."""
    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    loader = DefaultResourceLoader(
        cwd=str(tmp_path), agent_dir=str(tmp_path / "agent"), settings_manager=SettingsManager.in_memory()
    )
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, loader, model, "medium",
        tools=["read", "ask_user", "finish"],
    )

    off_prompt = agent._build_runtime_system_prompt()
    assert "Autonomous mode: do not ask the user." not in off_prompt
    assert "Agent autonomy is ON, so ask_user is unavailable" in off_prompt
    assert "- ask_user " not in off_prompt

    async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    agent.approval_callback = approve
    on_prompt = agent._build_runtime_system_prompt()
    assert "Agent autonomy is OFF, so you may ask the human to decide." in on_prompt
    assert "- ask_user " in on_prompt
    assert "questions:[{id, question, options:[{id,label}]x3, recommended_option" in on_prompt
    assert '"tool":"ask_user"' in on_prompt
    assert "Never put a request for missing information in finish.summary" in on_prompt


def test_cooperation_prompt_handles_tools_excluding_ask_user_and_custom_loader(tmp_path: Path) -> None:
    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None

    class _CustomLoader:
        def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
            return "CUSTOM SYSTEM PROMPT"

    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, _CustomLoader(), model, "medium",
        tools=["read", "finish"],
    )

    async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    agent.approval_callback = approve
    prompt = agent._build_runtime_system_prompt()
    assert "CUSTOM SYSTEM PROMPT" in prompt
    assert "Agent autonomy is OFF, but ask_user is unavailable" in prompt
    assert "Do not call a nonexistent human-question tool." in prompt

    active_agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry, _CustomLoader(), model, "medium",
        tools=["read", "ask_user", "finish"],
    )
    active_agent.approval_callback = approve
    active_prompt = active_agent._build_runtime_system_prompt()
    assert "CUSTOM SYSTEM PROMPT" in active_prompt
    assert "Agent autonomy is OFF, so you may ask the human to decide." in active_prompt


@pytest.mark.asyncio
async def test_disabling_cooperation_releases_pending_question(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    released = asyncio.Event()
    agent.subscribe(lambda event: released.set() if event["type"] == "ask_user_released" else None)

    task = asyncio.create_task(agent._ask_user({"question": "continue?"}))
    await asyncio.sleep(0)
    assert len(agent.get_pending_questions()) == 1

    agent.approval_callback = None
    result = await task

    assert released.is_set()
    assert result["output"] == "Agent autonomy is enabled, so ask_user is unavailable; proceed with best judgment using safe, reasonable defaults and never guess credentials or authorization."
    assert agent.get_pending_questions() == []


@pytest.mark.asyncio
async def test_answer_question_ignores_released_or_duplicate_answers(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    task = asyncio.create_task(agent._ask_user({"question": "continue?"}))
    await asyncio.sleep(0)
    question_id = agent.get_pending_questions()[0]["id"]

    agent.approval_callback = None
    agent.answer_question(question_id, "late answer")
    result = await task

    assert result["output"] == "Agent autonomy is enabled, so ask_user is unavailable; proceed with best judgment using safe, reasonable defaults and never guess credentials or authorization."
    assert not [event for event in events if event["type"] == "ask_user_answered"]

    async def approve(_tool: str, _args: dict[str, Any]) -> tuple[bool, str]:
        return True, ""

    agent.approval_callback = approve
    duplicate_task = asyncio.create_task(agent._ask_user({"question": "again?"}))
    await asyncio.sleep(0)
    duplicate_id = agent.get_pending_questions()[0]["id"]
    agent.answer_question(duplicate_id, "first answer")
    agent.answer_question(duplicate_id, "second answer")
    duplicate_result = await duplicate_task

    assert duplicate_result["output"] == "first answer"
    answered_events = [event for event in events if event["type"] == "ask_user_answered"]
    assert answered_events == [{"type": "ask_user_answered", "id": duplicate_id, "answer": "first answer"}]


@pytest.mark.asyncio
async def test_ask_user_cancellation_clears_pending_question(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    task = asyncio.create_task(agent._ask_user({"question": "cancel?"}))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert agent.get_pending_questions() == []


@pytest.mark.asyncio
async def test_answer_question_unknown_id(tmp_path: Path):
    """Calling answer_question with a nonexistent id raises ValueError."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    with pytest.raises(ValueError):
        agent.answer_question("nope", "x")


@pytest.mark.asyncio
async def test_get_pending_questions(tmp_path: Path):
    """get_pending_questions returns the current pending ask_user questions."""
    ask_user_json = json.dumps({"tool": "ask_user", "args": {"question": "which dir?"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})

    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.providers = {"openai": _Provider([ask_user_json, finish_json])}

    question_event = asyncio.Event()
    qid = None

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            nonlocal qid
            qid = event["id"]
            question_event.set()

    agent.subscribe(on_event)

    prompt_task = asyncio.create_task(agent.prompt("go"))
    await question_event.wait()

    assert agent.get_pending_questions() == [
        {"id": qid, "question": "which dir?", "legacy": True, "schemaVersion": 1, "questions": []}
    ]

    agent.answer_question(qid, "the answer")
    await prompt_task


@pytest.mark.asyncio
async def test_ask_user_abort_cancels_wait(tmp_path: Path):
    """Aborting the session during a pending ask_user cancels the wait."""
    ask_user_json = json.dumps({"tool": "ask_user", "args": {"question": "halt?"}})
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})

    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.providers = {"openai": _Provider([ask_user_json, finish_json])}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    question_event = asyncio.Event()
    qid = None

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            nonlocal qid
            qid = event["id"]
            question_event.set()

    agent.subscribe(on_event)

    prompt_task = asyncio.create_task(agent.prompt("go"))
    await question_event.wait()

    await agent.abort()
    await prompt_task

    assert agent.get_last_finish_result()["finished"] is False

    ask_user_end = [e for e in events if e.get("type") == "tool_call_end" and e.get("tool") == "ask_user"]
    assert len(ask_user_end) >= 1
    assert ask_user_end[-1].get("aborted") is True


@pytest.mark.asyncio
async def test_ask_user_structured_questions_validation_and_answer(tmp_path: Path):
    """1-5 closed questions, runtime IDs, one structured tool result."""
    payload = {
        "tool": "ask_user",
        "args": {
            "questions": [
                {"question": "Keep the structure?", "recommendation": "yes", "recommendation_reason": "Used elsewhere."},
                {"question": "Add integration tests?", "recommendation": "yes", "recommendation_reason": "Touches modes."},
            ]
        },
    }
    finish_json = json.dumps({"tool": "finish", "args": {"summary": "done", "goal_success": True}})
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.providers = {"openai": _Provider([json.dumps(payload), finish_json])}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)
    question_event = asyncio.Event()
    qid_holder: dict[str, str] = {}

    def on_event(event: dict[str, Any]) -> None:
        if event.get("type") == "ask_user":
            qid_holder["id"] = event["id"]
            question_event.set()

    agent.subscribe(on_event)
    task = asyncio.create_task(agent.prompt("go"))
    await question_event.wait()

    event = next(e for e in events if e.get("type") == "ask_user")
    assert event["legacy"] is False
    assert event["schemaVersion"] == 1
    # v1 questions are adapted to two synthetic options and a runtime id.
    assert [q["id"] for q in event["questions"]] == [f"{qid_holder['id']}-1", f"{qid_holder['id']}-2"]
    assert [[o["id"] for o in q["options"]] for q in event["questions"]] == [["yes", "no"], ["yes", "no"]]
    assert [q["recommended_option"] for q in event["questions"]] == ["yes", "yes"]
    pending = agent.get_pending_questions()[0]
    assert [q["recommendation"] for q in pending["questions"]] == ["yes", "yes"]

    structured = {
        "answers": [
            {"questionId": f"{qid_holder['id']}-1", "selected_option": "yes"},
            {"questionId": f"{qid_holder['id']}-2", "selected_option": "no"},
        ],
        "additional_text": "Tests later.",
    }
    agent.answer_question(qid_holder["id"], structured)
    await task

    tool_results = [m for m in agent.messages if m.get("role") == "toolResult"]
    content = json.loads(next(m for m in tool_results if json.loads(m["content"]).get("tool") == "ask_user")["content"])
    result = json.loads(content["result"])
    assert result["additional_text"] == "Tests later."
    assert [a["selected_option"] for a in result["answers"]] == ["yes", "no"]
    assert [a["recommended_option"] for a in result["answers"]] == ["yes", "yes"]
    assert result["answers"][0]["selected_label"] == "Yes"
    assert all(a["answer_text"] is None for a in result["answers"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args,message",
    [
        ({"questions": []}, "non-empty list"),
        ({"questions": [{"question": "a", "recommendation": "maybe", "recommendation_reason": "x"}]}, "yes or no"),
        ({"questions": [{"question": "a", "recommendation": "yes"}]}, "recommendation_reason"),
        ({"questions": [{"question": f"q{i}", "recommendation": "yes", "recommendation_reason": "x"} for i in range(9)]}, "at most 8"),
    ],
)
async def test_ask_user_structured_validation_errors(tmp_path: Path, args: dict[str, Any], message: str):
    from one.core.agent_session import _AbortSignal  # noqa: F401 - imported for parity/documentation

    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    with pytest.raises(RuntimeError, match=message):
        await agent._ask_user(args)


V2_QUESTIONS = [
    {
        "id": "compatibility",
        "question": "How should compatibility be kept?",
        "options": [
            {"id": "full", "label": "Keep full compatibility"},
            {"id": "migration", "label": "Keep compatibility through a migration window"},
            {"id": "remove", "label": "Remove the old configuration in this version"},
        ],
        "recommended_option": "migration",
        "recommendation_reason": "A migration window avoids a sudden behaviour change.",
    },
    {
        "id": "scope",
        "question": "Where should the new setting live?",
        "options": [
            {"id": "global", "label": "Global settings.json"},
            {"id": "project", "label": "Project .one/settings.json"},
            {"id": "both", "label": "Both scopes"},
        ],
        "recommended_option": "global",
        "recommendation_reason": "Global keeps behaviour consistent across projects.",
    },
]


@pytest.mark.asyncio
async def test_ask_user_v2_options_are_preserved_in_event_and_pending(tmp_path: Path):
    """v2 questions keep model-owned ids, three options and the recommendation."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    agent.set_agent_autonomous(False)
    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    assert len(agent.get_pending_questions()) == 1
    request_id = agent.get_pending_questions()[0]["id"]
    event = next(e for e in events if e.get("type") == "ask_user")
    assert event["schemaVersion"] == 2
    assert [q["id"] for q in event["questions"]] == ["compatibility", "scope"]
    assert [len(q["options"]) for q in event["questions"]] == [3, 3]
    assert event["questions"][0]["options"][1] == {
        "id": "migration",
        "label": "Keep compatibility through a migration window",
    }
    assert [q["recommended_option"] for q in event["questions"]] == ["migration", "global"]

    agent.answer_question(
        request_id,
        {
            "answers": [
                {"questionId": "compatibility", "selected_option": "migration"},
                {"questionId": "scope", "selected_option": "custom", "answer_text": "Global, then project."},
            ],
            "additional_text": "Migrate existing files.",
        },
    )
    result = await task
    payload = json.loads(result["output"])
    assert payload["additional_text"] == "Migrate existing files."
    assert [a["selected_option"] for a in payload["answers"]] == ["migration", "custom"]
    assert payload["answers"][1]["answer_text"] == "Global, then project."
    assert [a["recommended_option"] for a in payload["answers"]] == ["migration", "global"]
    assert payload["answers"][0]["selected_label"] == "Keep compatibility through a migration window"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "args,message",
    [
        (
            {"questions": [{"id": "q", "question": "a", "options": V2_QUESTIONS[0]["options"][:2],
                           "recommended_option": "full", "recommendation_reason": "x"}]},
            "exactly 3 options",
        ),
        (
            {"questions": [{"id": "q", "question": "a",
                           "options": V2_QUESTIONS[0]["options"] + [{"id": "full", "label": "Keep full compatibility"}],
                           "recommended_option": "full", "recommendation_reason": "x"}]},
            "exactly 3 options",
        ),
        (
            {"questions": [{"id": "q", "question": "a",
                           "options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}, {"id": "c", "label": "C"}],
                           "recommended_option": "a", "recommendation_reason": "x"}]},
            "duplicate option id",
        ),
        (
            {"questions": [{"id": "q", "question": "a",
                           "options": [{"id": "a", "label": "Same"}, {"id": "b", "label": "Same"}, {"id": "c", "label": "C"}],
                           "recommended_option": "a", "recommendation_reason": "x"}]},
            "duplicate option label",
        ),
        (
            {"questions": [{"id": "q", "question": "a",
                           "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}, {"id": "c", "label": "C"}],
                           "recommended_option": "zzz", "recommendation_reason": "x"}]},
            "must reference one of its options",
        ),
        (
            {"questions": [{"id": "q", "question": "a",
                           "options": [{"id": "a", "label": "A"}, {"id": "b", "label": ""}, {"id": "c", "label": "C"}],
                           "recommended_option": "a", "recommendation_reason": "x"}]},
            "requires non-empty 'label'",
        ),
        (
            {"questions": [{"question": "a", "options": V2_QUESTIONS[0]["options"],
                           "recommended_option": "full", "recommendation_reason": "x"}]},
            "requires a non-empty 'id'",
        ),
        (
            {"questions": [dict(V2_QUESTIONS[0]), dict(V2_QUESTIONS[0])]},
            "must not repeat the same text",
        ),
        (
            {"questions": [dict(V2_QUESTIONS[0]), {**V2_QUESTIONS[1], "id": "compatibility"}]},
            "duplicate id",
        ),
        (
            {"questions": [V2_QUESTIONS[0], {"question": "b", "recommendation": "yes", "recommendation_reason": "x"}]},
            "must not mix",
        ),
    ],
)
async def test_ask_user_v2_validation_errors(tmp_path: Path, args: dict[str, Any], message: str):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    with pytest.raises(RuntimeError, match=message):
        await agent._ask_user(args)


@pytest.mark.asyncio
async def test_ask_user_v2_rejects_incomplete_or_stale_answers(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = agent.get_pending_questions()[0]["id"]

    with pytest.raises(ValueError, match="exactly 2 question"):
        agent.answer_question(request_id, {"answers": [{"questionId": "compatibility", "selected_option": "full"}]})
    with pytest.raises(ValueError, match="missing answer for question 'scope'"):
        agent.answer_question(
            request_id,
            {"answers": [{"questionId": "compatibility", "selected_option": "full"},
                         {"questionId": "other", "selected_option": "full"}]},
        )
    with pytest.raises(ValueError, match="not one of its options"):
        agent.answer_question(
            request_id,
            {"answers": [{"questionId": "compatibility", "selected_option": "nope"},
                         {"questionId": "scope", "selected_option": "global"}]},
        )
    with pytest.raises(ValueError, match="requires 'answer_text'"):
        agent.answer_question(
            request_id,
            {"answers": [{"questionId": "compatibility", "selected_option": "custom"},
                         {"questionId": "scope", "selected_option": "global"}]},
        )
    with pytest.raises(ValueError, match="must not carry 'answer_text'"):
        agent.answer_question(
            request_id,
            {"answers": [{"questionId": "compatibility", "selected_option": "full", "answer_text": "why"},
                         {"questionId": "scope", "selected_option": "global"}]},
        )
    # A rejected answer must not release the pending question.
    assert agent.get_pending_questions()
    agent.answer_question(
        request_id,
        {"answers": [{"questionId": "compatibility", "selected_option": "full"},
                     {"questionId": "scope", "selected_option": "project"}]},
    )
    result = await task
    assert json.loads(result["output"])["answers"][0]["selected_label"] == "Keep full compatibility"


@pytest.mark.asyncio
async def test_ask_user_v2_accepts_four_to_eight_questions(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    questions = [
        {
            "id": f"q{i}",
            "question": f"Decision {i}?",
            "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}, {"id": "c", "label": "C"}],
            "recommended_option": "a",
            "recommendation_reason": "A is simplest.",
        }
        for i in range(8)
    ]
    task = asyncio.create_task(agent._ask_user({"questions": questions}))
    await asyncio.sleep(0)
    request_id = agent.get_pending_questions()[0]["id"]
    agent.answer_question(
        request_id,
        {"answers": [{"questionId": f"q{i}", "selected_option": "a"} for i in range(8)]},
    )
    result = await task
    assert len(json.loads(result["output"])["answers"]) == 8


@pytest.mark.asyncio
async def test_ask_user_release_uses_a_valid_structured_payload(tmp_path: Path):
    """Enabling autonomy mid-form must not produce an unparseable tool result."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=True)
    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    agent.set_agent_autonomous(True)
    result = await task
    payload = json.loads(result["output"])
    assert payload["cancelled"] is True
    assert [a["selected_option"] for a in payload["answers"]] == ["migration", "global"]
    assert all(a["answer_text"] is None for a in payload["answers"])


@pytest.mark.asyncio
async def test_ask_user_rejects_plain_text_for_a_form(tmp_path: Path):
    """A bare string cannot answer a multi-question form (no correlation)."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = agent.get_pending_questions()[0]["id"]
    with pytest.raises(ValueError, match="multi-question form"):
        agent.answer_question(request_id, "yes")
    # The rejected answer must not release the question.
    assert agent.get_pending_questions()
    agent.answer_question(
        request_id,
        {"answers": [{"questionId": "compatibility", "selected_option": "full"},
                     {"questionId": "scope", "selected_option": "global"}]},
    )
    await task


@pytest.mark.asyncio
async def test_ask_user_cancel_without_answers_uses_recommendations(tmp_path: Path):
    """The documented ``cancelled`` payload needs no hand-built answers."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = agent.get_pending_questions()[0]["id"]
    agent.answer_question(request_id, {"cancelled": True, "reason": "client closed"})
    payload = json.loads((await task)["output"])
    assert payload["cancelled"] is True
    assert payload["reason"] == "client closed"
    assert [a["selected_option"] for a in payload["answers"]] == ["migration", "global"]
    assert all(a["answer_text"] is None for a in payload["answers"])


@pytest.mark.asyncio
async def test_ask_user_reserves_the_custom_option_id(tmp_path: Path):
    """``custom`` is runtime-owned; a model option with that id is rejected."""
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    with pytest.raises(RuntimeError, match="reserved for the runtime"):
        await agent._ask_user(
            {
                "questions": [
                    {
                        "id": "scope",
                        "question": "Which?",
                        "options": [
                            {"id": "custom", "label": "A"},
                            {"id": "b", "label": "B"},
                            {"id": "c", "label": "C"},
                        ],
                        "recommended_option": "b",
                        "recommendation_reason": "x",
                    }
                ]
            }
        )


@pytest.mark.asyncio
async def test_ask_user_missing_answer_names_the_question(tmp_path: Path):
    agent = _mk_agent(tmp_path, tools=["ask_user", "finish"], cooperation=False)
    agent.set_agent_autonomous(False)
    task = asyncio.create_task(agent._ask_user({"questions": V2_QUESTIONS}))
    await asyncio.sleep(0)
    request_id = agent.get_pending_questions()[0]["id"]
    with pytest.raises(ValueError, match="missing answer for question 'scope'"):
        agent.answer_question(
            request_id,
            {"answers": [{"questionId": "compatibility", "selected_option": "full"},
                         {"questionId": "other", "selected_option": "full"}]},
        )
    agent.answer_question(
        request_id,
        {"answers": [{"questionId": "compatibility", "selected_option": "full"},
                     {"questionId": "scope", "selected_option": "global"}]},
    )
    await task
