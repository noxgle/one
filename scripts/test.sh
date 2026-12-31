#!/bin/sh
# Focused pytest entry points for local development.
#
# These suites are hand-maintained lists: a test that is not listed here is
# still part of `full`, and must be selected explicitly when relevant. For
# change-aware selection use scripts/test-changed.sh.
set -eu

ROOT_DIR=$(CDPATH= cd "$(dirname "$0")/.." && pwd)
cd "$ROOT_DIR"

if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PYTHON="$ROOT_DIR/.venv/bin/python"
else
    PYTHON=python
fi

usage() {
    cat <<'EOF'
Usage: scripts/test.sh <suite> [pytest arguments...]

Suites:
  quick       Smoke baseline only (-m smoke): settings and SDK smoke tests. It is
              not validation of a change and never replaces the full pre-PR run
  smoke       Alias for quick
  slow        Only the deliberately expensive tests (-m slow): a tier for targeted
              local work. Slow tests still run in the full suite and in CI.
  mcp         MCP client, shutdown, collision, and integration tests
  tui         Textual TUI tests, including golden snapshots
  providers   Provider adapter, payload, timeout, and telemetry tests
  tools       Tool behavior, approval, budget, and image-tool tests
  auth        Authentication, credentials, OAuth, and config-path tests
  extensions  Extension runtime/UI, resource, and skill tests
  cli         Headless/run, intake, image, cross-platform, and diagnostic CLI tests
  rpc         JSON-RPC mode and snapshot tests
  core        Agent-loop, settings, event, and context tests
  sessions    Session-manager, persistence, checkpoint, and branching tests
  presets     Preset, policy, and capability tests
  compaction  Compaction, retention, and rehydrate tests
  runs        Run context, budget, usage, pricing, and history tests
  doctor      Doctor setup, readiness, migration, and repair tests
  failed, last Alias for previously failing tests (pytest --lf)
  all, full   Complete suite (equivalent to: .venv/bin/python -m pytest -q)
  fone        services/fone unit suite, run with the FONE venv
  fone-rpc    services/fone RPC contract and version-pin consistency only

The repository virtual environment is used when available; otherwise python is
used. Additional arguments are passed directly to pytest. failed and last use
pytest --lf and may run all tests when no last-failure cache exists.

The `fone` suites belong to the separate `services/fone` package: they run with
services/fone/.venv (or FONE_PYTHON) and the FONE pytest configuration, and are
never collected by the root suite. Integration-marked FONE tests stay opt-in:
services/fone/scripts/docker_integration.sh.

These lists are maintained by hand and are not a complete dependency graph.
A test missing from a suite must be named explicitly, or run the full suite.

Every test module belongs to a suite list above, except a module that carries the
`slow` marker, which the `slow` tier and the full run cover. A module in neither
category is a gap: tests/test_test_suites.py fails when that happens.

Examples:
  scripts/test.sh mcp -x
  scripts/test.sh tui -k paste
  scripts/test.sh slow
  scripts/test.sh full
  scripts/test-changed.sh --base origin/main
EOF
}

suite=${1:-help}
if [ "$#" -gt 0 ]; then
    shift
fi

case "$suite" in
    help|-h|--help)
        usage
        exit 0
        ;;
    quick|smoke)
        set -- -m smoke "$@"
        ;;
    slow)
        set -- -m slow "$@"
        ;;
    mcp)
        set -- tests/test_mcp.py tests/test_mcp_shutdown.py tests/test_mcp_builtin_collision.py \
            tests/test_preset_mcp_diagnostics.py tests/test_preset_mcp_servers.py \
            tests/test_subagent_mcp_servers.py tests/test_tui_mcp_browser.py "$@"
        ;;
    tui)
        set -- tests/test_tui_bounded_fixes.py tests/test_tui_checkpoints.py \
            tests/test_tui_command_catalog.py tests/test_tui_command_center.py \
            tests/test_tui_commands.py tests/test_tui_cooperation.py \
            tests/test_cooperation_activation.py \
            tests/test_tui_image_input.py tests/test_tui_input.py \
            tests/test_tui_local_provider_setup.py tests/test_tui_mcp_browser.py \
            tests/test_tui_model_picker.py tests/test_tui_models_screen.py \
            tests/test_tui_navigation.py \
            tests/test_tui_picker_themes.py tests/test_tui_preset_shortcut.py \
            tests/test_tui_rendering.py tests/test_tui_responsiveness.py \
            tests/test_tui_retry.py tests/test_tui_run_tree.py \
            tests/test_tui_runtime_boundary.py tests/test_tui_session_browser.py \
            tests/test_tui_session_browser_runtime.py tests/test_tui_sidebar_favorites.py \
            tests/test_tui_snapshots.py \
            tests/test_tui_spinner_footer.py tests/test_tui_streaming.py \
            tests/test_tui_sustained.py tests/test_tui_transcript.py \
            tests/test_tui_transcript_journal.py tests/test_tui_long_session.py \
            tests/test_agent_runtime_facade.py tests/test_task_graph_tui.py "$@"
        ;;
    providers)
        set -- tests/test_providers.py tests/test_provider_payloads.py tests/test_extra_providers.py \
            tests/test_ollama_provider.py tests/test_provider_timeout_regression.py \
            tests/test_llama_cpp_adapter.py tests/test_strata_adapter.py \
            tests/test_codex_affinity.py tests/test_codex_cache_fallback.py \
            tests/test_provider_cache_telemetry.py tests/test_temperature.py \
            tests/test_sampling.py \
            tests/test_thinking_levels.py tests/test_model_catalog.py \
            tests/test_models_manager.py tests/test_model_registry_suppression.py \
            tests/test_pricing_registry.py "$@"
        ;;
    tools)
        set -- tests/test_tools.py tests/test_apply_patch.py tests/test_plan_tool.py tests/test_ask_user.py \
            tests/test_approval.py tests/test_cooperation_activation.py tests/test_budget.py tests/test_tool_output_pruning.py \
            tests/test_progress_summary.py tests/test_progress_summary_bench.py \
            tests/test_read_image_tool.py tests/test_unlimited_steps.py \
            tests/test_capability_error_policy.py tests/test_manual_command_policy.py \
            tests/test_tool_text_protocols.py tests/test_agent_tool_calls.py \
            tests/test_ls_find_bounded.py \
            tests/test_agent_tool_parsing.py tests/test_subagents.py tests/test_spawn_subagent_errors.py \
            tests/test_web_connect.py tests/test_web_connect_runtime.py \
            tests/test_parallel_tool_execution.py \
            tests/test_background_processes.py \
            tests/test_clipboard_image.py tests/test_image_attachments.py \
            tests/test_subagent_metadata_header.py tests/test_subagent_model_availability.py \
            tests/test_subagent_monitor.py tests/test_task_graph_tools.py \
            tests/test_task_dispatcher.py tests/test_subagent_policy.py tests/test_parent_input.py \
            tests/test_write_tool_diagnostic.py tests/test_self_modify_imports.py "$@"
        ;;
    auth)
        set -- tests/test_auth_and_cli.py tests/test_auth_precedence.py tests/test_login_validation.py \
            tests/test_oauth.py tests/test_oauth_production.py tests/test_complete_credential_removal.py \
            tests/test_config_paths.py "$@"
        ;;
    extensions)
        set -- tests/test_extension_runtime.py tests/test_extension_ui_hooks.py tests/test_resource_loader.py \
            tests/test_skills.py tests/test_frontmatter_parser.py \
            tests/test_default_skill_installer.py tests/test_logo_asset.py "$@"
        ;;
    cli)
        set -- tests/test_run_mode.py tests/test_onejob.py tests/test_headless_e2e.py tests/test_intake.py \
            tests/test_image_cli_rpc.py tests/test_cross_platform_smoke.py \
            tests/test_diagnostic_runner.py tests/test_diagnostic_workload.py \
            tests/test_diagnostic_findings.py tests/test_cli_presets.py \
            tests/test_doctor_cli.py tests/test_interactive_mode.py \
            tests/test_python_source_attribution.py tests/test_landing_deploy.py \
            tests/test_generate_model_catalog.py tests/test_local_provider_setup.py \
            tests/test_test_changed.py tests/test_test_suites.py tests/test_sdk_smoke.py "$@"
        ;;
    rpc)
        set -- tests/test_rpc_mode.py tests/test_rpc_snapshots.py tests/test_task_graph_rpc.py "$@"
        ;;
    core)
        set -- tests/test_agent_prefix_stability.py tests/test_agent_retry_abort.py \
            tests/test_agent_steering.py tests/test_agent_timeouts_limits.py \
            tests/test_agent_tool_calls.py tests/test_agent_tool_parsing.py tests/test_activity_watchdog.py \
            tests/test_subagent_policy.py tests/test_parent_input.py \
            tests/test_budget.py tests/test_capability_error_policy.py tests/test_context_budget.py \
            tests/test_elapsed_timing.py tests/test_event_snapshots.py tests/test_settings.py \
            tests/test_parallel_tool_execution.py \
            tests/test_settings_prompt_cache.py tests/test_steering_mode_queue.py \
            tests/test_stream_suppression.py tests/test_system_prompt.py \
            tests/test_warning_events.py \
            tests/test_self_modify_imports.py tests/test_unlimited_steps.py "$@"
        ;;
    sessions)
        set -- tests/test_session_manager.py tests/test_session_branching_export.py \
            tests/test_session_derivative_storage.py tests/test_session_native_storage.py \
            tests/test_session_stats.py tests/test_persistence.py tests/test_checkpoints.py \
            tests/test_checkpoint_lifecycle_blockers.py tests/test_checkpoint_mutation_gate.py \
            tests/test_checkpoint_prompt_lifecycle.py tests/test_checkpoint_runtime_integration.py \
            tests/test_agent_checkpoint_integration.py tests/test_durable_evidence.py \
            tests/test_handoff.py tests/test_preset_sessions.py tests/test_subagent_history.py \
            tests/test_transcript_journal.py "$@"
        ;;
    presets)
        set -- tests/test_presets.py tests/test_preset_runtime.py tests/test_preset_sessions.py \
            tests/test_preset_switching_acceptance.py tests/test_preset_wildcards.py \
            tests/test_preset_model_overrides.py tests/test_preset_mcp_diagnostics.py \
            tests/test_preset_mcp_servers.py tests/test_subagent_presets.py \
            tests/test_cli_presets.py tests/test_tui_preset_shortcut.py \
            tests/test_manual_command_policy.py "$@"
        ;;
    compaction)
        set -- tests/test_compaction.py tests/test_compaction_benchmark.py \
            tests/test_compaction_cache_aware.py tests/test_compaction_checkpoint.py \
            tests/test_compaction_checkpoint_quality.py \
            tests/test_compaction_constraints.py tests/test_compaction_fidelity.py \
            tests/test_compaction_native.py \
            tests/test_compaction_native_provider.py tests/test_compaction_native_session.py \
            tests/test_compaction_prefix_reuse.py tests/test_compaction_projection_cache.py \
            tests/test_compaction_rehydrate.py tests/test_compaction_rehydrate_session.py \
            tests/test_compaction_retention.py tests/test_compaction_summary.py \
            tests/test_compaction_v2.py tests/test_compaction_v2_failures.py \
            tests/test_compaction_soak.py "$@"
        ;;
    runs)
        set -- tests/test_run_budget.py tests/test_run_budget_runtime.py tests/test_run_cancellation.py \
            tests/test_run_context.py tests/test_run_history.py tests/test_run_integration.py \
            tests/test_run_monitor.py tests/test_run_pricing.py tests/test_run_runtime.py \
            tests/test_run_usage.py tests/test_task_graph.py tests/test_task_graph_validator.py \
            tests/test_task_graph_scheduler.py tests/test_task_graph_store.py \
            tests/test_task_graph_integration.py tests/test_task_graph_baseline.py \
            tests/test_task_dispatcher.py tests/test_task_graph_metrics.py \
            tests/test_task_graph_files.py tests/test_task_graph_gate.py tests/test_task_graph_resolve.py \
            tests/test_task_graph_outcome.py tests/test_task_graph_review_fixes.py \
            tests/test_subagent_policy.py tests/test_parent_input.py "$@"
        ;;
    doctor)
        set -- tests/test_doctor_checks.py tests/test_doctor_cli.py tests/test_doctor_migrations.py \
            tests/test_doctor_readiness.py tests/test_doctor_repairs.py tests/test_doctor_reports.py \
            tests/test_doctor_settings_write.py tests/test_doctor_settings_write_extra.py \
            tests/test_doctor_settings_write_metadata.py tests/test_doctor_settings_write_recovery.py \
            tests/test_doctor_setup.py tests/test_doctor_startup.py "$@"
        ;;
    fone)
        FONE_PYTHON=${FONE_PYTHON:-"$ROOT_DIR/services/fone/.venv/bin/python"}
        if [ ! -x "$FONE_PYTHON" ]; then
            echo "FONE venv missing: cd services/fone && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' (or set FONE_PYTHON)" >&2
            exit 2
        fi
        cd "$ROOT_DIR/services/fone"
        exec "$FONE_PYTHON" -m pytest -q -p no:cacheprovider "$@"
        ;;
    fone-rpc)
        FONE_PYTHON=${FONE_PYTHON:-"$ROOT_DIR/services/fone/.venv/bin/python"}
        if [ ! -x "$FONE_PYTHON" ]; then
            echo "FONE venv missing: cd services/fone && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' (or set FONE_PYTHON)" >&2
            exit 2
        fi
        cd "$ROOT_DIR/services/fone"
        exec "$FONE_PYTHON" -m pytest -q -p no:cacheprovider \
            tests/test_rpc_contract.py tests/test_rpc_contract_commands.py \
            tests/test_protocol_models.py tests/test_protocol_handshake.py \
            tests/test_one_version.py "$@"
        ;;
    failed|last)
        set -- --lf "$@"
        ;;
    all|full)
        ;;
    *)
        echo "Unknown test suite: $suite" >&2
        usage >&2
        exit 2
        ;;
esac

exec "$PYTHON" -m pytest -q "$@"
