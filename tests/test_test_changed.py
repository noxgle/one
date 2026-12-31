"""Tests for scripts/test_changed.py, the change-aware test selector."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from scripts import test_changed
from scripts.test_changed import (
    FONE_CONTRACT_MODULES,
    FONE_RULES,
    GOLDEN_READERS,
    RULES,
    SNAPSHOT_RULES,
    UNREFERENCED_SNAPSHOTS,
    fone_commands,
    fone_image_trigger_paths,
    select_tests,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def fone_interpreter_stub(tmp_path: Path) -> Path:
    """Executable stand-in for a FONE interpreter: only its path and existence matter.

    The selector's FONE commands must be testable in any checkout. Asserting against the
    host's `services/fone/.venv` would pass locally and fail in CI, which says nothing
    about the change under test. The real FONE suites are run by `scripts/test.sh fone`.
    """
    stub = tmp_path / "fone-venv" / "bin" / "python"
    stub.parent.mkdir(parents=True)
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


@pytest.fixture
def fake_repo_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Repo root whose FONE venv exists, for tests that check how it is resolved.

    `fone_commands()` resolves the default interpreter from the module-level `REPO_ROOT`,
    so only a fake root can prove the path it builds.
    """
    root = tmp_path / "repo"
    stub = root / "services" / "fone" / ".venv" / "bin" / "python"
    stub.parent.mkdir(parents=True)
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setattr(test_changed, "REPO_ROOT", root)
    return root


AVAILABLE = {
    "tests/test_packaging.py",
    "tests/test_test_changed.py",
    "tests/test_test_suites.py",
    "tests/test_config_paths.py",
    "tests/test_settings.py",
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
    "tests/test_tui_rendering.py",
    "tests/test_tui_snapshots.py",
    "tests/test_tui_streaming.py",
    "tests/test_tui_transcript.py",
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
    "tests/test_warning_events.py",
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
    # Issue #130: the warning payload contract must be selected with its producer.
    assert "tests/test_warning_events.py" in selection.tests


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
    # Issue #130: the projected warning must stay renderable by the UI.
    assert "tests/test_warning_events.py" in selection.tests


def test_modes_change_selects_the_warning_contract() -> None:
    """`tests/test_warning_events.py` covers the interactive warning branch too.

    A change limited to `one/modes/interactive_mode.py` must select that regression
    test, not only the agent-loop and TUI rules.
    """
    selection = _select(["one/modes/interactive_mode.py"])
    assert not selection.full
    assert "tests/test_interactive_mode.py" in selection.tests
    assert "tests/test_warning_events.py" in selection.tests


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


# ── golden snapshots (#156) ──────────────────────────────────────────────


def test_snapshot_paths_are_no_longer_full_suite_triggers() -> None:
    """`tests/snapshots/**` must not be a full trigger: a golden artifact belongs to a test
    module, and the three TUI goldens render the version string, so keeping it there made
    every user-visible release pay a complete root suite in CI."""
    assert not [pattern for pattern in test_changed.FULL_TRIGGERS if "snapshots" in pattern]
    assert any(
        pattern.startswith("tests/snapshots/") for rule in SNAPSHOT_RULES for pattern in rule.path_patterns
    )


def test_tui_golden_change_selects_the_render_contract_not_the_full_suite() -> None:
    selection = _select(["tests/snapshots/tui/base.txt"])
    assert not selection.full
    assert selection.fallback_reason is None
    assert "tests/test_tui_snapshots.py" in selection.tests
    assert {"tests/test_tui_streaming.py", "tests/test_tui_transcript.py", "tests/test_tui_rendering.py"} <= set(
        selection.tests
    )
    assert any(rule.startswith("tui-golden-snapshots") for rule in selection.rules)


def test_rpc_golden_change_selects_the_rpc_tests() -> None:
    selection = _select(["tests/snapshots/rpc/protocol_info.jsonl"])
    assert not selection.full
    assert selection.fallback_reason is None
    assert selection.tests == ("tests/test_rpc_mode.py", "tests/test_rpc_snapshots.py")
    assert any(rule.startswith("rpc-golden-snapshots") for rule in selection.rules)


def test_snapshot_and_version_changes_merge_without_escalating() -> None:
    """The documented case: a release bump touches `one/config.py` and the goldens that
    render its version. Both map, so the union of their rules is the selection."""
    selection = _select(["one/config.py", "tests/snapshots/tui/overlay.txt", "tests/snapshots/tui/base.txt"])
    assert not selection.full
    assert selection.fallback_reason is None
    assert "tests/test_packaging.py" in selection.tests
    assert "tests/test_tui_snapshots.py" in selection.tests


def test_unmapped_snapshot_artifact_still_falls_back_to_full() -> None:
    """Mapping must not become a licence to select *nothing*: a snapshot file no rule covers
    keeps the conservative fallback, with a reason that names the real cause."""
    selection = _select(["tests/snapshots/unknown.jsonl"])
    assert selection.full
    assert selection.tests == ()
    reason = selection.fallback_reason or ""
    assert "unmapped snapshot artifact with no reader entry" in reason
    assert "test, CI, packaging" not in reason


#: Committed goldens no test module reads today, taken from the selector so the reader
#: manifest and the list of exceptions cannot drift apart. `tests/test_tui_snapshots.py`
#: stopped reading `tui_full_turn.json` when its full-turn test was removed (7a56182), so
#: naming a reader for it would claim coverage that does not exist. It stays a deliberate
#: full-suite fallback: adding a family here is a decision, not an oversight.
KNOWN_UNMAPPED_SNAPSHOTS = set(UNREFERENCED_SNAPSHOTS)


def test_committed_snapshots_are_mapped_or_deliberately_unmapped() -> None:
    """Every committed golden is either covered by a snapshot rule or listed above.

    Without this, a new snapshot family could land next to the mapped ones and select no
    test at all while the selector prints a clean, non-fallback selection.
    """
    unmapped: list[str] = []
    for path in sorted((REPO_ROOT / "tests" / "snapshots").rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(REPO_ROOT).as_posix()
        if select_tests([relative]).full:
            unmapped.append(relative)
    assert unmapped == sorted(KNOWN_UNMAPPED_SNAPSHOTS), unmapped


def _fake_golden_repo(tmp_path: Path) -> Path:
    """Repo whose goldens and reader module are small enough to reason about exactly.

    Asserting against the real manifest here would only restate it. A fake root is the only
    way to prove the guard *rejects* an orphan golden without committing one.
    """
    root = tmp_path / "repo"
    (root / "tests" / "snapshots" / "tui").mkdir(parents=True)
    for name in ("base.txt", "new.txt"):
        (root / "tests" / "snapshots" / "tui" / name).write_text("golden\n", encoding="utf-8")
    # The reader references one golden and not the other, exactly like a new file added to a
    # mapped directory without a test that compares it.
    (root / "tests" / "test_tui_snapshots.py").write_text(
        '_check_snapshot("base", content, update=UPDATE)\n', encoding="utf-8"
    )
    return root


def test_every_committed_golden_has_a_reader_that_references_it() -> None:
    """The per-file half of the mapping the #156 review asked for.

    `SNAPSHOT_RULES` can only say which family of tests a snapshot *directory* belongs to.
    `tests/snapshots/tui/new.txt` satisfies a rule, selects the right TUI modules, and is
    still compared by nobody: CI runs the correct tests and validates nothing. `GOLDEN_READERS`
    names the module that asserts each committed golden and `golden_reader_gaps` reads that
    module's own source to confirm it references the file.
    """
    assert test_changed.golden_reader_gaps() == []


def test_golden_with_no_reader_entry_is_rejected(tmp_path: Path) -> None:
    root = _fake_golden_repo(tmp_path)
    gaps = test_changed.golden_reader_gaps(
        repo_root=root,
        readers={"tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py",)},
        unreferenced=(),
    )
    assert gaps == ['tests/snapshots/tui/new.txt: committed golden with no reader entry']


def test_golden_whose_declared_reader_never_references_it_is_rejected(tmp_path: Path) -> None:
    """The exact case from the review: the file maps to existing modules, none of them reads it."""
    root = _fake_golden_repo(tmp_path)
    gaps = test_changed.golden_reader_gaps(
        repo_root=root,
        readers={
            "tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py",),
            "tests/snapshots/tui/new.txt": ("tests/test_tui_snapshots.py",),
        },
        unreferenced=(),
    )
    assert gaps == [
        'tests/snapshots/tui/new.txt: reader tests/test_tui_snapshots.py never references "new"'
    ]


def test_empty_or_missing_reader_declaration_is_rejected(tmp_path: Path) -> None:
    root = _fake_golden_repo(tmp_path)
    gaps = test_changed.golden_reader_gaps(
        repo_root=root,
        readers={
            "tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py",),
            "tests/snapshots/tui/new.txt": ("tests/test_missing_module.py",),
        },
        unreferenced=("tests/snapshots/tui/absent.txt",),
    )
    assert gaps == [
        "tests/snapshots/tui/new.txt: declared reader tests/test_missing_module.py does not exist",
        "tests/snapshots/tui/absent.txt: declared unreferenced but not committed",
    ]


def test_reader_manifest_for_a_removed_golden_is_rejected(tmp_path: Path) -> None:
    """A manifest that outlives its golden hides a lost assertion behind a clean selection."""
    root = _fake_golden_repo(tmp_path)
    (root / "tests" / "snapshots" / "tui" / "base.txt").unlink()
    gaps = test_changed.golden_reader_gaps(
        repo_root=root,
        readers={"tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py",)},
        unreferenced=(),
    )
    assert gaps == [
        'tests/snapshots/tui/new.txt: committed golden with no reader entry',
        "tests/snapshots/tui/base.txt: reader entry for a golden that is not committed",
    ]


def test_manifest_is_the_per_file_half_of_the_committed_inventory() -> None:
    """Every committed golden appears in exactly one of the two declarations."""
    committed = {
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests" / "snapshots").rglob("*")
        if path.is_file()
    }
    declared = set(GOLDEN_READERS) | set(UNREFERENCED_SNAPSHOTS)
    assert committed == declared, committed ^ declared


def test_manifest_reader_outside_the_family_rule_is_still_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    """The selector unions the family rule with the manifest, so a narrower mapping is impossible."""
    monkeypatch.setattr(
        test_changed,
        "GOLDEN_READERS",
        {
            **GOLDEN_READERS,
            "tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py", "tests/test_event_snapshots.py"),
        },
    )
    selection = _select(["tests/snapshots/tui/base.txt"])
    assert not selection.full
    assert "tests/test_tui_snapshots.py" in selection.tests
    assert "tests/test_event_snapshots.py" in selection.tests
    assert any(rule.startswith("golden-reader-manifest") for rule in selection.rules)


def test_golden_outside_the_mapped_families_falls_back_even_with_a_reader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A manifest entry never replaces the conservative fallback for an unmapped location."""
    monkeypatch.setattr(
        test_changed,
        "GOLDEN_READERS",
        {**GOLDEN_READERS, "tests/snapshots/extra/new.jsonl": ("tests/test_rpc_snapshots.py",)},
    )
    selection = _select(["tests/snapshots/extra/new.jsonl"])
    assert selection.full
    assert selection.tests == ()
    assert "readers are covered by no snapshot rule" in (selection.fallback_reason or "")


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


# ── services/fone boundary (monorepo migration) ──────────────────────────


def test_fone_service_change_selects_fone_suites_not_root_tests() -> None:
    selection = _select(["services/fone/fone/worker.py"])
    assert not selection.full
    # No root test module can cover the separate FONE package.
    assert selection.tests == ()
    assert selection.fone_suites == ("contract", "unit")
    assert not selection.fone_full  # mapped by an explicit rule, not a fallback
    assert any(rule.startswith("fone-service") for rule in selection.fone_rules)


def test_fone_test_module_change_also_requires_the_fone_contract_suite() -> None:
    selection = _select(["services/fone/tests/test_recovery.py"])
    assert not selection.full
    assert selection.tests == ()
    assert selection.fone_suites == ("contract", "unit")


def test_fone_unmapped_path_is_conservative_inside_fone_only() -> None:
    selection = _select(["services/fone/config.json"])
    # The root suite cannot cover the FONE package, so it is not scheduled here;
    # the FONE side falls back to the whole FONE unit suite instead.
    assert not selection.full
    assert selection.tests == ()
    assert selection.fone_suites == ("contract", "unit")
    assert selection.fone_full
    assert "no FONE component mapping" in " ".join(selection.fone_rules)


def test_rpc_mode_change_requires_root_rpc_tests_and_fone_contract() -> None:
    selection = _select(["one/modes/rpc_mode.py"])
    assert not selection.full
    assert "tests/test_rpc_mode.py" in selection.tests
    # The RPC contract is the ONE-FONE process boundary.
    assert selection.fone_suites == ("contract",)
    assert not selection.fone_full
    assert any(rule.startswith("one-rpc-boundary") for rule in selection.fone_rules)


def test_agent_core_change_requires_fone_contract() -> None:
    selection = _select(["one/core/agent_session.py"])
    assert not selection.full
    assert "tests/test_event_snapshots.py" in selection.tests
    assert selection.fone_suites == ("contract",)
    assert any(rule.startswith("one-rpc-boundary") for rule in selection.fone_rules)


def test_one_version_change_pins_both_suites() -> None:
    # one/config.py maps to focused version/packaging guards plus FONE boundaries.
    selection = _select(["one/config.py"])
    assert not selection.full
    assert {
        "tests/test_packaging.py",
        "tests/test_test_changed.py",
        "tests/test_test_suites.py",
        "tests/test_config_paths.py",
        "tests/test_settings.py",
    } <= set(selection.tests)
    assert selection.fone_suites == ("contract", "unit")
    assert any(rule.startswith("fone-packaging-boundary") for rule in selection.fone_rules)


def test_fone_image_and_compose_changes_require_fone_suites() -> None:
    selection = _select(["services/fone/Dockerfile", "services/fone/compose.yml"])
    assert selection.fone_suites == ("contract", "unit")
    assert all(rule.startswith("fone-packaging-boundary") for rule in selection.fone_rules)


def test_fone_documentation_change_selects_no_python_tests() -> None:
    selection = _select(
        ["services/fone/README.md", "services/fone/docs/DEPLOY.md", "services/fone/AGENTS.md"]
    )
    assert not selection.full
    assert selection.tests == ()
    assert selection.fone_suites == ()
    assert selection.fone_ignored
    assert selection.documentation_only


def test_website_change_never_selects_fone_suites() -> None:
    selection = _select(["website/src/content/docs/guides/quickstart.md"])
    assert not selection.full
    assert selection.fone_suites == ()
    assert selection.fone_rules == ()


def test_documentation_only_fone_change_does_not_hide_code_change() -> None:
    selection = _select(["services/fone/docs/RUNBOOK.md", "services/fone/fone/jobs.py"])
    assert selection.fone_suites == ("contract", "unit")
    assert selection.documentation_only


def test_fone_contract_modules_exist_in_the_service() -> None:
    for module in FONE_CONTRACT_MODULES:
        assert (REPO_ROOT / "services" / "fone" / module).is_file(), module


def test_selector_contract_modules_match_test_sh_fone_rpc() -> None:
    """`scripts/test.sh fone-rpc` and the selector must run the same FONE contract set.

    The suites in `scripts/test.sh` are hand-maintained lists. When a new FONE-side test
    for the ONE-FONE boundary is added (e.g. `tests/test_protocol_handshake.py`), both
    lists must be updated: otherwise a maintainer following `test-changed.sh` output
    silently skips the test that CI runs, and the drift is invisible.
    """
    script = (REPO_ROOT / "scripts" / "test.sh").read_text(encoding="utf-8")
    block = script.split("    fone-rpc)", 1)
    assert len(block) == 2, "no `fone-rpc` suite in scripts/test.sh"
    listed = block[1].split(";;", 1)[0]
    from_script = set(re.findall(r"tests/test_[a-z0-9_]+\.py", listed))
    assert from_script == set(FONE_CONTRACT_MODULES), (
        "scripts/test.sh fone-rpc and FONE_CONTRACT_MODULES disagree: "
        f"script-only={sorted(from_script - set(FONE_CONTRACT_MODULES))} "
        f"selector-only={sorted(set(FONE_CONTRACT_MODULES) - from_script)}"
    )


def test_every_fone_rule_resolves_to_a_known_suite() -> None:
    for rule in FONE_RULES:
        assert rule.suites, rule.name
        assert set(rule.suites) <= {"unit", "contract"}, rule.name
        assert rule.path_patterns, rule.name


def test_fone_rule_path_patterns_are_repo_relative() -> None:
    for rule in FONE_RULES:
        for pattern in rule.path_patterns:
            assert not pattern.startswith("/")
            assert pattern.startswith(("one/", "services/fone/", "pyproject.toml", ".dockerignore"))


def test_fone_commands_use_the_service_venv_and_stay_in_the_service(
    monkeypatch: pytest.MonkeyPatch, fake_repo_root: Path
) -> None:
    monkeypatch.delenv("FONE_PYTHON", raising=False)
    selection = select_tests(["services/fone/fone/jobs.py"], available_tests=set(AVAILABLE))
    commands = fone_commands(selection)
    assert len(commands) == 1
    executable, *args = commands[0]
    assert executable.endswith("services/fone/.venv/bin/python")
    # No root test path is ever handed to the FONE interpreter.
    assert not any(arg.startswith("tests/") for arg in args)


def test_fone_commands_narrow_to_contract_modules_for_rpc_changes(
    monkeypatch: pytest.MonkeyPatch, fake_repo_root: Path
) -> None:
    monkeypatch.delenv("FONE_PYTHON", raising=False)
    selection = select_tests(["one/modes/rpc_mode.py"], available_tests=set(AVAILABLE))
    commands = fone_commands(selection)
    assert len(commands) == 1
    assert set(FONE_CONTRACT_MODULES) <= set(commands[0])


def test_missing_fone_interpreter_yields_no_commands(
    monkeypatch: pytest.MonkeyPatch, fake_repo_root: Path
) -> None:
    monkeypatch.setenv("FONE_PYTHON", "/nonexistent/fone-venv/bin/python")
    selection = select_tests(["services/fone/fone/jobs.py"], available_tests=set(AVAILABLE))
    assert fone_commands(selection) == []


def test_fone_image_trigger_paths_are_the_packaging_boundary() -> None:
    changed = [
        "services/fone/Dockerfile",
        "services/fone/compose.yml",
        "one/config.py",
        "services/fone/fone/jobs.py",
        "website/src/content/docs/guides/quickstart.md",
    ]
    assert fone_image_trigger_paths(changed) == (
        "services/fone/Dockerfile",
        "services/fone/compose.yml",
        "one/config.py",
    )


def test_fone_image_trigger_is_empty_for_service_only_changes() -> None:
    assert fone_image_trigger_paths(["services/fone/fone/jobs.py", "services/fone/tests/test_api_jobs.py"]) == ()


def test_cli_reports_fone_suite_and_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fone_interpreter_stub: Path
) -> None:
    # The real root is kept: `main()` scans `tests/` for available test modules, and the
    # interpreter is the stub so the command exists in a checkout without a FONE venv.
    monkeypatch.setenv("FONE_PYTHON", str(fone_interpreter_stub))
    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/modes/rpc_mode.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    code = test_changed.main(["--dry-run", "--base", "main"])
    assert code == 0
    out = capsys.readouterr().out
    assert "fone rules applied:" in out
    assert "one-rpc-boundary (one/modes/rpc_mode.py)" in out
    assert "fone suites required: contract" in out
    assert "fone command (cwd services/fone):" in out


def test_cli_no_fone_flag_skips_fone_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/modes/rpc_mode.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    code = test_changed.main(["--dry-run", "--no-fone", "--base", "main"])
    assert code == 0
    out = capsys.readouterr().out
    assert "fone command" not in out
    assert "command: python -m pytest -q" in out
    assert "tests/test_rpc_mode.py" in out


def test_cli_fails_when_required_fone_suite_has_no_interpreter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # An override that does not exist must win over any ambient venv in the checkout.
    monkeypatch.setenv("FONE_PYTHON", "/nonexistent/fone-venv/bin/python")
    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["services/fone/fone/jobs.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    code = test_changed.main(["--base", "main"])
    assert code == 2
    assert "no FONE interpreter found" in capsys.readouterr().err


def test_cli_fone_only_skips_root_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], fone_interpreter_stub: Path
) -> None:
    monkeypatch.setenv("FONE_PYTHON", str(fone_interpreter_stub))
    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["services/fone/fone/jobs.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    code = test_changed.main(["--dry-run", "--fone-only", "--base", "main"])
    assert code == 0
    out = capsys.readouterr().out
    assert "fone command (cwd services/fone):" in out
    assert "command: python -m pytest" not in out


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


def test_dry_run_labels_a_mapped_selection_as_stage_1_and_not_the_gate(monkeypatch, capsys) -> None:
    """A fast selector run must never look like the pre-PR gate (issue #101)."""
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
    assert test_changed.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "stage 1 (while editing" in out
    assert "Stage 2" in out


def test_dry_run_reports_explicit_full_suite(monkeypatch, capsys) -> None:
    from scripts import test_changed

    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/config.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    monkeypatch.setattr(test_changed, "select_tests", lambda files: test_changed.Selection(
        full=False,
        tests=("tests/test_packaging.py",),
        rules=("version-and-packaging (one/config.py)",),
    ))
    assert test_changed.main(["--dry-run", "--full"]) == 0
    out = capsys.readouterr().out
    assert "fallback: FULL SUITE (requested explicitly with --full)" in out
    assert "command: python -m pytest -q" in out
    assert "stage 1 (while editing" in out
    assert "Stage 2" in out


def _run_with_selection(monkeypatch, capsys, selection, argv):
    """Run `main()` with a fixed selection and a stubbed command execution."""
    monkeypatch.setattr(test_changed, "detect_changed_files", lambda base: (["one/config.py"], "deadbeef"))
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    monkeypatch.setattr(test_changed, "select_tests", lambda files: selection)
    monkeypatch.setattr(test_changed, "fone_commands", lambda sel: [])
    calls: list[list[str]] = []
    monkeypatch.setattr(
        test_changed.subprocess,
        "run",
        lambda command, **kwargs: calls.append(command) or subprocess.CompletedProcess(command, 0),
    )
    return test_changed.main(argv), capsys.readouterr().out, calls


def test_full_suite_selection_gets_the_full_suite_time_budget(monkeypatch, capsys) -> None:
    """A full-suite fallback needs headroom, not the old single 900 s ceiling (#156).

    The CI full suite measured 686 s on a Python 3.13 runner, so 900 s left under four
    minutes of margin and a slower runner reported exit 124 instead of a test result.
    """
    selection = test_changed.Selection(
        full=True,
        tests=(),
        rules=(),
        fallback_reason="pyproject.toml: test, CI, packaging, or project configuration",
    )
    code, out, calls = _run_with_selection(monkeypatch, capsys, selection, ["--base", "main"])
    assert code == 0
    assert f"time budget: {test_changed.FULL_SUITE_TIMEOUT_SECONDS:g}s (full suite)" in out
    assert len(calls) == 1


def test_narrow_selection_keeps_the_tighter_time_budget(monkeypatch, capsys) -> None:
    """A mapped selection is small on purpose: a timeout there is a signal, not load."""
    selection = test_changed.Selection(
        full=False,
        tests=("tests/test_tui_snapshots.py",),
        rules=("tui-golden-snapshots (tests/snapshots/tui/base.txt)",),
    )
    code, out, calls = _run_with_selection(monkeypatch, capsys, selection, ["--base", "main"])
    assert code == 0
    assert f"time budget: {test_changed.DEFAULT_TIMEOUT_SECONDS:g}s (narrow selection)" in out
    assert len(calls) == 1


def test_explicit_timeout_overrides_the_selection_dependent_budget(monkeypatch, capsys) -> None:
    """An explicit `--timeout` is a caller's decision and is never widened for them."""
    selection = test_changed.Selection(
        full=True, tests=(), rules=(), fallback_reason="requested explicitly with --full"
    )
    code, out, calls = _run_with_selection(monkeypatch, capsys, selection, ["--base", "main", "--timeout", "42"])
    assert code == 0
    assert "time budget:" not in out
    assert len(calls) == 1


def test_rejects_non_positive_timeout() -> None:
    with pytest.raises(SystemExit):
        test_changed.main(["--timeout", "0"])


def test_cli_timeout_reports_unreached_fone_command_with_shared_deadline(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        test_changed,
        "detect_changed_files",
        lambda base: (["one/tools/bash.py"], "deadbeef"),
    )
    monkeypatch.setattr(test_changed, "REPO_ROOT", REPO_ROOT)
    monkeypatch.setattr(
        test_changed,
        "select_tests",
        lambda files: test_changed.Selection(
            full=False,
            tests=("tests/test_tools.py",),
            rules=("tools (one/tools/bash.py)",),
            fone_suites=("unit",),
        ),
    )
    monkeypatch.setattr(test_changed, "fone_commands", lambda selection: [["fone-python", "-m", "pytest"]])
    run_calls: list[tuple[list[str], float]] = []

    def consume_root_budget(command, **kwargs):
        run_calls.append((command, kwargs["timeout"]))
        if command[0] == "fone-python":
            pytest.fail("FONE command must not start after the root command exhausts the shared deadline")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(test_changed.subprocess, "run", consume_root_budget)
    clock_values = iter((10.0, 10.0, 10.02))
    monkeypatch.setattr(test_changed, "time", type("Clock", (), {"monotonic": staticmethod(lambda: next(clock_values))})())
    assert test_changed.main(["--timeout", "0.01"]) == 124
    output = capsys.readouterr().out
    assert "timeout before FONE command" in output
    assert "completed: root" in output
    assert "not reached: FONE (timed out/incomplete)" in output
    assert len(run_calls) == 1
    assert run_calls[0][0][0] == test_changed.sys.executable
    assert run_calls[0][1] == pytest.approx(0.01)


def _env_entries(node: object, path: str) -> list[tuple[str, str, str]]:
    """Collect (file-path, variable, value) for every `env:` mapping in a workflow tree."""
    found: list[tuple[str, str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "env" and isinstance(value, dict):
                for name, raw in value.items():
                    if isinstance(raw, str):
                        found.append((path, name, raw))
            else:
                found.extend(_env_entries(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            found.extend(_env_entries(item, f"{path}[{index}]"))
    return found


def test_workflow_env_blocks_never_rely_on_shell_variable_expansion() -> None:
    """`env:` values are literal: Actions does not expand `${PATH}`-style shell variables.

    `PATH: ${{ github.workspace }}/.venv/bin:${PATH}` looked correct and silently replaced
    PATH with the literal string `<workspace>/.venv/bin:${PATH}`, so every command in that
    step failed (`dirname: not found`) and the FONE job reported a missing venv. A value
    may use `${{ }}` expressions; a shell `$VAR`/`${VAR}` belongs in the `run:` block, where
    the shell actually evaluates it.
    """
    import yaml

    offenders: list[str] = []
    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        tree = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        for path, name, raw in _env_entries(tree, workflow.name):
            stripped = raw.replace("${{", "").replace("}}", "")
            if "$" in stripped:
                offenders.append(f"{workflow.name}: {path} env {name}={raw!r}")
    assert not offenders, (
        "workflow env values must not contain shell variables (Actions treats them "
        f"literally): {offenders}"
    )


def test_workflow_job_outputs_are_actually_exported() -> None:
    """A job output is only real if a step writes it to `$GITHUB_OUTPUT`.

    `fone.yml` gates the image job on `needs.changes.outputs.image`, produced by
    `steps.detect.outputs.image`. The detect step printed `image=true` and nothing else,
    so the output stayed empty, the condition was never true and `fone-image` was skipped
    on every run while the workflow reported success. Printing is not an export.

    The check is lexical on purpose: the step body must mention both the output name
    (`<name>=`) and `$GITHUB_OUTPUT`/`GITHUB_OUTPUT`. A `print(f"image=…")` alone, or a
    write to some other file, is not an export.
    """
    import yaml

    offenders: list[str] = []
    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        tree = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        jobs = tree.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_name, job in jobs.items():
            outputs = job.get("outputs") if isinstance(job, dict) else None
            if not isinstance(outputs, dict):
                continue
            for output_name, expression in outputs.items():
                if not isinstance(expression, str):
                    continue
                if "steps." not in expression:
                    continue
                step_id = expression.split("steps.")[1].split(".")[0]
                bodies = [
                    step.get("run", "")
                    for step in job.get("steps", [])
                    if isinstance(step, dict) and step.get("id") == step_id
                ]
                if not bodies:
                    offenders.append(
                        f"{workflow.name}: job {job_name!r} output {output_name!r} reads "
                        f"step {step_id!r}, which does not exist"
                    )
                    continue
                if not any(
                    f"{output_name}=" in body and "GITHUB_OUTPUT" in body for body in bodies
                ):
                    offenders.append(
                        f"{workflow.name}: job {job_name!r} output {output_name!r} comes "
                        f"from step {step_id!r}, which never writes it to GITHUB_OUTPUT"
                    )
    assert not offenders, (
        "every job output read from `steps.<id>.outputs` must be written by that step "
        f"into $GITHUB_OUTPUT: {offenders}"
    )


def _workflow_jobs() -> list[tuple[str, str, dict]]:
    """(workflow file name, job name, job mapping) for every job of every workflow."""
    import yaml

    entries: list[tuple[str, str, dict]] = []
    for workflow in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        tree = yaml.safe_load(workflow.read_text(encoding="utf-8"))
        jobs = tree.get("jobs") if isinstance(tree, dict) else None
        if not isinstance(jobs, dict):
            continue
        for job_name, job in jobs.items():
            if isinstance(job, dict):
                entries.append((workflow.name, job_name, job))
    return entries


def test_every_workflow_job_declares_a_timeout_ceiling() -> None:
    """A job without `timeout-minutes` runs to GitHub's 6 h default (issue #121).

    That failure mode is worse than a red run: the job is reported `cancelled`, prints no
    test summary and no step diagnostics, and the pull request still shows `MERGEABLE`
    with the green jobs, so a change can land with tests nobody ever saw execute. On the
    commit #121 was filed from, four `test-base`/`test-changed` jobs died at the 6 h limit
    while two real test failures stayed invisible until they were found by hand.
    """
    missing = [
        f"{workflow}:{job_name}"
        for workflow, job_name, job in _workflow_jobs()
        if job.get("timeout-minutes") is None
    ]
    assert missing == [], f"workflow jobs with no timeout-minutes ceiling: {missing}"


def _selector_time_budgets() -> set[float]:
    """Wall-clock budgets `scripts/test_changed.py` gives the commands it runs, in seconds.

    Read from the module rather than hardcoded here, so this guard cannot pin an old
    number: it resolves the module-level budget constants when they exist and falls back
    to the literal argparse `default=` of `--timeout` otherwise.
    """
    budgets = {
        value
        for name in ("DEFAULT_TIMEOUT_SECONDS", "FULL_SUITE_TIMEOUT_SECONDS")
        if (value := getattr(test_changed, name, None)) is not None
    }
    source = (REPO_ROOT / "scripts" / "test_changed.py").read_text(encoding="utf-8")
    budgets.update(float(literal) for literal in re.findall(r"^\s+default=(\d+(?:\.\d+)?),$", source, re.MULTILINE))
    assert budgets, "cannot resolve the selector's --timeout budget"
    return budgets


def test_test_changed_job_ceiling_exceeds_the_selector_time_budget() -> None:
    """The job ceiling must be larger than the budget of the command it runs.

    If `.github/workflows/ci.yml` cancelled `test-changed` before the selector's own
    `--timeout` fired, the exit-124 report with its `completed:`/`not reached:` summary
    would never appear and the job would be back in the diagnostic-free `cancelled`
    state of #121.
    """
    import yaml

    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    ceilings = {name: job.get("timeout-minutes") for name, job in ci["jobs"].items()}
    budget_minutes = max(_selector_time_budgets()) / 60
    assert ceilings["test-changed"] > budget_minutes, (
        f"test-changed ceiling {ceilings['test-changed']} min must exceed the selector's "
        f"largest budget {budget_minutes:g} min so the selector is the layer that reports "
        "the timeout"
    )
    # `test-base` runs the complete suite directly, with no selector budget to lean on.
    assert ceilings["test-base"] > budget_minutes, ceilings


def test_test_changed_reports_durations_for_the_selected_tests() -> None:
    """A slow selection must be visible in the log before it becomes a cancellation.

    `test-base` already prints `--durations=30`; the matrix jobs previously printed
    nothing, so the only duration evidence came from the nightly full matrix. The option
    is passed through `PYTEST_ADDOPTS`, which reaches the pytest processes the selector
    spawns without changing the command the selector prints.
    """
    import yaml

    ci = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    steps = ci["jobs"]["test-changed"]["steps"]
    run_steps = [step for step in steps if "change-relevant tests" in str(step.get("name", ""))]
    assert len(run_steps) == 1, run_steps
    assert run_steps[0]["env"]["PYTEST_ADDOPTS"] == "--durations=30"
