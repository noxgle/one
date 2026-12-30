# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from one.core.settings_manager import SettingsManager
from one.resources.resource_loader import DefaultResourceLoader


def _make_settings() -> SettingsManager:
    return SettingsManager.in_memory()


def _make_loader(cwd: str, agent_dir: str, settings: SettingsManager | None = None) -> DefaultResourceLoader:
    return DefaultResourceLoader(
        cwd=cwd,
        agent_dir=agent_dir,
        settings_manager=settings or _make_settings(),
    )


def test_prompt_includes_spawn_subagent_schema():
    settings = _make_settings()
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    tools = ["read", "bash", "spawn_subagent", "ask_user", "edit", "write", "grep", "find", "ls", "finish", "plan"]
    prompt = loader.get_system_prompt(selected_tools=tools)
    assert "- spawn_subagent {task, tasks?, model?, tools?, mcp_servers?, preset?, temperature?, temperatureMode?, timeout?}" in prompt
    assert "For smaller/less capable models, prefer one child with exactly one non-empty task string." in prompt
    assert "Use tasks as a non-empty list only when multiple independent parallel subtasks are explicitly requested." in prompt
    assert "Provide exactly one of task or tasks; never both." in prompt
    assert '{"task":"inspect X"}' in prompt
    assert '{"tasks":["inspect X","inspect Y"]}' in prompt
    assert "omit to inherit, [] denies MCP" in prompt
    assert "named servers restrict access within the parent ceiling and tool policy" in prompt
    assert "A preset supplies child configuration; model and temperature overrides take precedence." in prompt
    assert "- ask_user {question} or {questions:" in prompt


def test_prompt_includes_plan_schema():
    """plan schema is in TOOL_ARG_SCHEMAS and appears in the system prompt."""
    from one.resources.resource_loader import TOOL_ARG_SCHEMAS

    assert "plan" in TOOL_ARG_SCHEMAS
    assert "{plan: [{step, status}]}" in TOOL_ARG_SCHEMAS["plan"]

    settings = _make_settings()
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    tools = ["read", "bash", "plan", "finish"]
    prompt = loader.get_system_prompt(selected_tools=tools)
    assert "- plan {plan: [{step, status}]}" in prompt
    # PLANNING RULES mention the plan tool
    assert "Use the plan tool to store the plan." in prompt


def test_prompt_describes_read_arguments_and_image_handling() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")

    prompt = loader.get_system_prompt(selected_tools=["read"])

    assert "Read text" in prompt
    assert "offset=1-based line" in prompt
    assert "May truncate" in prompt
    assert "Images: read_image" in prompt


def test_prompt_describes_explicit_write_content_safety() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["write"])

    assert "content must be an explicit string" in prompt
    assert "content:'' deliberately empties" in prompt
    assert "writeContentOmitted" in prompt
    assert "<<'ONE_EOF'" in prompt
    assert "when available" in prompt


def test_prompt_describes_opencode_apply_patch_format() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["apply_patch"])

    assert "OpenCode patch format" in prompt
    assert "NOT ---/+++ unified diff" in prompt
    assert "*** Update File: file.txt" in prompt


def test_prompt_includes_plan_completion_and_reporting_integrity_rules():
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "plan", "finish"])
    assert "After creating a plan, do not call finish immediately. Execute the planned steps and verify the result first. A plan is not task completion." in prompt
    assert "Do not claim changes or verification without a successful, observed tool result." in prompt


def test_prompt_has_accurate_bash_exit_and_retry_guidance() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")

    prompt = loader.get_system_prompt(selected_tools=["bash"])

    assert "Maximum 15 total actions per task." not in prompt
    assert "exit_code" not in prompt
    assert "exitCode" in prompt
    assert "exitCode 0 means the process exited successfully, not necessarily that the task objective is complete" in prompt
    assert "verify the output" in prompt
    assert "A nonzero exitCode means the command reported failure" in prompt
    assert "Retry only if a changed command can address a recoverable cause" in prompt
    assert "Never retry identical failing commands." in prompt
    assert "max 2" not in prompt
    assert "Tool-step, time, and budget controls remain authoritative." in prompt


def test_prompt_includes_complexity_aware_planning_policy():
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "plan", "finish"])

    assert "the user explicitly requests planning, or the task is genuinely complex" in prompt
    assert "3+ dependent phases, multiple components or files, security/infrastructure/operational risk, validation or rollback gates, or required approval" in prompt
    assert "Do NOT plan simple questions, simple single-file fixes with clear requirements, straightforward tests or formatting" in prompt
    assert "User-provided phases are draft scope, not an already-created persisted plan." in prompt
    assert "Never claim that a plan exists unless the plan tool succeeded and you observed its result." in prompt


def test_prompt_limits_read_only_plan_mode_and_cooperation_approval():
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "plan", "finish"])

    assert "Do not assume every request is read-only planning." in prompt
    assert "only when Plan Mode is explicitly activated or required by task policy" in prompt
    assert "When Plan Mode is active and the tool approval gate is enabled, the existing approval callback handles the pause after successful plan creation" in prompt
    assert "Without that gate, continue according to the original execution request" in prompt
    assert "do not add another approval gate." in prompt


def test_planning_policy_precedes_action_strategy():
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "plan", "finish"])
    action_strategy_index = prompt.index("ACTION STRATEGY")

    policy_rules = (
        "Create a plan ONLY if no active plan exists",
        "simple single-file fixes with clear requirements",
        "User-provided phases are draft scope",
        "Never claim that a plan exists unless the plan tool succeeded",
        "When Plan Mode is active and the tool approval gate is enabled",
        "After creating a plan, do not call finish immediately.",
    )
    assert all(prompt.index(rule) < action_strategy_index for rule in policy_rules)


def test_prompt_includes_all_schemas_regression():
    settings = _make_settings()
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    tools = ["read", "bash", "spawn_subagent", "ask_user", "edit", "write", "grep", "find", "ls", "finish", "plan"]
    prompt = loader.get_system_prompt(selected_tools=tools)
    # Regression guards for existing schemas
    assert "- read {path, offset?, limit?, progress_summary?}" in prompt
    assert "- bash {command, timeout?, background?, progress_summary?}" in prompt
    assert '- edit {path, edits: [{oldString, newString}], progress_summary?}  # path is TOP-LEVEL' in prompt
    assert 'newString may be empty to delete' in prompt
    assert 'prefer apply_patch over overwriting the whole file with write' in prompt
    assert r'Example JSON: {"path":"a.txt","edits":[{"oldString":"a\n","newString":"b\n"}]}' in prompt
    assert "- write {path, content, progress_summary?}" in prompt
    assert "- grep {pattern, path?, progress_summary?}" in prompt
    assert "- find {pattern?, path?, type?, maxDepth?, exclude?, maxResults?, progress_summary?}" in prompt
    assert "- ls {path?, long?, sort?, recursive?, maxResults?, maxDepth?}" in prompt
    assert "- finish {summary, goal_success, report?}" in prompt
    assert "- plan {plan: [{step, status}]}" in prompt


def test_prompt_with_explicit_empty_tool_list_does_not_restore_default_tools() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")

    prompt = loader.get_system_prompt(selected_tools=[])

    assert "TOOLS (JSON only, double quotes):\n(none)" in prompt
    assert "- read {path" not in prompt


def test_prompt_with_custom_system_prompt_skips_builtins():
    settings = _make_settings()
    loader = _make_loader(
        cwd="/tmp/fake",
        agent_dir="/tmp/fake_agent",
        settings=settings,
    )
    # When system_prompt is passed to constructor, it overrides the builtin
    loader2 = DefaultResourceLoader(
        cwd="/tmp/fake",
        agent_dir="/tmp/fake_agent",
        settings_manager=settings,
        system_prompt="MY CUSTOM PROMPT",
    )
    prompt = loader2.get_system_prompt(selected_tools=["read"])
    assert "MY CUSTOM PROMPT" in prompt
    assert "__TOOLS__" not in prompt
    assert "TOOL_ARG_SCHEMAS" not in prompt


def test_get_system_prompt_default_tools():
    """get_system_prompt with no selected_tools uses defaults and still shows schemas."""
    settings = _make_settings()
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    prompt = loader.get_system_prompt()  # defaults to ["read", "bash", "edit", "write"]
    assert "- read {path, offset?, limit?, progress_summary?}" in prompt
    assert "- bash {command, timeout?, background?, progress_summary?}" in prompt
    assert '- edit {path, edits: [{oldString, newString}], progress_summary?}  # path is TOP-LEVEL' in prompt
    assert 'newString may be empty to delete' in prompt
    assert 'prefer apply_patch over overwriting the whole file with write' in prompt
    assert r'Example JSON: {"path":"a.txt","edits":[{"oldString":"a\n","newString":"b\n"}]}' in prompt


def test_prompt_reflects_actual_default_timeout():
    """Custom timeoutSec should appear in the system prompt."""
    settings = SettingsManager.in_memory({"tools": {"timeoutSec": 45}})
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    prompt = loader.get_system_prompt(selected_tools=["bash"])
    assert "Default timeout 45s if not specified." in prompt


def test_prompt_default_timeout_with_default_settings():
    """With default settings, the prompt should reflect the 30-second default."""
    settings = _make_settings()
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent", settings=settings)
    prompt = loader.get_system_prompt(selected_tools=["bash"])
    assert "Default timeout 30s if not specified." in prompt


class TestUserPrivileges:
    """Tests for _user_privileges() covering all return paths."""

    def test_user_privileges_root(self, monkeypatch):
        """When euid is 0, should return 'root'."""
        from one.resources import resource_loader

        monkeypatch.setattr(resource_loader.os, "geteuid", lambda: 0)
        assert resource_loader._user_privileges() == "root"

    def test_user_privileges_sudo_nopasswd(self, monkeypatch):
        """When sudo -n true succeeds, should return 'user(sudo nopasswd)'."""
        from unittest.mock import patch

        from one.resources import resource_loader

        monkeypatch.setattr(resource_loader.os, "geteuid", lambda: 1000)
        fake_result = type("_FakeResult", (), {"returncode": 0, "stdout": b"", "stderr": b""})()
        with patch.object(resource_loader.subprocess, "run", return_value=fake_result):
            assert resource_loader._user_privileges() == "user(sudo nopasswd)"

    def test_user_privileges_sudo_with_password(self, monkeypatch):
        """sudo -n fails but user is in sudo/wheel group → 'user(sudo)'."""
        from unittest.mock import patch

        from one.resources import resource_loader

        monkeypatch.setattr(resource_loader.os, "geteuid", lambda: 1000)

        def _fake_run(cmd, **kwargs):
            if cmd[0] == "sudo":
                return type("_FakeResult", (), {"returncode": 1, "stdout": b"", "stderr": b""})()
            if cmd[0] == "groups":
                return type("_FakeResult", (), {"returncode": 0, "stdout": "user sudo docker\n", "stderr": b""})()
            return type("_FakeResult", (), {"returncode": 1, "stdout": "", "stderr": b""})()

        with patch.object(resource_loader.subprocess, "run", side_effect=_fake_run):
            assert resource_loader._user_privileges() == "user(sudo)"

    def test_user_privileges_plain_user(self, monkeypatch):
        """sudo -n fails and no sudo/wheel group → 'user'."""
        from unittest.mock import patch

        from one.resources import resource_loader

        monkeypatch.setattr(resource_loader.os, "geteuid", lambda: 1000)

        def _fake_run(cmd, **kwargs):
            if cmd[0] == "sudo":
                return type("_FakeResult", (), {"returncode": 1, "stdout": b"", "stderr": b""})()
            if cmd[0] == "groups":
                return type("_FakeResult", (), {"returncode": 0, "stdout": "user docker\n", "stderr": b""})()
            return type("_FakeResult", (), {"returncode": 1, "stdout": "", "stderr": b""})()

        with patch.object(resource_loader.subprocess, "run", side_effect=_fake_run):
            assert resource_loader._user_privileges() == "user"


def test_apply_patch_prompt_explains_context_and_mismatch_recovery() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["apply_patch"])
    assert "prefix unchanged context lines with a space" in prompt
    assert "ambiguous hunks fail" in prompt
    assert "On mismatch re-read and rebuild the patch" in prompt


# ---------------------------------------------------------------------------
# Native multi-call protocol vs text-only JSON fallback (Issue #135)
# ---------------------------------------------------------------------------


def test_native_prompt_allows_independent_batches_and_keeps_dependencies_sequential() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "grep", "finish"], native_tool_calling=True)

    assert "ONE tool call per response" not in prompt
    assert "Each response must be a single valid tool call." not in prompt
    assert "Execution order = order of your responses." not in prompt
    assert "You may emit several independent native tool calls in one assistant response" in prompt
    assert "batch independent reads/lookups when useful" in prompt
    assert "batching is optional" in prompt
    assert "Do not batch a call whose arguments depend on another call's result" in prompt
    assert "RESPONSE FORMAT (NATIVE TOOL CALLING)" in prompt
    assert "TOOLS (native tool-calling interface; JSON argument schemas below):" in prompt
    assert "TOOLS (JSON only, double quotes):" not in prompt
    # Runtime stays authoritative: no promise that every batch overlaps.
    assert "Only an all-parallel_safe batch may run concurrently" in prompt
    assert "tools.maxParallelCalls" in prompt
    assert "abort, budget, approval and renderer gates still apply" in prompt
    assert "Control-flow tools (finish, ask_user, request_parent_input) must be the only call in a response." in prompt
    # Text-only JSON instructions must not leak into native mode.
    assert "RESPONSE FORMAT (STRICT JSON ONLY)" not in prompt
    assert "Return exactly ONE dict per response" not in prompt


def test_native_preset_protocol_does_not_reintroduce_one_call_restriction() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(
        selected_tools=["read", "grep", "finish"], base_role="CUSTOM ROLE", native_tool_calling=True
    )

    assert "CUSTOM ROLE" in prompt
    assert "# Tool Protocol" in prompt
    assert "Call the provided tools through the provider's native tool-call interface, not as JSON text." in prompt
    assert "You may emit several independent tool calls in one response" in prompt
    assert "do not batch a call whose arguments depend on another call's result" in prompt
    assert "Only an all-parallel_safe batch may run concurrently, bounded by tools.maxParallelCalls" in prompt
    assert "Control-flow tools (finish, ask_user, request_parent_input) must be the only call in a response." in prompt
    assert "Return ONLY one JSON dict per response" not in prompt
    assert "ONE tool call per response" not in prompt


def test_text_only_json_fallback_keeps_the_single_call_contract() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    prompt = loader.get_system_prompt(selected_tools=["read", "grep", "finish"])

    assert "Return exactly ONE dict per response:" in prompt
    assert "Each response must be a single valid tool call." in prompt
    assert "Return exactly ONE tool call per response; the harness loops until the task is done." in prompt
    assert "Execution order = order of your responses." in prompt
    assert "RESPONSE FORMAT (STRICT JSON ONLY)" in prompt
    # The fallback must not advertise native multi-call output it cannot parse.
    assert "NATIVE TOOL CALLING" not in prompt
    assert "several independent native tool calls" not in prompt
    assert "TOOLS (JSON only, double quotes):" in prompt
    assert "native tool-calling interface" not in prompt

    preset_prompt = loader.get_system_prompt(
        selected_tools=["read", "grep", "finish"], base_role="CUSTOM ROLE"
    )
    assert "Return ONLY one JSON dict per response:" in preset_prompt
    assert "Do not output prose, reasoning, extra fields, or text outside that JSON call." in preset_prompt
    assert "native tool-call interface" not in preset_prompt


def test_prompt_templates_leave_no_unfilled_placeholders() -> None:
    from one.resources.resource_loader import _BASE_PROMPT, _PRESET_TOOL_PROTOCOL, _apply_prompt_placeholders

    for template in (_BASE_PROMPT, _PRESET_TOOL_PROTOCOL):
        for native in (False, True):
            text = _apply_prompt_placeholders(template, "- read {}", 30, native)
            assert "__" not in text.replace("__TOOLS__", "")


def test_prompt_states_background_work_choices_accurately() -> None:
    loader = _make_loader(cwd="/tmp/fake", agent_dir="/tmp/fake_agent")
    for native in (False, True):
        prompt = loader.get_system_prompt(selected_tools=["read", "bash", "finish"], native_tool_calling=native)
        assert "a tracked bash background process group is owned and cleaned up at the session boundary" in prompt
        assert "spawn_subagent and Task DAG tools run independent agent work" in prompt
        assert "not arbitrary tool calls or persistent shell processes" in prompt


def test_runtime_selects_the_prompt_protocol_from_provider_capability(tmp_path) -> None:
    """AgentSession drives the prompt mode from supports_native_tools."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager

    settings = _make_settings()
    loader = _make_loader(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent"), settings=settings)
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.find("openai", "gpt-4.1")
    assert model is not None

    class _Native:
        supports_native_tools = True

    class _TextOnly:
        supports_native_tools = False

    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), settings, registry, loader, model, "medium",
        tools=["read", "finish"],
    )
    agent.providers = {"openai": _TextOnly()}  # type: ignore[assignment]
    text_only = agent._build_runtime_system_prompt()
    assert "Return exactly ONE tool call per response" in text_only
    assert "You may emit several independent native tool calls" not in text_only

    agent.providers = {"openai": _Native()}  # type: ignore[assignment]
    native = agent._build_runtime_system_prompt()
    assert "ONE tool call per response" not in native
    assert "You may emit several independent native tool calls in one assistant response" in native
    assert "Only an all-parallel_safe batch may run concurrently" in native


def test_legacy_loader_without_the_new_keyword_still_builds_a_prompt(tmp_path) -> None:
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager

    class _TwoArgLoader:
        def get_system_prompt(self, selected_tools=None, base_role=None):  # noqa: ARG002
            return "TWO ARG LOADER"

    class _OneArgLoader:
        def get_system_prompt(self):
            return "ONE ARG LOADER"

    class _Native:
        supports_native_tools = True

    settings = _make_settings()
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    for loader, expected in ((_TwoArgLoader(), "TWO ARG LOADER"), (_OneArgLoader(), "ONE ARG LOADER")):
        agent = AgentSession(
            SessionManager.in_memory(str(tmp_path)), settings, registry, loader, model, "medium",
            tools=["read", "finish"],
        )
        agent.providers = {"openai": _Native()}  # type: ignore[assignment]
        assert expected in agent._build_runtime_system_prompt()


def test_mcp_prompt_invocation_matches_the_selected_tool_protocol(tmp_path) -> None:
    """Native mode must not tell the model to print MCP calls as JSON (#135)."""
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.mcp import McpTool

    class _StubMcp:
        def __init__(self) -> None:
            self._tools = [McpTool(name="echo_tool", description="Echo", input_schema={"type": "object"}, server="fake")]

        def tools(self):
            return self._tools

    class _Native:
        supports_native_tools = True

    class _TextOnly:
        supports_native_tools = False

    settings = _make_settings()
    loader = _make_loader(cwd=str(tmp_path), agent_dir=str(tmp_path / "agent"), settings=settings)
    registry = ModelRegistry.create(AuthStorage.in_memory())
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    agent = AgentSession(
        SessionManager.in_memory(str(tmp_path)), settings, registry, loader, model, "medium",
        tools=["read", "finish"], mcp_manager=_StubMcp(),  # type: ignore[arg-type]
    )

    agent.providers = {"openai": _TextOnly()}  # type: ignore[assignment]
    text_only = agent._build_runtime_system_prompt()
    assert "# MCP Tools" in text_only
    assert 'Call these like any other tool (JSON: {"name": ..., "args": {...}}).' in text_only

    agent.providers = {"openai": _Native()}  # type: ignore[assignment]
    native = agent._build_runtime_system_prompt()
    assert "# MCP Tools" in native
    assert "Call these like any other tool through the native tool-call interface" in native
    assert '(JSON: {"name": ..., "args": {...}})' not in native
