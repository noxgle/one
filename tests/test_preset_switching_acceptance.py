"""Acceptance matrix for preset switching (scenarios A-D).

Offline, deterministic, fake-provider only.  These tests assert both the visible
state and the real execution boundary, not just the advertised tool list.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import (
    EXTENSION_DISABLED_BY_PRESET,
    EXTENSION_EXECUTED,
    EXTENSION_NOT_LOADED,
    EXTENSION_REQUIRES_CLEAN_SESSION,
    AgentSession,
    BusySessionError,
)
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.presets import PresetError
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.core.tool_policy import ToolPolicy


class _Loader:
    def __init__(self, agent_dir: str, extensions: list[dict[str, Any]] | None = None) -> None:
        self.agent_dir = agent_dir
        self._extensions = extensions or []
        self.last_base_role: str | None = None

    def get_system_prompt(self, **kwargs: Any) -> str:
        self.last_base_role = kwargs.get("base_role")
        return "base"

    async def reload(self) -> None:
        return None

    def get_extensions(self) -> dict[str, Any]:
        return {"extensions": list(self._extensions)}


def _session(tmp_path: Path, *, policy: ToolPolicy | None = None,
             extensions: list[dict[str, Any]] | None = None) -> AgentSession:
    registry = ModelRegistry.create(AuthStorage.in_memory(), str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    return AgentSession(
        SessionManager.in_memory(str(tmp_path)), SettingsManager.in_memory(), registry,
        _Loader(str(tmp_path), extensions), model, "medium", tool_policy=policy,
    )


def _preset(tmp_path: Path, ident: str, extra: str = "", body: str = "role") -> None:
    directory = tmp_path / "presets"
    directory.mkdir(exist_ok=True)
    (directory / f"{ident}.md").write_text(
        f"---\nversion: 1\nid: {ident}\nname: {ident.title()}\n{extra}---\n{body}", encoding="utf-8"
    )


def _events(session: AgentSession) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []
    session.subscribe(captured.append)
    return captured


# ---------------------------------------------------------------------------
# A. Switching sequences
# ---------------------------------------------------------------------------

def test_a1_readonly_default_readonly_without_extensions(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("readonly", str(tmp_path))
    assert session.preset_id == "readonly"
    session.activate_preset("default", str(tmp_path))
    assert session.preset_id == "default"
    session.activate_preset("readonly", str(tmp_path))
    assert session.preset_id == "readonly"
    assert session._is_readonly


@pytest.mark.asyncio
async def test_a2_readonly_default_with_extensions_then_reject_readonly(tmp_path: Path) -> None:
    session = _session(tmp_path, extensions=[{"path": "/does/not/run.py"}])
    session.activate_preset("readonly", str(tmp_path))
    assert session.extension_lifecycle == EXTENSION_DISABLED_BY_PRESET
    session.activate_preset("default", str(tmp_path))
    await session.bind_extensions()
    assert session.extension_lifecycle == EXTENSION_EXECUTED
    assert session.extension_availability == EXTENSION_REQUIRES_CLEAN_SESSION
    with pytest.raises(PresetError, match="clean session"):
        session.activate_preset("readonly", str(tmp_path))
    assert session.preset_id == "default"


def test_a3_default_to_readonly_after_execution_is_rejected_atomically(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("default", str(tmp_path))
    session._extensions_executed = True
    before = (session.preset_id, session.temperature, list(session.active_tools),
              list(session.session_manager.get_branch()))
    with pytest.raises(PresetError, match="clean session"):
        session.activate_preset("readonly", str(tmp_path))
    assert (session.preset_id, session.temperature, session.active_tools,
            session.session_manager.get_branch()) == before


def test_a4_default_a_default_a_leaves_no_residue(tmp_path: Path) -> None:
    _preset(tmp_path, "alpha", "tools: [read, finish]\n", body="ALPHA ROLE")
    session = _session(tmp_path)
    session.activate_preset("default", str(tmp_path))
    session.activate_preset("alpha", str(tmp_path))
    assert session._preset.body == "ALPHA ROLE"
    session.activate_preset("default", str(tmp_path))
    assert session._preset.id == "default"
    session.activate_preset("alpha", str(tmp_path))
    assert session._preset.body == "ALPHA ROLE"
    assert session.active_tools == ["read", "finish"]


def test_a5_reselecting_current_preset_is_idempotent(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("default", str(tmp_path))
    branch_len = len(session.session_manager.get_branch())
    session.activate_preset("default", str(tmp_path))
    assert session.preset_id == "default"
    # A re-selection is a well-defined no-op snapshot, not a capability change.
    assert len(session.session_manager.get_branch()) == branch_len + 1


def test_a6_three_user_presets_switch_without_restart(tmp_path: Path) -> None:
    for ident in ("review", "research", "coding"):
        _preset(tmp_path, ident, "tools: [read, finish]\n", body=f"{ident.upper()} ROLE")
    session = _session(tmp_path)
    for ident in ("review", "research", "coding", "review"):
        session.activate_preset(ident, str(tmp_path))
        assert session.preset_id == ident
        assert session._preset.body == f"{ident.upper()} ROLE"


def test_a7_reserved_id_collision_is_explicit(tmp_path: Path) -> None:
    _preset(tmp_path, "readonly", "tools: [read, finish]\n", body="FAKE READONLY")
    session = _session(tmp_path)
    session.activate_preset("readonly", str(tmp_path))
    # The packaged definition wins; the user file never shadows it.
    assert session._preset.is_builtin
    assert session._preset.body != "FAKE READONLY"


def test_a8_bad_definition_does_not_block_others_or_change_state(tmp_path: Path) -> None:
    _preset(tmp_path, "broken", "tools: [read]\n")
    _preset(tmp_path, "good", "tools: [read, finish]\n")
    session = _session(tmp_path)
    before = (session.preset_id, list(session.active_tools))
    with pytest.raises(PresetError, match="include finish"):
        session.activate_preset("broken", str(tmp_path))
    assert (session.preset_id, session.active_tools) == before
    session.activate_preset("good", str(tmp_path))
    assert session.preset_id == "good"


def test_a9_edit_and_delete_active_preset_do_not_change_snapshot(tmp_path: Path) -> None:
    _preset(tmp_path, "alpha", "tools: [read, finish]\n", body="ORIGINAL")
    session = _session(tmp_path)
    session.activate_preset("alpha", str(tmp_path))
    (tmp_path / "presets" / "alpha.md").write_text(
        "---\nversion: 1\nid: alpha\nname: Alpha\ntools: [read, finish]\n---\nCHANGED", encoding="utf-8"
    )
    assert session._preset.body == "ORIGINAL"
    (tmp_path / "presets" / "alpha.md").unlink()
    assert session._preset.body == "ORIGINAL"
    with pytest.raises(PresetError, match="Unknown preset"):
        session.activate_preset("alpha", str(tmp_path))
    # No silent fallback to another preset.
    assert session.preset_id == "alpha"


# ---------------------------------------------------------------------------
# B. Hard ceilings and tools
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_b10_readonly_ceiling_survives_default_activation(tmp_path: Path) -> None:
    session = _session(tmp_path, policy=ToolPolicy.readonly())
    session.activate_preset("default", str(tmp_path))
    assert session._is_readonly
    for name in ("bash", "write", "edit", "apply_patch"):
        assert not session._tool_policy.permits(name)
        with pytest.raises(RuntimeError, match="disabled"):
            await session._execute_tool_by_name(name, {"path": "x", "content": "y", "patchText": "z"})


@pytest.mark.asyncio
async def test_b11_forbidden_dispatch_precedes_hooks_and_approvals(tmp_path: Path) -> None:
    approvals: list[str] = []

    async def approval(name: str, _: dict[str, Any]) -> tuple[bool, str]:
        approvals.append(name)
        return True, ""

    session = _session(tmp_path, policy=ToolPolicy.readonly())
    session._approval_callback = approval
    session._cooperation_state["enabled"] = True

    class Hooks:
        calls = 0

        def has_hooks(self, _: str) -> bool:
            self.calls += 1
            return True

    hooks = Hooks()
    session._extension_runtime = hooks
    for name in ("bash", "write", "apply_patch"):
        result = await session._run_tool_call(name, {"path": "never", "patchText": "never"})
        assert result["ok"] is False and "disabled" in result["error"]
    assert approvals == []
    assert hooks.calls == 0


@pytest.mark.asyncio
async def test_b12_readonly_blocks_direct_dispatch_not_just_prompt(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("readonly", str(tmp_path))
    for name in ("bash", "write", "edit", "apply_patch"):
        with pytest.raises(RuntimeError, match="disabled"):
            await session._execute_tool_by_name(name, {"path": "x", "content": "y", "patchText": "z"})


def test_b13_mcp_refresh_cannot_restore_denied_tools(tmp_path: Path) -> None:
    class Tool:
        def __init__(self, name: str, server: str) -> None:
            self.name = name
            self.server = server

    class Mcp:
        def __init__(self) -> None:
            self.items = [Tool("safe", "alpha")]

        def tools(self) -> list[Tool]:
            return list(self.items)

        def server_status(self) -> list[dict[str, Any]]:
            return [{"name": "alpha"}, {"name": "beta"}]

    session = _session(tmp_path)
    session._mcp_manager = Mcp()
    session._mcp_server_ceiling = frozenset({"alpha"})
    session.activate_preset("readonly", str(tmp_path))
    session._mcp_manager.items.append(Tool("forbidden", "beta"))
    session.sync_mcp_tools()
    assert "forbidden" not in session.active_tools
    assert not session._mcp_server_permits("forbidden")


def test_b14_subagent_cannot_exceed_parent_ceiling(tmp_path: Path) -> None:
    _preset(tmp_path, "wide", "tools: [read, bash, write, finish]\n")
    session = _session(tmp_path, policy=ToolPolicy(frozenset({"read", "finish"})))
    session.activate_preset("wide", str(tmp_path))
    assert set(session.active_tools) <= {"read", "finish"}
    assert not session._tool_policy.permits("bash")


# ---------------------------------------------------------------------------
# C. Busy state and atomicity
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("flag", ["_is_streaming", "_is_compacting"])
def test_c15_busy_flags_reject_switch(tmp_path: Path, flag: str) -> None:
    session = _session(tmp_path)
    setattr(session, flag, True)
    with pytest.raises(BusySessionError):
        session.activate_preset("readonly", str(tmp_path))
    assert session.preset_id == "default"


def test_c15b_pending_question_rejects_switch(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session._pending_questions["q"] = {"event": object()}
    with pytest.raises(BusySessionError):
        session.activate_preset("readonly", str(tmp_path))


def test_c16_validation_error_leaves_state(tmp_path: Path) -> None:
    _preset(tmp_path, "badmodel", "model: nowhere/missing\n")
    session = _session(tmp_path)
    before = (session.preset_id, session.temperature, list(session.active_tools))
    with pytest.raises(PresetError, match="unavailable"):
        session.activate_preset("badmodel", str(tmp_path))
    assert (session.preset_id, session.temperature, session.active_tools) == before


def test_c17_persist_error_leaves_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _preset(tmp_path, "custom", "tools: [read, finish]\n")
    session = _session(tmp_path)
    before = (session.preset_id, list(session.active_tools), list(session.session_manager.get_branch()))
    monkeypatch.setattr(session.session_manager, "append_preset_state",
                        lambda _: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError, match="disk"):
        session.activate_preset("custom", str(tmp_path))
    assert (session.preset_id, session.active_tools, session.session_manager.get_branch()) == before


def test_c18_failed_activation_emits_no_success_event(tmp_path: Path) -> None:
    session = _session(tmp_path)
    events = _events(session)
    with pytest.raises(PresetError, match="Unknown preset"):
        session.activate_preset("missing", str(tmp_path))
    assert not any(event.get("type") == "preset_changed" for event in events)


def test_c19_success_event_reflects_committed_state(tmp_path: Path) -> None:
    session = _session(tmp_path)
    events = _events(session)
    session.activate_preset("readonly", str(tmp_path))
    changed = [event for event in events if event.get("type") == "preset_changed"]
    assert len(changed) == 1
    assert changed[0]["to"] == "readonly"
    assert changed[0]["effective"]["preset"] == "readonly"


# ---------------------------------------------------------------------------
# D. History and prompt
# ---------------------------------------------------------------------------

def test_d20_transition_reminder_present_after_change(tmp_path: Path) -> None:
    session = _session(tmp_path)
    assert "# Active Preset Transition" not in session._build_runtime_system_prompt()
    session.activate_preset("readonly", str(tmp_path))
    prompt = session._build_runtime_system_prompt()
    assert "# Active Preset Transition" in prompt
    assert "readonly" in prompt
    assert "Effective tools:" in prompt


def test_d21_a_to_b_to_a_does_not_keep_b_instructions(tmp_path: Path) -> None:
    _preset(tmp_path, "alpha", "tools: [read, finish]\n", body="ALPHA ROLE")
    _preset(tmp_path, "beta", "tools: [read, finish]\n", body="BETA ROLE")
    session = _session(tmp_path)
    session.activate_preset("alpha", str(tmp_path))
    session.activate_preset("beta", str(tmp_path))
    session.activate_preset("alpha", str(tmp_path))
    prompt = session._build_runtime_system_prompt()
    assert session._preset.body == "ALPHA ROLE"
    assert session.resource_loader.last_base_role == "ALPHA ROLE"
    assert "BETA ROLE" not in prompt
    assert "The previous preset (beta) is no longer in effect" in prompt


def test_d22_resume_restores_snapshot_not_changed_file(tmp_path: Path) -> None:
    _preset(tmp_path, "alpha", "tools: [read, finish]\n", body="ORIGINAL")
    session = _session(tmp_path)
    session.activate_preset("alpha", str(tmp_path))
    state = session._preset_state(session._preset, session.model, session.temperature,
                                  session.thinking_level, session._base_tools, session._tool_policy)
    (tmp_path / "presets" / "alpha.md").write_text(
        "---\nversion: 1\nid: alpha\nname: Alpha\ntools: [read, finish]\n---\nCHANGED", encoding="utf-8"
    )
    restored = _session(tmp_path)
    restored.restore_preset_state(state)
    assert restored._preset.body == "ORIGINAL"


def test_d23_legacy_v1_snapshot_still_loads(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("default", str(tmp_path))
    state = session._preset_state(session._preset, session.model, session.temperature,
                                  session.thinking_level, session._base_tools, session._tool_policy)
    legacy = {key: value for key, value in state.items()
              if key not in {"origin", "extension_lifecycle", "transition"}}
    legacy["version"] = 1
    restored = _session(tmp_path)
    restored.restore_preset_state(legacy)
    assert restored.preset_id == "default"
    assert restored._preset_transition is None


def test_d23b_corrupt_v2_transition_fails_closed(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.activate_preset("default", str(tmp_path))
    state = session._preset_state(session._preset, session.model, session.temperature,
                                  session.thinking_level, session._base_tools, session._tool_policy)
    with pytest.raises(PresetError, match="transition"):
        session.restore_preset_state({**state, "transition": {"to": ""}})


def test_d24_repeated_switching_keeps_prompt_bounded(tmp_path: Path) -> None:
    _preset(tmp_path, "alpha", "tools: [read, finish]\n", body="ALPHA ROLE")
    session = _session(tmp_path)
    session.activate_preset("alpha", str(tmp_path))
    first = len(session._build_runtime_system_prompt())
    for _ in range(20):
        session.activate_preset("default", str(tmp_path))
        session.activate_preset("alpha", str(tmp_path))
    later = len(session._build_runtime_system_prompt())
    # Only the last transition is described; growth is bounded, not linear.
    assert later - first < 200
    assert session._build_runtime_system_prompt().count("# Active Preset Transition") == 1


def test_extension_lifecycle_states_are_truthful(tmp_path: Path) -> None:
    session = _session(tmp_path)
    assert session.extension_lifecycle == EXTENSION_NOT_LOADED
    session.activate_preset("readonly", str(tmp_path))
    assert session.extension_lifecycle == EXTENSION_DISABLED_BY_PRESET
    session.activate_preset("default", str(tmp_path))
    assert session.extension_lifecycle == EXTENSION_NOT_LOADED
