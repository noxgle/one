# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import time
from collections.abc import Callable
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


class _ProviderWithUsage:
    """Provider that returns a response with specific usage counts."""

    def __init__(self, responses: list[str], usage: dict[str, int] | None = None) -> None:
        self.responses = responses
        self.usage = usage or {"prompt_tokens": 0, "completion_tokens": 0}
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
        return ChatResult(
            text=self.responses[idx],
            raw={},
            usage={"prompt_tokens": self.usage["prompt_tokens"], "completion_tokens": self.usage["completion_tokens"]},
            stop_reason="stop",
        )


def _mk_agent(
    tmp_path: Path,
    tools: list[str] | None = None,
    settings_override: dict[str, Any] | None = None,
) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    settings = SettingsManager.in_memory(settings_override or {"tools": {"maxSteps": 4, "timeoutSec": 5}})
    session = SessionManager.in_memory(str(tmp_path))
    return AgentSession(session, settings, registry, _Loader(), model, "medium", tools=tools)


def test_budget_settings_defaults() -> None:
    """Budget limits default to 0 (unlimited)."""
    settings = SettingsManager.in_memory()
    assert settings.get_budget_max_tokens() == 0
    assert settings.get_budget_max_time_sec() == 0


def test_budget_settings_from_file(tmp_path: Path) -> None:
    """Budget values read from settings.json override defaults."""
    settings_dir = tmp_path / ".one"
    settings_dir.mkdir()
    (settings_dir / "settings.json").write_text(
        json.dumps({"budget": {"maxTokens": 5000, "maxTimeSec": 120}}),
        encoding="utf-8",
    )
    settings = SettingsManager.create(cwd=str(tmp_path), agent_dir=str(settings_dir))
    assert settings.get_budget_max_tokens() == 5000
    assert settings.get_budget_max_time_sec() == 120


@pytest.mark.asyncio
async def test_token_budget_stops_turn(tmp_path: Path) -> None:
    """When total tokens exceed maxTokens, the turn ends with budget_exceeded."""
    agent = _mk_agent(tmp_path, settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}, "budget": {"maxTokens": 1}})
    provider = _ProviderWithUsage(
        responses=[
            json.dumps({"tool": "bash", "args": {"command": "echo hi"}}),
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 0},
    )
    agent.providers = {"openai": provider}

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("do it")

    # The provider was called exactly once (step 1: 0 tokens < 1, makes tool call).
    assert provider.calls == 1

    # The final assistant message has stopReason "budget_exceeded".
    assistant_msgs = [m for m in agent.messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) >= 1
    last_assistant = assistant_msgs[-1]
    assert last_assistant.get("stopReason") == "budget_exceeded"
    last_text = last_assistant.get("content", [{}])[0].get("text", "") if isinstance(last_assistant.get("content"), list) else ""
    assert "Token budget reached" in last_text

    # A budget_exceeded event was emitted.
    budget_events = [e for e in events if e.get("type") == "budget_exceeded"]
    assert len(budget_events) >= 1
    assert budget_events[-1]["kind"] == "token_budget"


@pytest.mark.asyncio
async def test_time_budget_stops_turn(tmp_path: Path) -> None:
    """When elapsed time exceeds maxTimeSec, the turn ends without calling the provider."""
    agent = _mk_agent(tmp_path, settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}, "budget": {"maxTimeSec": 1}})
    provider = _ProviderWithUsage(
        responses=[
            "final answer",
        ],
        usage={"prompt_tokens": 0, "completion_tokens": 0},
    )
    agent.providers = {"openai": provider}

    # Simulate that the session "started" 10 seconds ago.
    agent._session_started_at = time.monotonic() - 10

    events: list[dict[str, Any]] = []
    agent.subscribe(events.append)

    await agent.prompt("go")

    # The provider should NOT have been called.
    assert provider.calls == 0

    # The final assistant message has stopReason "budget_exceeded".
    assistant_msgs = [m for m in agent.messages if m.get("role") == "assistant"]
    assert len(assistant_msgs) >= 1
    last_assistant = assistant_msgs[-1]
    assert last_assistant.get("stopReason") == "budget_exceeded"
    last_text = last_assistant.get("content", [{}])[0].get("text", "") if isinstance(last_assistant.get("content"), list) else ""
    assert "Time budget reached" in last_text

    # A budget_exceeded event was emitted.
    budget_events = [e for e in events if e.get("type") == "budget_exceeded"]
    assert len(budget_events) >= 1
    assert budget_events[-1]["kind"] == "time_budget"


def test_legacy_budget_limits_default_to_zero_when_the_group_is_unusable() -> None:
    """A `budget` group the getter cannot read still leaves the defaults in place."""
    assert SettingsManager.in_memory({"budget": None}).get_budget_max_tokens() == 0
    assert SettingsManager.in_memory({"budget": None}).get_budget_max_time_sec() == 0


@pytest.mark.parametrize(
    ("name", "getter"),
    [("maxTokens", "get_budget_max_tokens"), ("maxTimeSec", "get_budget_max_time_sec")],
)
def test_stored_non_finite_legacy_budget_names_the_setting(name: str, getter: str) -> None:
    """A `budget` value already in a settings file raises ValueError, not OverflowError (#137 review P3).

    JSON parses ``1e999`` as ``inf`` and a hand-edited file can still hold one, so the
    getter keeps its own guard: ``int(inf)`` raising ``OverflowError`` from
    ``AgentSession._budget_exceeded()`` crashed the model loop with an exception class no
    caller expected.  A value that cannot be converted now names the setting on the
    ValueError-only settings contract.
    """
    settings = SettingsManager.in_memory({"budget": {name: float("inf")}})
    with pytest.raises(ValueError, match=f"budget.{name} must be a finite number"):
        getattr(settings, getter)()
    # Not an OverflowError leaking past the settings surface.
    with pytest.raises(ValueError):
        getattr(settings, getter)()


def test_budget_limit_conversion_keeps_values_it_could_already_use() -> None:
    """No config that used to work becomes unusable (#137 review P3).

    ``budget`` was never validated on write, so floats and arbitrarily large integers are
    in existing files and ``int()`` handles both.  A huge limit means "effectively no
    limit" in ``_budget_exceeded()``, which is what it always meant.
    """
    settings = SettingsManager.in_memory({"budget": {"maxTokens": 10 ** 400, "maxTimeSec": 12.9}})
    assert settings.get_budget_max_tokens() == 10 ** 400
    assert settings.get_budget_max_time_sec() == 12


@pytest.mark.asyncio
async def test_non_finite_stored_budget_raises_value_error_not_overflow_in_the_loop(
    tmp_path: Path,
) -> None:
    """The model loop reports the broken setting instead of dying on OverflowError (#137 review P3).

    ``_budget_exceeded()`` runs on every step, so an uncaught conversion failure was a
    crash in the middle of a turn.  The settings surface cannot persist such a value any
    more; this is the guard for a ``settings.json`` the user edited by hand.
    """
    agent = _mk_agent(tmp_path, settings_override={"tools": {"maxSteps": 4, "timeoutSec": 5}})
    agent.settings_manager = SettingsManager.in_memory(
        {"tools": {"maxSteps": 4, "timeoutSec": 5}, "budget": {"maxTimeSec": float("inf")}}
    )
    with pytest.raises(ValueError, match="budget.maxTimeSec must be a finite number"):
        agent._budget_exceeded()
