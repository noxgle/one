# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from one.core.context_budget import resolve_context_budget
from one.core.settings_manager import SettingsManager
from one.core.types import ModelInfo


def test_endpoint_max_codex_default_and_reserve_are_separate():
    model = ModelInfo("chatgpt", "codex", context_window=872_000,
                      max_context_window=872_000, default_input_budget=272_000)
    budget = resolve_context_budget(model)
    assert (budget.selected_context_window, budget.output_reserve, budget.input_budget) == (872_000, 16_384, 855_616)
    assert round(11_169 / budget.input_budget * 100, 3) == 1.305
    assert resolve_context_budget(model, "provider-default").input_budget == 272_000


def test_provider_default_is_still_clamped_by_the_selected_server_total():
    model = ModelInfo("chatgpt", "codex", context_window=872_000,
                      server_context_window=32_768, default_input_budget=272_000)
    budget = resolve_context_budget(model, "provider-default")
    assert (budget.selected_context_window, budget.output_reserve, budget.input_budget) == (32_768, 4_096, 28_672)


def test_tiny_total_has_no_dishonest_input_or_output_room():
    budget = resolve_context_budget(ModelInfo("openai", "tiny", context_window=1))
    assert (budget.input_budget, budget.output_reserve, budget.outgoing_max_tokens) == (0, 1, 0)


def test_manual_and_server_constraints_win_and_small_output_is_safe():
    model = ModelInfo("llama.cpp", "local", context_window=100_000,
                      max_context_window=1_000_000, server_context_window=32_768,
                      input_limit=20_000, output_limit=100,
                      manual_fields=frozenset({"context_window"}))
    budget = resolve_context_budget(model)
    assert budget.selected_context_window == 32_768
    assert budget.input_budget == 20_000
    assert budget.output_reserve == 100
    assert budget.outgoing_max_tokens == 100


def test_unknown_and_input_only_models_remain_usable_without_a_total():
    unknown = resolve_context_budget(ModelInfo("openai", "unknown"))
    assert unknown.selected_context_window is None and unknown.input_budget == 128_000 and unknown.estimated
    input_only = resolve_context_budget(ModelInfo("openai", "input-only", input_limit=42_000))
    assert input_only.selected_context_window is None and input_only.input_budget == 42_000 and not input_only.estimated


def test_effective_input_only_budget_is_known_but_fallback_is_not():
    input_only = resolve_context_budget(ModelInfo("openai", "input-only", effective_input_budget=42_000))
    unknown = resolve_context_budget(ModelInfo("openai", "unknown"))
    assert not input_only.estimated
    assert unknown.estimated


def test_context_policy_invalid_config_falls_back_and_setter_rejects_it():
    for value in ("unsafe", [], {}, None, True):
        settings = SettingsManager.in_memory({"context": {"policy": value}})
        assert settings.get_context_policy() == "endpoint-max"
        try:
            settings.set_config_value("context.policy", value)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid context policy was accepted")


def test_legacy_models_json_context_is_a_manual_smaller_cap():
    model = ModelInfo("openai", "legacy", context_window=32_768, max_context_window=872_000,
                      metadata_source="models.json")
    assert resolve_context_budget(model).selected_context_window == 32_768


def test_generation_limit_is_separate_from_reserve_default_and_clamped():
    model = ModelInfo("chatgpt", "large", context_window=200_000, output_limit=80_000)
    assert resolve_context_budget(model).outgoing_max_tokens == 80_000
    budget = resolve_context_budget(model, max_output_tokens=65_536, request_tokens=10_000)
    assert budget.outgoing_max_tokens == 80_000
    assert budget.output_reserve == 16_384
    assert budget.input_budget == 200_000 - 16_384
    assert resolve_context_budget(model, max_output_tokens=100_000).outgoing_max_tokens == 80_000
    assert resolve_context_budget(model, max_output_tokens=65_536, request_tokens=199_000).outgoing_max_tokens == 1000
    assert resolve_context_budget(model, max_output_tokens=65_536, request_tokens=200_001).outgoing_max_tokens == 0


def test_generation_setting_validation_and_fallback():
    import pytest

    for value in (0, -1, True, "65536", 3.5, None, [], {}):
        settings = SettingsManager.in_memory({"generation": {"maxOutputTokens": value}})
        assert settings.get_generation_max_output_tokens() == 16_384
        with pytest.raises(ValueError, match="positive integer"):
            settings.set_config_value("generation.maxOutputTokens", value)
    settings = SettingsManager.in_memory({"generation": {"maxOutputTokens": 65_536}})
    assert settings.get_generation_max_output_tokens() == 65_536


def test_catalog_sol_default_and_explicit_output_limits(tmp_path):
    from one.core.model_catalog import ModelCatalog

    model = ModelCatalog(tmp_path).apply(ModelInfo("openai", "gpt-6.1-sol"))
    assert model.output_limit == 128_000
    settings = SettingsManager.in_memory()
    def budget():
        return resolve_context_budget(model, max_output_tokens=settings.get_explicit_generation_max_output_tokens())

    assert budget().outgoing_max_tokens == 128_000
    for configured, expected in ((16_384, 128_000), (200_000, 128_000)):
        settings.set_config_value("generation.maxOutputTokens", configured)
        assert budget().outgoing_max_tokens == expected
    assert resolve_context_budget(model, request_tokens=1_049_000).outgoing_max_tokens == 1000
    assert resolve_context_budget(ModelInfo("openai", "unknown")).outgoing_max_tokens == 16_384


def test_explicit_generation_scope_precedence(tmp_path):
    import json

    agent = tmp_path / "agent"
    project = tmp_path / "project"
    agent.mkdir()
    (project / ".one").mkdir(parents=True)
    (agent / "settings.json").write_text(json.dumps({"generation": {"maxOutputTokens": 30_000}}))
    (project / ".one" / "settings.json").write_text(json.dumps({"generation": {"maxOutputTokens": 16_384}}))
    settings = SettingsManager(str(project), str(agent))
    assert settings.get_explicit_generation_max_output_tokens() == 16_384
    settings.set_config_value("generation.maxOutputTokens", 50_000)
    assert settings.get_explicit_generation_max_output_tokens() == 16_384


def test_output_fallback_and_remaining_context_diagnostics():
    for invalid in (None, 0, -1, True, "8192"):
        assert resolve_context_budget(ModelInfo("openai", "unknown"), max_output_tokens=invalid).selected_output_limit == 16_384
    model = ModelInfo("openai", "demo", context_window=200_000, output_limit=128_000,
                      manual_fields=frozenset({"output_limit"}))
    resolved = resolve_context_budget(model, max_output_tokens=8192, request_tokens=199_000)
    assert resolved.selected_output_limit == 128_000
    assert resolved.output_limit_source == "models.json"
    assert resolved.outgoing_max_tokens == 1000


def test_verified_server_output_cap_and_context_reason_are_independent():
    model = ModelInfo("openai", "demo", context_window=100_000, output_limit=80_000,
                      manual_fields=frozenset({"output_limit"}), server_output_limit=12_000)
    budget = resolve_context_budget(model, request_tokens=1000)
    assert (budget.selected_output_limit, budget.outgoing_max_tokens) == (80_000, 12_000)
    assert budget.output_limit_source == "models.json"
    assert budget.outgoing_limit_reason == "server output hard cap"
    assert resolve_context_budget(model, request_tokens=99_000).outgoing_limit_reason == "available context"
    model.server_output_limit = True
    assert resolve_context_budget(model, request_tokens=1000).outgoing_max_tokens == 80_000


def test_reserve_does_not_cap_outgoing_for_small_context():
    model = ModelInfo("openai", "demo", context_window=32_000, output_limit=32_000)
    budget = resolve_context_budget(model, request_tokens=1000)
    assert (budget.output_reserve, budget.input_budget, budget.outgoing_max_tokens) == (4000, 28_000, 31_000)
    assert budget.outgoing_limit_reason == "available context"


def test_v2_threshold_uses_resolved_input_and_window():
    from one.core.compaction.policy import trigger_threshold

    resolved = resolve_context_budget(ModelInfo("openai", "small", context_window=32000))
    assert resolved.input_budget == 28000
    assert trigger_threshold(resolved.input_budget, resolved.selected_context_window) == 12000


def test_effective_limits_prefers_observed_caps_and_reports_unknown():
    from one.core.context_budget import effective_limits

    model = ModelInfo("llama.cpp", "local", context_window=100_000,
                      max_context_window=1_000_000, server_context_window=131_072,
                      output_limit=32_768, server_output_limit=16_384)
    window, output = effective_limits(model)
    assert window == 131_072  # observed server cap wins
    assert output == 16_384   # observed server output cap wins
    assert effective_limits(None) == (None, None)
    # No facts -> both unknown, never a fabricated cap.
    assert effective_limits(ModelInfo("openai", "x")) == (None, None)


def test_measure_payload_exact_vs_estimate_margin():
    from one.core.context_budget import measure_payload

    exact = measure_payload(raw_tokens=1_000, exact_tokens=1_200, context_window=131_072)
    assert exact.source == "exact" and exact.tokens == 1_200 and exact.margin == 1.0
    est = measure_payload(raw_tokens=1_000, exact_tokens=None, context_window=131_072)
    assert est.source == "estimate" and est.tokens == 1_150 and est.margin == 1.15
    # Invalid exact (0/negative/bool) falls back to estimate.
    assert measure_payload(raw_tokens=100, exact_tokens=0, context_window=None).source == "estimate"
    assert measure_payload(raw_tokens=None, exact_tokens=None, context_window=None).tokens == 0
    # Invalid margin falls back to the conservative default.
    bad = measure_payload(raw_tokens=100, exact_tokens=None, context_window=None, margin=0.5)
    assert bad.margin == 1.15


def test_min_output_auto_and_configured_override():
    from one.core.context_budget import min_output_tokens

    # auto derives from the output cap, clamped to a usable floor.
    assert min_output_tokens(configured=None, output_cap=32768, request_tokens=0,
                             context_window=131072) == 8192
    # explicit configuration wins but never exceeds the cap.
    assert min_output_tokens(configured=4096, output_cap=32768, request_tokens=0,
                             context_window=131072) == 4096
    assert min_output_tokens(configured=40000, output_cap=32768, request_tokens=0,
                             context_window=131072) == 32768
    # no cap -> floor.
    assert min_output_tokens(configured=None, output_cap=None, request_tokens=0,
                             context_window=None) == 2048


def test_is_sendable_uses_window_not_input_budget():
    from one.core.context_budget import is_sendable

    # T012: the reported incident (117929 in a 131072 window, min_output 4096) is
    # sendable even though it exceeds the conservative planning input_budget.
    ok, remaining = is_sendable(request_tokens=117929, context_window=131072, min_output=4096)
    assert ok is True and remaining == 13143
    # A request leaving less than the minimum output is not sendable.
    ok, remaining = is_sendable(request_tokens=130000, context_window=131072, min_output=4096)
    assert ok is False and remaining == 1072
    # An unknown window is never claimed sendable.
    assert is_sendable(request_tokens=10, context_window=None, min_output=4096) == (False, 0)
