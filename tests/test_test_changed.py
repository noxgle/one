"""Tests for scripts/test_changed.py, the change-aware test selector."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.test_changed import RULES, select_tests

REPO_ROOT = Path(__file__).resolve().parent.parent


AVAILABLE = {
    "tests/test_providers.py",
    "tests/test_provider_payloads.py",
    "tests/test_extra_providers.py",
    "tests/test_ollama_provider.py",
    "tests/test_provider_timeout_regression.py",
    "tests/test_llama_cpp_adapter.py",
    "tests/test_strata_adapter.py",
    "tests/test_codex_affinity.py",
    "tests/test_codex_cache_fallback.py",
    "tests/test_provider_cache_telemetry.py",
    "tests/test_temperature.py",
    "tests/test_sampling.py",
    "tests/test_thinking_levels.py",
    "tests/test_agent_timeouts_limits.py",
    "tests/test_agent_retry_abort.py",
    "tests/test_stream_suppression.py",
    "tests/test_event_snapshots.py",
    "tests/test_tools.py",
    "tests/test_apply_patch.py",
    "tests/test_agent_tool_calls.py",
    "tests/test_agent_tool_parsing.py",
    "tests/test_plan_tool.py",
    "tests/test_ask_user.py",
    "tests/test_approval.py",
    "tests/test_budget.py",
    "tests/test_tool_output_pruning.py",
    "tests/test_read_image_tool.py",
    "tests/test_unlimited_steps.py",
    "tests/test_capability_error_policy.py",
    "tests/test_manual_command_policy.py",
    "tests/test_tool_text_protocols.py",
    "tests/test_subagents.py",
    "tests/test_spawn_subagent_errors.py",
    "tests/test_web_connect.py",
    "tests/test_web_connect_runtime.py",
    "tests/test_write_tool_diagnostic.py",
    "tests/test_agent_runtime_facade.py",
    "tests/test_agent_steering.py",
    "tests/test_activity_watchdog.py",
    "tests/test_context_budget.py",
    "tests/test_elapsed_timing.py",
    "tests/test_steering_mode_queue.py",
    "tests/test_system_prompt.py",
    "tests/test_tui_commands.py",
    "tests/test_tui_snapshots.py",
    "tests/test_tui_runtime_boundary.py",
    "tests/test_interactive_mode.py",
    "tests/test_rpc_mode.py",
    "tests/test_rpc_snapshots.py",
    "tests/test_image_cli_rpc.py",
    "tests/test_cli_presets.py",
    "tests/test_session_manager.py",
    "tests/test_session_branching_export.py",
    "tests/test_persistence.py",
    "tests/test_checkpoints.py",
    "tests/test_agent_checkpoint_integration.py",
    "tests/test_durable_evidence.py",
    "tests/test_handoff.py",
    "tests/test_preset_sessions.py",
    "tests/test_subagent_history.py",
    "tests/test_mcp.py",
    "tests/test_mcp_shutdown.py",
    "tests/test_preset_mcp_diagnostics.py",
    "tests/test_subagent_mcp_servers.py",
    "tests/test_tui_mcp_browser.py",
    "tests/test_presets.py",
    "tests/test_preset_runtime.py",
    "tests/test_preset_sessions.py",
    "tests/test_preset_switching_acceptance.py",
    "tests/test_subagent_presets.py",
    "tests/test_tui_preset_shortcut.py",
    "tests/test_settings.py",
    "tests/test_config_paths.py",
    "tests/test_auth_precedence.py",
    "tests/test_provider_payloads.py",
    "tests/test_model_catalog.py",
    "tests/test_pricing_registry.py",
    "tests/test_compaction.py",
    "tests/test_compaction_fidelity.py",
    "tests/test_compaction_v2.py",
    "tests/test_compaction_native_provider.py",
    "tests/test_compaction_native_session.py",
    "tests/test_compaction_native.py",
    "tests/test_compaction_prefix_reuse.py",
    "tests/test_run_budget.py",
    "tests/test_run_context.py",
    "tests/test_doctor_checks.py",
    "tests/test_sdk_smoke.py",
    "tests/test_cross_platform_smoke.py",
}


def _select(files: list[str]):
    return select_tests(files, available_tests=set(AVAILABLE))


def test_provider_change_selects_provider_tests_and_agent_contracts() -> None:
    selection = _select(["one/providers/openai_compatible.py"])
    assert not selection.full
    assert "tests/test_providers.py" in selection.tests
    assert "tests/test_provider_payloads.py" in selection.tests
    assert "tests/test_agent_timeouts_limits.py" in selection.tests
    assert "tests/test_event_snapshots.py" in selection.tests
    assert selection.rules and selection.rules[0].startswith("providers")


def test_tool_change_includes_approval_budget_and_parsing_contracts() -> None:
    selection = _select(["one/tools/bash.py"])
    assert not selection.full
    for expected in (
        "tests/test_tools.py",
        "tests/test_approval.py",
        "tests/test_budget.py",
        "tests/test_agent_tool_parsing.py",
        "tests/test_capability_error_policy.py",
    ):
        assert expected in selection.tests


def test_agent_session_change_includes_event_and_timeout_contracts() -> None:
    selection = _select(["one/core/agent_session.py"])
    assert not selection.full
    assert "tests/test_agent_retry_abort.py" in selection.tests
    assert "tests/test_agent_timeouts_limits.py" in selection.tests
    assert "tests/test_event_snapshots.py" in selection.tests


def test_multiple_areas_are_merged_without_duplicates() -> None:
    selection = _select(["one/providers/base.py", "one/tools/write.py", "one/core/agent_session.py"])
    assert not selection.full
    assert len(selection.tests) == len(set(selection.tests))
    assert "tests/test_providers.py" in selection.tests
    assert "tests/test_tools.py" in selection.tests
    assert "tests/test_agent_retry_abort.py" in selection.tests
    # Shared cross-cutting tests are deduplicated.
    assert selection.tests.count("tests/test_event_snapshots.py") == 1
    assert len(selection.rules) == 3


def test_cross_cutting_contract_change_includes_runtime_boundary() -> None:
    selection = _select(["one/core/agent_runtime_facade.py"])
    assert "tests/test_agent_runtime_facade.py" in selection.tests
    assert "tests/test_tui_runtime_boundary.py" in selection.tests


def test_changed_test_module_runs_itself() -> None:
    selection = _select(["tests/test_settings.py"])
    assert not selection.full
    assert selection.tests == ("tests/test_settings.py",)


@pytest.mark.parametrize(
    "path",
    [
        "pyproject.toml",
        "tests/fixtures/compaction/small.json",
        "tests/support/agents.py",
        "tests/snapshots/event.snap",
        "scripts/test.sh",
        ".github/workflows/ci.yml",
        "Dockerfile",
    ],
)
def test_shared_infrastructure_changes_fall_back_to_full(path: str) -> None:
    selection = _select([path])
    assert selection.full
    assert selection.tests == ()
    assert selection.fallback_reason


def test_unknown_python_module_falls_back_to_full() -> None:
    selection = _select(["one/core/mystery_module.py"])
    assert selection.full
    assert "no component mapping" in (selection.fallback_reason or "")


def test_dotfile_paths_are_not_stripped() -> None:
    # A leading-dot path must still match the .github/** trigger; a naive
    # lstrip("./") would turn it into github/... and skip the full suite.
    selection = _select([".github/workflows/ci.yml"])
    assert selection.full
    assert ".github/workflows/ci.yml" in (selection.fallback_reason or "")


def test_windows_separators_are_normalized() -> None:
    selection = _select(["one\\providers\\base.py"])
    assert not selection.full
    assert "tests/test_providers.py" in selection.tests


def test_documentation_only_change_runs_no_python_tests() -> None:
    selection = _select(["README.md", "website/src/content/docs/guides/developer-workflow.md"])
    assert not selection.full
    assert selection.tests == ()
    assert selection.documentation_only


def test_documentation_change_does_not_hide_code_change() -> None:
    selection = _select(["README.md", "one/providers/base.py"])
    assert not selection.full
    assert "tests/test_providers.py" in selection.tests


def test_no_changes_selects_nothing() -> None:
    selection = _select([])
    assert not selection.full
    assert selection.tests == ()


def test_every_rule_resolves_to_at_least_one_test() -> None:
    real_tests = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests").glob("test_*.py")
    }
    for rule in RULES:
        expanded: set[str] = set()
        for pattern in rule.test_patterns:
            if any(ch in pattern for ch in "*?["):
                import fnmatch

                expanded.update(t for t in real_tests if fnmatch.fnmatchcase(t, pattern))
            elif pattern in real_tests:
                expanded.add(pattern)
        assert expanded, f"rule {rule.name} maps to no available tests"


def test_rule_path_patterns_are_repo_relative() -> None:
    for rule in RULES:
        for pattern in rule.path_patterns:
            assert not pattern.startswith("/")
            assert pattern.startswith(("one/", "tests/")), pattern


def test_dry_run_cli_reports_selection_without_running(monkeypatch, capsys) -> None:
    from scripts import test_changed

    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/tools/bash.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    monkeypatch.setattr(test_changed, "select_tests", lambda files: test_changed.Selection(
        full=False, tests=("tests/test_tools.py",), rules=("tools (one/tools/bash.py)",)
    ))
    code = test_changed.main(["--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "changed: one/tools/bash.py" in out
    assert "tests/test_tools.py" in out
    assert "command: python -m pytest -q tests/test_tools.py" in out
