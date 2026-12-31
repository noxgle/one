#!/usr/bin/env python3
"""Select tests related to a local or pull-request change.

The selector is deliberately conservative: it prefers a wider test set over a
narrower one, and falls back to the complete suite whenever it cannot map a
changed path to a trustworthy set of tests.

``scripts/test-changed.sh`` is the user-facing wrapper. Keeping the selection
logic in Python makes it importable by tests without executing pytest.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import argparse
import fnmatch
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# A change to any of these paths invalidates per-component reasoning: test
# infrastructure, project configuration, packaging, CI, or the selector itself.
FULL_TRIGGERS: tuple[str, ...] = (
    "pyproject.toml",
    "setup.cfg",
    "setup.py",
    "tox.ini",
    "pytest.ini",
    "requirements*.txt",
    "MANIFEST.in",
    "Dockerfile",
    "docker/**",
    ".dockerignore",
    ".github/**",
    "scripts/**",
    "tests/conftest.py",
    "tests/__init__.py",
    "tests/support/**",
    "tests/fixtures/**",
    "one/__init__.py",
)

# Documentation-only changes do not exercise Python behavior. They still run
# through lint and the documentation build in CI.
DOCUMENTATION_PATTERNS: tuple[str, ...] = (
    "docs/**",
    "website/**",
    "landing_page/**",
    "README.md",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "AGENTS.md",
    "LICENSE",
)

# ---------------------------------------------------------------------------
# The FONE service (``services/fone``) is a separate package with its own
# virtualenv, pytest configuration, and test suite (its tests live in
# ``services/fone/tests``, never in the root ``tests/``). Changes to it are
# therefore never mapped onto root test modules, and root test modules never
# cover it. The boundary rules below say which *FONE* suites a change requires;
# ``scripts/test.sh fone`` is the entry point that runs them with the FONE venv.
# ---------------------------------------------------------------------------

FONE_DIR = "services/fone"

# FONE documentation files carry no Python behavior for the selector. They are
# reported as documentation-only, exactly like the root documentation patterns.
FONE_DOCUMENTATION_PATTERNS: tuple[str, ...] = (
    "services/fone/README.md",
    "services/fone/AGENTS.md",
    "services/fone/CHANGELOG.md",
    "services/fone/TODO.md",
    "services/fone/LICENSE",
    "services/fone/docs/**",
)


@dataclass(frozen=True)
class FoneRule:
    name: str
    path_patterns: tuple[str, ...]
    #: Suites understood by ``fone_command``: "unit" (the FONE unit suite with
    #: the integration marker deselected) and "contract" (RPC contract and
    #: version-pin consistency). Integration suites stay opt-in: they need a
    #: reachable model backend and are run by services/fone/scripts/docker_integration.sh.
    suites: tuple[str, ...]


FONE_RULES: tuple[FoneRule, ...] = (
    FoneRule(
        "fone-service",
        ("services/fone/fone/**", "services/fone/tests/**"),
        ("unit", "contract"),
    ),
    FoneRule(
        # The RPC contract is the ONE-FONE process boundary: a change to the RPC
        # mode or the agent loop must be checked against the frozen FONE fixtures.
        "one-rpc-boundary",
        (
            "one/modes/rpc_mode.py",
            "one/modes/rpc_types.py",
            "one/core/**",
        ),
        ("contract",),
    ),
    FoneRule(
        # Packaging and image boundaries: the FONE image installs one-agent from
        # this repository, so the version pin must stay consistent on both sides.
        "fone-packaging-boundary",
        (
            "one/config.py",
            "pyproject.toml",
            ".dockerignore",
            "services/fone/Dockerfile",
            "services/fone/Dockerfile.test",
            "services/fone/compose.yml",
            "services/fone/pyproject.toml",
            "services/fone/ruff.toml",
            "services/fone/requirements*.txt",
            "services/fone/scripts/**",
        ),
        ("unit", "contract"),
    ),
)

FONE_INTEGRATION_HINT = (
    "integration suites are opt-in: "
    "services/fone/scripts/docker_integration.sh (needs a reachable model backend)"
)

# The selector is stage 1 (development) validation. Printing the boundary keeps a
# fast local run from being mistaken for the required pre-PR gate.
STAGE_1_NOTE = (
    "stage 1 (while editing): change-related tests only. Stage 2 (once, before a PR is "
    "opened or marked ready) is the full suite plus lint and git diff --check; CI stays "
    "the pre-merge gate."
)

#: Wall-clock budgets for the commands this script runs, in seconds (#156).
#: A full-suite fallback measured 686 s on a CI Python 3.13 runner, so the old single
#: 900 s default left under four minutes of margin: a slower runner turned a green change
#: into exit 124 instead of a test failure. The full-suite budget is what the default
#: becomes when the selection *is* the full suite; the narrow-selection budget stays
#: tighter on purpose, because a timeout there is a real signal, not a scheduling issue.
#: The CI `test-changed` job ceiling (`.github/workflows/ci.yml`) must stay above the
#: larger of the two so the selector is the layer that reports the timeout —
#: `tests/test_test_changed.py` asserts that ordering.
DEFAULT_TIMEOUT_SECONDS = 900.0
FULL_SUITE_TIMEOUT_SECONDS = 1800.0


@dataclass(frozen=True)
class Rule:
    name: str
    path_patterns: tuple[str, ...]
    test_patterns: tuple[str, ...]


@dataclass(frozen=True)
class Selection:
    full: bool
    tests: tuple[str, ...]
    rules: tuple[str, ...]
    fallback_reason: str | None = None
    documentation_only: bool = False
    ignored: tuple[str, ...] = field(default_factory=tuple)
    #: FONE suites required by the same change ("unit", "contract"). The FONE
    #: service is a separate package: its tests are never root test modules and
    #: root test modules never cover it. See ``FoneRule`` and ``fone_commands``.
    fone_suites: tuple[str, ...] = ()
    fone_rules: tuple[str, ...] = ()
    #: True when the FONE selection was a conservative "whole FONE unit suite".
    fone_full: bool = False
    #: FONE documentation-only paths (reported, never executed as Python tests).
    fone_ignored: tuple[str, ...] = ()


# Explicit component mapping. Test patterns may be globs, resolved against the
# tests that actually exist, so renamed/new test modules are included and
# removed modules never break the selector.
RULES: tuple[Rule, ...] = (
    Rule(
        "version-and-packaging",
        ("one/config.py",),
        (
            "tests/test_packaging.py",
            "tests/test_test_changed.py",
            "tests/test_test_suites.py",
            "tests/test_config_paths.py",
            "tests/test_settings.py",
        ),
    ),
    Rule(
        "providers",
        ("one/providers/**",),
        (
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
        ),
    ),
    Rule(
        "provider-native-compaction",
        ("one/providers/native_compaction.py",),
        (
            "tests/test_compaction_native_provider.py",
            "tests/test_compaction_native_session.py",
            "tests/test_compaction_native.py",
            "tests/test_compaction_prefix_reuse.py",
        ),
    ),
    Rule(
        "tools",
        ("one/tools/**",),
        (
            "tests/test_tools.py",
            "tests/test_apply_patch.py",
            "tests/test_plan_tool.py",
            "tests/test_ask_user.py",
            "tests/test_approval.py",
            "tests/test_cooperation_activation.py",
            "tests/test_budget.py",
            "tests/test_tool_output_pruning.py",
            "tests/test_read_image_tool.py",
            "tests/test_unlimited_steps.py",
            "tests/test_capability_error_policy.py",
            "tests/test_manual_command_policy.py",
            "tests/test_agent_tool_calls.py",
            "tests/test_ls_find_bounded.py",
            "tests/test_parallel_tool_execution.py",
            "tests/test_agent_tool_parsing.py",
            "tests/test_tool_text_protocols.py",
            "tests/test_subagents.py",
            "tests/test_spawn_subagent_errors.py",
            "tests/test_web_connect.py",
            "tests/test_web_connect_runtime.py",
            "tests/test_write_tool_diagnostic.py",
            "tests/test_progress_summary.py",
            "tests/test_background_processes.py",
        ),
    ),
    Rule(
        "agent-loop",
        (
            "one/core/agent_session.py",
            "one/core/background_processes.py",
            "one/core/event_bus.py",
            "one/core/types.py",
            "one/core/tool_text_protocols.py",
        ),
        (
            "tests/test_agent_*.py",
            "tests/test_activity_watchdog.py",
            "tests/test_budget.py",
            "tests/test_capability_error_policy.py",
            "tests/test_context_budget.py",
            "tests/test_elapsed_timing.py",
            "tests/test_event_snapshots.py",
            "tests/test_stream_suppression.py",
            "tests/test_steering_mode_queue.py",
            "tests/test_system_prompt.py",
            "tests/test_progress_summary.py",
            "tests/test_unlimited_steps.py",
            "tests/test_background_processes.py",
            # Issue #130: the warning payload contract lives in the agent loop.
            "tests/test_warning_events.py",
        ),
    ),
    Rule(
        "tui",
        (
            "one/modes/tui_mode.py",
            "one/modes/tui_commands.py",
            "one/modes/tui_transcript.py",
            "one/core/threaded_agent_runtime.py",
            "one/core/agent_runtime_facade.py",
            "one/core/tui_runtime_host.py",
            "one/core/transcript_journal.py",
            "one/diagnostics/tui_responsiveness.py",
        ),
        (
            "tests/test_tui_*.py",
            "tests/test_transcript_journal.py",
            "tests/test_agent_runtime_facade.py",
            "tests/test_interactive_mode.py",
            "tests/test_event_snapshots.py",
            "tests/test_elapsed_timing.py",
            # Issue #130: the projected warning must stay renderable by the UI.
            "tests/test_warning_events.py",
        ),
    ),
    Rule(
        "rpc",
        ("one/modes/rpc_mode.py", "one/modes/rpc_types.py"),
        (
            "tests/test_rpc_*.py",
            "tests/test_image_cli_rpc.py",
            "tests/test_cli_presets.py",
            "tests/test_event_snapshots.py",
        ),
    ),
    Rule(
        "modes",
        (
            "one/modes/run_mode.py",
            "one/modes/print_mode.py",
            "one/modes/interactive_mode.py",
            "one/modes/jsonl.py",
            "one/modes/local_provider_setup.py",
            "one/__main__.py",
        ),
        (
            "tests/test_run_*.py",
            "tests/test_headless_e2e.py",
            "tests/test_intake.py",
            "tests/test_image_cli_rpc.py",
            "tests/test_interactive_mode.py",
            # Issue #130: tests/test_warning_events.py also asserts the interactive
            # warning branch, so a change limited to one/modes/ must select it.
            "tests/test_warning_events.py",
            "tests/test_cross_platform_smoke.py",
            "tests/test_local_provider_setup.py",
            "tests/test_tui_local_provider_setup.py",
        ),
    ),
    Rule(
        "sessions-persistence",
        (
            "one/core/session_manager.py",
            "one/core/persistence.py",
            "one/core/checkpoints.py",
            "one/core/durable*.py",
        ),
        (
            "tests/test_session_*.py",
            "tests/test_persistence.py",
            "tests/test_checkpoint*.py",
            "tests/test_agent_checkpoint_integration.py",
            "tests/test_durable_evidence.py",
            "tests/test_handoff.py",
            "tests/test_preset_sessions.py",
            "tests/test_subagent_history.py",
            "tests/test_elapsed_timing.py",
        ),
    ),
    Rule(
        "mcp",
        ("one/mcp/**",),
        (
            "tests/test_mcp*.py",
            "tests/test_preset_mcp_*.py",
            "tests/test_subagent_mcp_servers.py",
            "tests/test_tui_mcp_browser.py",
        ),
    ),
    Rule(
        "presets-policy",
        (
            "one/core/presets.py",
            "one/core/tool_policy.py",
            "one/core/manual_command_policy.py",
        ),
        (
            "tests/test_presets.py",
            "tests/test_preset_*.py",
            "tests/test_cli_presets.py",
            "tests/test_subagent_presets.py",
            "tests/test_tui_preset_shortcut.py",
            "tests/test_manual_command_policy.py",
        ),
    ),
    Rule(
        "compaction",
        ("one/core/compaction/**",),
        ("tests/test_compaction*.py",),
    ),
    Rule(
        # Tool observations feed both compaction checkpoints and provider
        # pruning markers; the same tests must cover either entry point.
        "tool-observations",
        ("one/core/tool_observation.py", "one/core/tool_output_pruning.py"),
        ("tests/test_compaction*.py", "tests/test_tool_output_pruning.py"),
    ),
    Rule(
        # Selective working context and the progress handoff shape the provider
        # request without touching stored history, compaction or evidence.
        "working-context",
        ("one/core/working_context.py",),
        (
            "tests/test_progress_summary.py",
            "tests/test_tool_output_pruning.py",
            "tests/test_agent_tool_calls.py",
            "tests/test_event_snapshots.py",
        ),
    ),
    Rule(
        "runs",
        ("one/core/run_*.py",),
        (
            "tests/test_run_*.py",
            "tests/test_context_budget.py",
            "tests/test_elapsed_timing.py",
        ),
    ),
    Rule(
        "doctor",
        ("one/core/doctor/**",),
        ("tests/test_doctor*.py",),
    ),
    Rule(
        "auth",
        (
            "one/core/auth_storage.py",
            "one/core/oauth.py",
            "one/core/provider_login.py",
        ),
        (
            "tests/test_auth*.py",
            "tests/test_oauth*.py",
            "tests/test_login_validation.py",
            "tests/test_complete_credential_removal.py",
            "tests/test_config_paths.py",
            "tests/test_provider_payloads.py",
        ),
    ),
    Rule(
        "settings",
        ("one/core/settings_manager.py",),
        (
            "tests/test_settings*.py",
            "tests/test_config_paths.py",
            "tests/test_temperature.py",
            "tests/test_context_budget.py",
            "tests/test_settings_prompt_cache.py",
        ),
    ),
    Rule(
        # Sampling validation feeds the model registry, the session and every
        # adapter, so its tests must run for a change to the module itself.
        "sampling",
        ("one/core/sampling.py",),
        (
            "tests/test_sampling.py",
            "tests/test_temperature.py",
            "tests/test_provider_payloads.py",
            "tests/test_presets.py",
            "tests/test_settings.py",
        ),
    ),
    Rule(
        "models-registry",
        ("one/core/model_registry.py", "one/core/model_catalog.py", "one/core/run_pricing.py"),
        (
            "tests/test_sampling.py",
            "tests/test_model_catalog.py",
            "tests/test_generate_model_catalog.py",
            "tests/test_pricing_registry.py",
            "tests/test_provider_cache_telemetry.py",
            "tests/test_local_provider_setup.py",
            "tests/test_preset_model_overrides.py",
            "tests/test_tui_model_picker.py",
            "tests/test_tui_local_provider_setup.py",
            "tests/test_run_pricing.py",
        ),
    ),
    Rule(
        "resources-extensions",
        ("one/resources/**", "one/extensions/**"),
        (
            "tests/test_extension*.py",
            "tests/test_resource_loader.py",
            "tests/test_skills.py",
            "tests/test_frontmatter_parser.py",
            "tests/test_system_prompt.py",
            "tests/test_default_skill_installer.py",
            "tests/test_logo_asset.py",
        ),
    ),
    Rule(
        "cli",
        ("one/cli/**",),
        (
            "tests/test_run_mode.py",
            "tests/test_headless_e2e.py",
            "tests/test_intake.py",
            "tests/test_image_cli_rpc.py",
            "tests/test_cross_platform_smoke.py",
            "tests/test_auth_and_cli.py",
            "tests/test_cli_presets.py",
            "tests/test_doctor_cli.py",
            "tests/test_interactive_mode.py",
            "tests/test_complete_credential_removal.py",
            "tests/test_config_paths.py",
            "tests/test_python_source_attribution.py",
            "tests/test_sdk_smoke.py",
            "tests/test_landing_deploy.py",
        ),
    ),
    Rule(
        "attachments-images",
        ("one/core/attachments.py", "one/core/clipboard_image.py", "one/tools/read_image.py"),
        (
            "tests/test_image_attachments.py",
            "tests/test_clipboard_image.py",
            "tests/test_image_cli_rpc.py",
            "tests/test_tui_image_input.py",
            "tests/test_read_image_tool.py",
        ),
    ),
    Rule(
        "subagents",
        ("one/core/subagent*.py", "one/tools/spawn_subagent.py"),
        (
            "tests/test_subagent*.py",
            "tests/test_spawn_subagent_errors.py",
            "tests/test_handoff.py",
        ),
    ),
    Rule(
        # Task DAG, central SubagentPolicy and parent-input mediation.
        "task-graph",
        (
            "one/core/task_graph*.py",
            "one/core/task_dispatcher.py",
            "one/core/subagent_policy.py",
            "one/core/parent_input.py",
            "one/tools/task_graph_*.py",
            "one/tools/request_parent_input.py",
        ),
        (
            "tests/test_task_graph*.py",
            "tests/test_subagent_policy.py",
            "tests/test_parent_input.py",
            "tests/test_subagents.py",
            "tests/test_subagent_presets.py",
            "tests/test_approval.py",
            "tests/test_event_snapshots.py",
        ),
    ),
    Rule(
        "local-provider-setup",
        ("one/core/local_provider_setup.py",),
        (
            "tests/test_local_provider_setup.py",
            "tests/test_tui_local_provider_setup.py",
        ),
    ),
    Rule(
        "diagnostics",
        ("one/diagnostics/**",),
        (
            "tests/test_diagnostic_*.py",
            "tests/test_tui_responsiveness.py",
        ),
    ),
)

# Golden-file artifacts under `tests/snapshots/` are outputs of specific test modules, not
# shared test infrastructure (#156). They used to sit in `FULL_TRIGGERS`, which made every
# regenerated snapshot a full root suite in CI — and because the TUI goldens render the
# version string, that meant every user-visible release paid ~11–13 minutes of tests that
# the change could not break. Each snapshot family is now mapped onto the modules that
# render or read it, so the full-suite fallback stays reserved for paths that genuinely
# invalidate per-component reasoning: `tests/support/**`, `tests/fixtures/**`,
# `tests/conftest.py`, CI, packaging and project configuration.
SNAPSHOT_RULES: tuple[Rule, ...] = (
    Rule(
        "tui-golden-snapshots",
        ("tests/snapshots/tui/**",),
        # The goldens pin the TUI render contract: the golden test plus the stream,
        # transcript and rendering modules those fixtures were captured from.
        (
            "tests/test_tui_snapshots.py",
            "tests/test_tui_streaming.py",
            "tests/test_tui_transcript.py",
            "tests/test_tui_rendering.py",
        ),
    ),
    Rule(
        "rpc-golden-snapshots",
        ("tests/snapshots/rpc/**",),
        ("tests/test_rpc_snapshots.py", "tests/test_rpc_mode.py"),
    ),
)

# The per-file half of that mapping. ``SNAPSHOT_RULES`` can only say which family of tests
# a snapshot *directory* belongs to; it cannot prove that any test asserts a particular
# golden. A file dropped into a mapped directory selects the right modules and is still
# validated by nobody, which is the gap #156 left open after review. Each committed golden
# therefore names the module that reads it, and ``golden_reader_gaps`` checks every entry
# against that module's own source, so a new golden must either name a reader that
# references it or be declared unreadable below.
GOLDEN_READERS: dict[str, tuple[str, ...]] = {
    "tests/snapshots/tui/agents.txt": ("tests/test_tui_snapshots.py",),
    "tests/snapshots/tui/base.txt": ("tests/test_tui_snapshots.py",),
    "tests/snapshots/tui/overlay.txt": ("tests/test_tui_snapshots.py",),
    "tests/snapshots/tui/run_tree_narrow.txt": ("tests/test_tui_snapshots.py",),
    "tests/snapshots/tui/widget_panel.txt": ("tests/test_tui_snapshots.py",),
    "tests/snapshots/rpc/conversation_error.jsonl": ("tests/test_rpc_snapshots.py",),
    "tests/snapshots/rpc/conversation_success.jsonl": ("tests/test_rpc_snapshots.py",),
    "tests/snapshots/rpc/protocol_info.jsonl": ("tests/test_rpc_snapshots.py",),
}

# Committed goldens that no test module reads today. ``tests/test_tui_snapshots.py`` stopped
# reading ``tui_full_turn.json`` when its full-turn test was removed (7a56182), so naming a
# reader for it would claim coverage that does not exist. It stays a deliberate full-suite
# fallback: adding a path here is a decision, not an oversight.
UNREFERENCED_SNAPSHOTS: tuple[str, ...] = ("tests/snapshots/tui_full_turn.json",)


def _golden_reference_forms(path: str) -> tuple[str, str]:
    """The quoted names a reader module uses to reach this golden: file name and stem.

    Both golden helpers resolve the path as ``SNAPSHOT_DIR / f"{name}{ext}"``, so a reader
    quotes the stem; ``test_rpc_snapshots.py`` also pins one golden by full file name.
    Requiring the *quoted* form keeps this a reference check instead of a match against an
    incidental occurrence of a common word.
    """
    name = path.rsplit("/", 1)[-1]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return f'"{name}"', f'"{stem}"'


def golden_reader_gaps(
    repo_root: Path = REPO_ROOT,
    readers: dict[str, tuple[str, ...]] | None = None,
    unreferenced: tuple[str, ...] | None = None,
) -> list[str]:
    """Every committed golden nothing validates, and every manifest claim the source denies.

    Four ways a golden can be uncovered, all of them silent without this check: committed
    with no reader entry, listed with an empty reader list, listed with a reader that never
    names it, or listed for a file that is no longer committed. ``readers`` and
    ``unreferenced`` are injectable so a test can prove an orphan golden is rejected without
    editing the real manifest.
    """
    declared_readers = GOLDEN_READERS if readers is None else readers
    declared_unreferenced = UNREFERENCED_SNAPSHOTS if unreferenced is None else unreferenced
    snapshot_dir = repo_root / "tests" / "snapshots"
    committed = (
        {p.relative_to(repo_root).as_posix() for p in snapshot_dir.rglob("*") if p.is_file()}
        if snapshot_dir.is_dir()
        else set()
    )

    gaps: list[str] = []
    for path in sorted(committed):
        readers_for_path = declared_readers.get(path) or ()
        if not readers_for_path:
            if path not in declared_unreferenced:
                gaps.append(f"{path}: committed golden with no reader entry")
            continue
        forms = _golden_reference_forms(path)
        for reader in readers_for_path:
            source = repo_root / reader
            if not source.is_file():
                gaps.append(f"{path}: declared reader {reader} does not exist")
                continue
            text = source.read_text(encoding="utf-8")
            if not any(form in text for form in forms):
                gaps.append(f"{path}: reader {reader} never references {forms[1]}")
    for path in sorted(set(declared_readers) - committed):
        gaps.append(f"{path}: reader entry for a golden that is not committed")
    for path in sorted(set(declared_unreferenced) - committed):
        gaps.append(f"{path}: declared unreferenced but not committed")
    return gaps


def _normalize(path: str) -> str:
    """Normalize a git path without stripping legitimate leading dots.

    ``str.lstrip("./")`` would turn ``.github/workflows/ci.yml`` into
    ``github/workflows/ci.yml`` and silently bypass the full-suite triggers.
    """
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _matches(path: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(path, pattern)


def _expand(patterns: tuple[str, ...], available_tests: set[str]) -> set[str]:
    selected: set[str] = set()
    for pattern in patterns:
        if any(ch in pattern for ch in "*?["):
            selected.update(t for t in available_tests if _matches(t, pattern))
        elif pattern in available_tests:
            selected.add(pattern)
    return selected


# Contract modules inside services/fone (paths relative to that directory). The
# RPC contract fixtures and the version-pin consistency checks are the cheapest
# way to prove the ONE-FONE process boundary still holds.
FONE_CONTRACT_MODULES: tuple[str, ...] = (
    "tests/test_rpc_contract.py",
    "tests/test_rpc_contract_commands.py",
    "tests/test_protocol_models.py",
    "tests/test_protocol_handshake.py",
    "tests/test_one_version.py",
)


def select_fone_suites(
    changed: list[str] | tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], bool, tuple[str, ...]]:
    """Map changed repository paths onto the FONE suites they require.

    Returns ``(suites, rules, whole_fone_unit_suite, documentation_only_paths)``.
    ``suites`` is drawn from ``{"unit", "contract"}``: ``unit`` is the whole FONE
    unit suite (the integration marker stays deselected by the FONE pytest
    configuration) and already covers the contract modules; ``contract`` is the
    narrow RPC/version-pin set. A path under ``services/fone`` that no rule maps
    conservatively selects the whole FONE unit suite, because no root test module
    can cover the FONE package.
    """
    suites: set[str] = set()
    applied: list[str] = []
    ignored: list[str] = []
    whole_suite = False

    for path in changed:
        if any(_matches(path, pattern) for pattern in FONE_DOCUMENTATION_PATTERNS):
            ignored.append(path)
            continue
        matched = False
        for rule in FONE_RULES:
            if not any(_matches(path, pattern) for pattern in rule.path_patterns):
                continue
            matched = True
            suites.update(rule.suites)
            marker = f"{rule.name} ({path})"
            if marker not in applied:
                applied.append(marker)
        if not matched and _matches(path, f"{FONE_DIR}/**"):
            # Inside the FONE service but no rule maps it: the whole FONE unit
            # suite is the only honest coverage, because no root test module can
            # import or exercise the FONE package.
            suites.update({"unit", "contract"})
            whole_suite = True
            marker = f"{path}: no FONE component mapping; using the whole FONE unit suite"
            if marker not in applied:
                applied.append(marker)

    return tuple(sorted(suites)), tuple(applied), whole_suite, tuple(ignored)


#: Name of the rule whose paths also require building the FONE image in CI.
FONE_IMAGE_RULE_NAME = "fone-packaging-boundary"


def fone_image_trigger_paths(changed: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    """Paths whose change requires building (and smoke-testing) the FONE image.

    Derived from the ``fone-packaging-boundary`` rule so CI and the selector
    never disagree about which files define the image/version-pin boundary.
    """
    rule = next((r for r in FONE_RULES if r.name == FONE_IMAGE_RULE_NAME), None)
    if rule is None:  # pragma: no cover - the rule is defined above
        return ()
    return tuple(
        path
        for raw in changed
        if any(_matches(_normalize(raw), pattern) for pattern in rule.path_patterns)
        for path in [_normalize(raw)]
    )


def fone_python() -> Path | None:
    """Interpreter for the FONE suite: the service venv, or a ``FONE_PYTHON`` override."""
    override = os.environ.get("FONE_PYTHON")
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.exists() else None
    candidate = REPO_ROOT / FONE_DIR / ".venv" / "bin" / "python"
    return candidate if candidate.exists() else None


def fone_commands(selection: Selection) -> list[list[str]]:
    """pytest commands for the selected FONE suites, run with cwd ``services/fone``.

    Empty when the FONE venv is absent: the caller reports that instead of
    silently pretending the service was tested.
    """
    python = fone_python()
    if python is None:
        return []
    executable = str(python)
    base = [executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if "unit" in selection.fone_suites:
        return [base]
    if "contract" in selection.fone_suites:
        return [base + list(FONE_CONTRACT_MODULES)]
    return []


def select_tests(
    changed_files: list[str] | tuple[str, ...],
    available_tests: set[str] | None = None,
) -> Selection:
    """Map changed repository paths to test files.

    ``available_tests`` is the set of existing test paths relative to the
    repository root. It is injectable for tests; by default the real tests
    directory is scanned.
    """
    if available_tests is None:
        available_tests = {
            path.relative_to(REPO_ROOT).as_posix()
            for path in (REPO_ROOT / "tests").glob("test_*.py")
        }

    changed = sorted({_normalize(path) for path in changed_files if path})
    selected: set[str] = set()
    applied: list[str] = []
    ignored: list[str] = []
    full_reason: str | None = None
    documentation_only = False

    for path in changed:
        if _matches(path, f"{FONE_DIR}/**"):
            # The FONE service has its own package, venv, and test suite: a change
            # here is covered by the FONE suites computed below, never by a root
            # test module. Documentation-only FONE files are reported as such.
            if any(_matches(path, pattern) for pattern in FONE_DOCUMENTATION_PATTERNS):
                ignored.append(path)
                documentation_only = True
                continue
            # Mapped or unmapped, the FONE suites computed below are the only
            # coverage that exists for this path: running the root suite here
            # would burn time without covering the FONE package. select_fone_suites
            # is conservative for unmapped paths (whole FONE unit suite).
            continue

        if path.startswith("tests/") and path.endswith(".py") and "/fixtures/" not in path:
            if path in available_tests:
                if path not in selected:
                    applied.append(f"{path} (changed test module)")
                selected.add(path)
                continue

        if _matches(path, "tests/**") and (
            "/fixtures/" in path or "/support/" in path or path.endswith("conftest.py")
        ):
            full_reason = f"{path}: shared test infrastructure"
            break

        if path.startswith("tests/snapshots/"):
            # Golden artifacts are outputs of specific test modules (#156), so they are
            # mapped onto those modules instead of escalating. A snapshot file no rule
            # covers still falls back: an unknown fixture must not end up selecting
            # nothing, because the selector's rule is to prefer the wider set.
            matched_snapshot = False
            for rule in SNAPSHOT_RULES:
                if not any(_matches(path, pattern) for pattern in rule.path_patterns):
                    continue
                expanded = _expand(rule.test_patterns, available_tests)
                if not expanded:
                    full_reason = f"{path}: snapshot rule {rule.name!r} resolved to no existing tests"
                    break
                selected.update(expanded)
                matched_snapshot = True
                if rule.name not in applied:
                    applied.append(f"{rule.name} ({path})")
            if full_reason:
                break
            if matched_snapshot:
                # A family rule selects the modules that *can* render a golden; the manifest
                # names the one that asserts this file. Both must run, or the mapping would
                # narrow coverage down to a family that never compares this golden.
                manifest_readers = _expand(GOLDEN_READERS.get(path, ()), available_tests)
                if manifest_readers - selected:
                    selected.update(manifest_readers)
                    applied.append(f"golden-reader-manifest ({path})")
                continue
            if GOLDEN_READERS.get(path):
                full_reason = (
                    f"{path}: snapshot artifact whose readers are covered by no snapshot rule; "
                    "using the full suite"
                )
            else:
                full_reason = f"{path}: unmapped snapshot artifact with no reader entry; using the full suite"
            break

        if any(_matches(path, pattern) for pattern in FULL_TRIGGERS):
            full_reason = f"{path}: test, CI, packaging, or project configuration"
            break

        if any(_matches(path, pattern) for pattern in DOCUMENTATION_PATTERNS):
            ignored.append(path)
            documentation_only = True
            continue

        matched_any = False
        for rule in RULES:
            if not any(_matches(path, pattern) for pattern in rule.path_patterns):
                continue
            matched_any = True
            expanded = _expand(rule.test_patterns, available_tests)
            if not expanded:
                full_reason = f"{path}: rule {rule.name!r} resolved to no existing tests"
                break
            selected.update(expanded)
            if rule.name not in applied:
                applied.append(f"{rule.name} ({path})")
        if full_reason:
            break
        if not matched_any:
            full_reason = f"{path}: no component mapping; using the full suite"
            break

    fone_suites, fone_rules, fone_full, fone_ignored = select_fone_suites(changed)
    fone_kwargs = {
        "fone_suites": fone_suites,
        "fone_rules": fone_rules,
        "fone_full": fone_full,
        "fone_ignored": fone_ignored,
    }

    if full_reason:
        return Selection(
            full=True,
            tests=(),
            rules=tuple(applied),
            fallback_reason=full_reason,
            documentation_only=False,
            ignored=tuple(ignored),
            **fone_kwargs,
        )

    if not selected:
        if documentation_only:
            return Selection(
                full=False,
                tests=(),
                rules=(),
                documentation_only=True,
                ignored=tuple(ignored),
                **fone_kwargs,
            )
        # No changes or only ignorable files: nothing to run, but do not claim
        # coverage for unknown paths (those already triggered the fallback).
        return Selection(full=False, tests=(), rules=(), **fone_kwargs)

    return Selection(
        full=False,
        tests=tuple(sorted(selected)),
        rules=tuple(applied),
        documentation_only=documentation_only,
        ignored=tuple(ignored),
        **fone_kwargs,
    )


def _run_git(args: list[str]) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def _git_ref_exists(ref: str) -> bool:
    try:
        _run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    except subprocess.CalledProcessError:
        return False
    return True


def resolve_base(base: str | None) -> str:
    candidates = [base] if base else ["origin/main", "main"]
    for candidate in candidates:
        if candidate and _git_ref_exists(candidate):
            return candidate
    raise RuntimeError(
        f"cannot resolve base ref {base!r}; pass --base <branch-or-sha>"
    )


def detect_changed_files(base_ref: str | None = None) -> tuple[list[str], str]:
    """Return changed files versus the merge-base of the base ref and HEAD."""
    base = resolve_base(base_ref)
    try:
        merge_base = _run_git(["merge-base", base, "HEAD"]).strip()
    except subprocess.CalledProcessError as error:
        raise RuntimeError(f"cannot find merge-base for {base!r}") from error
    tracked = _run_git(
        ["diff", "--name-only", "--diff-filter=ACMRT", merge_base]
    ).splitlines()
    untracked = _run_git(["ls-files", "--others", "--exclude-standard"]).splitlines()
    changed = sorted({line.strip() for line in [*tracked, *untracked] if line.strip()})
    return changed, merge_base


def _report(selection: Selection, changed: list[str], base_desc: str) -> None:
    print(f"test-changed: changed files vs {base_desc}")
    if changed:
        for path in changed:
            print(f"  changed: {path}")
    else:
        print("  (no changed files)")
    if selection.rules:
        print("rules applied:")
        for rule in selection.rules:
            print(f"  - {rule}")
    if selection.ignored:
        print("documentation-only files:")
        for path in selection.ignored:
            print(f"  - {path}")
    if selection.fone_rules:
        print("fone rules applied:")
        for rule in selection.fone_rules:
            print(f"  - {rule}")
    if selection.fone_ignored:
        print("fone documentation-only files:")
        for path in selection.fone_ignored:
            print(f"  - {path}")
    if selection.fone_suites:
        suites = " + ".join(selection.fone_suites)
        note = "whole FONE unit suite" if selection.fone_full else suites
        print(f"fone suites required: {note} ({FONE_DIR}, own venv)")
        print(f"  {FONE_INTEGRATION_HINT}")
    if selection.full:
        print(f"fallback: FULL SUITE ({selection.fallback_reason})")
    elif selection.documentation_only and not selection.tests:
        print("selection: no Python tests needed (documentation-only change)")
    elif not selection.tests:
        print("selection: no tests selected (no relevant changes)")
    else:
        print(f"selection: {len(selection.tests)} test module(s)")
        for path in selection.tests:
            print(f"  {path}")
    if selection.full or selection.tests:
        print(STAGE_1_NOTE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run tests related to changed files, or explicitly request the full suite."
    )
    parser.add_argument(
        "--base",
        help="base branch or SHA (default: origin/main, then main)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the selection and command without running pytest",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="alias for --dry-run",
    )
    parser.add_argument(
        "--fone-only",
        action="store_true",
        help="run only the selected FONE suites (no root tests)",
    )
    parser.add_argument(
        "--no-fone",
        action="store_true",
        help="skip the selected FONE suites (root tests only)",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="explicitly run the complete root pytest suite",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=None,
        metavar="SECONDS",
        help=(
            "wall-clock limit across all selected commands "
            f"(default: {DEFAULT_TIMEOUT_SECONDS:g} for a narrow selection, "
            f"{FULL_SUITE_TIMEOUT_SECONDS:g} when the selection is the full suite)"
        ),
    )
    args = parser.parse_args(argv)
    if args.timeout is not None and args.timeout <= 0:
        parser.error("--timeout must be greater than zero")

    try:
        changed, merge_base = detect_changed_files(args.base)
    except (RuntimeError, subprocess.CalledProcessError) as error:
        print(f"test-changed: {error}", file=sys.stderr)
        print("test-changed: falling back to the full suite", file=sys.stderr)
        changed, merge_base = [], "unresolved base (full fallback)"

    selection = select_tests(changed)
    if args.full:
        selection = Selection(
            full=True,
            tests=(),
            rules=selection.rules,
            fallback_reason="requested explicitly with --full",
            fone_suites=selection.fone_suites,
            fone_rules=selection.fone_rules,
            fone_full=selection.fone_full,
            fone_ignored=selection.fone_ignored,
        )
    _report(selection, changed, f"merge-base {merge_base}")

    # The budget follows the selection, not a single constant (#156): a full-suite run
    # measured 686 s on a CI 3.13 runner, so 900 s left under four minutes of margin and a
    # slower runner reported exit 124 instead of a test result. An explicit --timeout always
    # wins, so a caller can still narrow or widen the budget deliberately.
    if args.timeout is None:
        timeout = FULL_SUITE_TIMEOUT_SECONDS if selection.full else DEFAULT_TIMEOUT_SECONDS
        print(f"time budget: {timeout:g}s ({'full suite' if selection.full else 'narrow selection'})")
    else:
        timeout = args.timeout

    fone_cmds: list[list[str]] = [] if args.no_fone else fone_commands(selection)
    if selection.fone_suites and not args.no_fone and not fone_cmds:
        print(
            f"test-changed: FONE suites required but no FONE interpreter found "
            f"(expected {FONE_DIR}/.venv/bin/python or FONE_PYTHON)",
            file=sys.stderr,
        )
        return 2

    if args.dry_run or args.list:
        if args.fone_only:
            pass
        elif selection.full:
            print("command: python -m pytest -q")
        elif selection.tests:
            print("command: python -m pytest -q " + " ".join(selection.tests))
        else:
            print("command: (nothing to run)")
        for cmd in fone_cmds:
            print(f"fone command (cwd {FONE_DIR}): " + " ".join(cmd))
        return 0

    if args.fone_only:
        root_cmds: list[list[str]] = []
    elif selection.full:
        python = REPO_ROOT / ".venv" / "bin" / "python"
        executable = str(python) if python.exists() else sys.executable
        root_cmds = [[executable, "-m", "pytest", "-q"]]
    elif selection.tests:
        python = REPO_ROOT / ".venv" / "bin" / "python"
        executable = str(python) if python.exists() else sys.executable
        root_cmds = [[executable, "-m", "pytest", "-q", *selection.tests]]
    else:
        root_cmds = []

    if not root_cmds and not fone_cmds:
        print("test-changed: nothing to run")
        return 0

    commands = [(command, REPO_ROOT, "root") for command in root_cmds]
    commands.extend((command, REPO_ROOT / FONE_DIR, "FONE") for command in fone_cmds)
    deadline = time.monotonic() + timeout
    completed: list[str] = []
    exit_code = 0
    timed_out = False
    attempted_index: int | None = None
    for index, (command, cwd, label) in enumerate(commands):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            exit_code = 124
            attempted_index = index
            print(f"test-changed: timeout before {label} command")
            break
        attempted_index = index
        prefix = "test-changed: " if label == "root" else f"test-changed (cwd {FONE_DIR}): "
        print(prefix + " ".join(command), flush=True)
        try:
            result = subprocess.run(command, cwd=cwd, timeout=remaining)
        except subprocess.TimeoutExpired:
            timed_out = True
            exit_code = 124
            print(f"test-changed: TIMEOUT after {timeout:g}s; {label} command was terminated")
            break
        completed.append(label)
        if result.returncode:
            exit_code = result.returncode
            break
    print("test-changed: execution summary")
    print("  completed: " + (", ".join(completed) if completed else "none"))
    next_index = attempted_index if attempted_index is not None else len(commands)
    not_reached = [label for _, _, label in commands[next_index:]]
    if timed_out and attempted_index is not None:
        not_reached[0] = f"{not_reached[0]} (timed out/incomplete)"
    elif exit_code and attempted_index is not None and completed:
        not_reached = not_reached[1:]
    print("  not reached: " + (", ".join(not_reached) if not_reached else "none"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
