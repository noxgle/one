"""Sampling parameters (``top_p`` / ``top_k``) across model, session and adapters.

The first block pins the pre-existing ``temperature`` contract so the new
parameters cannot silently change it. Later blocks cover the sampling
parameters themselves.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import inspect
from pathlib import Path

import pytest

from one.core.sampling import (
    normalize_supported_parameters,
    normalize_top_k,
    normalize_top_p,
    optional_top_k,
    optional_top_p,
)
from one.providers.gemini import GeminiAdapter
from one.providers.ollama import OllamaCloudAdapter
from one.providers.openai_compatible import OpenAICompatibleAdapter

MESSAGES = [{"role": "user", "content": "hi"}]


# ---------------------------------------------------------------------------
# Pinned pre-existing temperature contract
# ---------------------------------------------------------------------------


def test_pinned_openai_payload_carries_temperature() -> None:
    adapter = OpenAICompatibleAdapter("test", "https://example.invalid")
    payload = adapter._build_payload("m", MESSAGES, "off", temperature=0.9)
    assert payload["temperature"] == 0.9


def test_pinned_ollama_native_payload_carries_temperature() -> None:
    adapter = OllamaCloudAdapter("https://example.invalid")
    payload = adapter._build_payload("m", MESSAGES, "off", temperature=0.9)
    assert payload["options"]["temperature"] == 0.9


def test_pinned_gpt_62_family_omits_temperature() -> None:
    adapter = OpenAICompatibleAdapter("openai", "https://api.openai.com")
    payload = adapter._build_payload("gpt-6.2-sol", MESSAGES, "off", temperature=0.9)
    assert "temperature" not in payload


def test_pinned_anthropic_and_codex_do_not_accept_temperature() -> None:
    from one.providers.anthropic import AnthropicAdapter
    from one.providers.codex_responses import CodexResponsesAdapter

    assert "temperature" not in inspect.signature(AnthropicAdapter.chat).parameters
    assert "temperature" not in inspect.signature(CodexResponsesAdapter.chat).parameters


def test_pinned_gemini_accepts_temperature() -> None:
    assert "temperature" in inspect.signature(GeminiAdapter.chat).parameters


# ---------------------------------------------------------------------------
# Validation module
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [(0, 0.0), (1, 1.0), (0.95, 0.95), ("0.5", None)])
def test_top_p_normalizes_without_rounding(value: object, expected: float | None) -> None:
    if expected is None:
        with pytest.raises(ValueError):
            normalize_top_p(value)
        return
    assert normalize_top_p(value) == expected


@pytest.mark.parametrize("value", [-0.1, 1.1, True, "0.5", float("nan"), float("inf"), None])
def test_top_p_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError):
        normalize_top_p(value)


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (1, 1), (20, 20), (1_000_000, 1_000_000)])
def test_top_k_accepts_non_negative_integers(value: int, expected: int) -> None:
    assert normalize_top_k(value) == expected


@pytest.mark.parametrize("value", [-1, 1.5, True, "20", None, 1_000_001])
def test_top_k_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError):
        normalize_top_k(value)


def test_optional_helpers_pass_through_none() -> None:
    assert optional_top_p(None) is None
    assert optional_top_k(None) is None
    assert optional_top_p(0.9) == 0.9
    assert optional_top_k(20) == 20


def test_supported_parameters_drops_unknown_names() -> None:
    assert normalize_supported_parameters(["top_p", "top_k", "temperature", "bogus"]) == frozenset(
        {"top_p", "top_k", "temperature"}
    )
    assert normalize_supported_parameters(None) == frozenset()
    with pytest.raises(ValueError):
        normalize_supported_parameters("top_p")
    with pytest.raises(ValueError):
        normalize_supported_parameters([1])


# ---------------------------------------------------------------------------
# Model registry: defaults and capability from models.json
# ---------------------------------------------------------------------------


def _registry(tmp_path: Path, models: dict | None = None):
    import json

    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry

    path = tmp_path / "models.json"
    if models is not None:
        path.write_text(json.dumps(models), encoding="utf-8")
    return ModelRegistry(AuthStorage.in_memory(), str(path))


def test_model_info_defaults_are_optional() -> None:
    from one.core.types import ModelInfo

    model = ModelInfo("p", "m")
    assert model.default_temperature is None
    assert model.default_top_p is None
    assert model.default_top_k is None
    assert model.supported_parameters == frozenset()


def test_models_json_sampling_fields_are_loaded(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {
            "providers": {
                "openai": [
                    {
                        "id": "gpt-4.1",
                        "defaultTopP": 0.9,
                        "defaultTopK": 20,
                        "supportedParameters": ["top_p", "top_k"],
                    }
                ]
            }
        },
    )
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    assert model.default_top_p == 0.9
    assert model.default_top_k == 20
    assert model.supported_parameters == frozenset({"top_p", "top_k"})


def test_invalid_sampling_fields_do_not_break_registry(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {"providers": {"openai": [{"id": "gpt-4.1", "defaultTopP": 2, "defaultTopK": 1.5}]}},
    )
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    assert model.default_top_p is None
    assert model.default_top_k is None
    errors = registry.drain_errors()
    assert any("top" in str(item.get("error", "")).lower() for item in errors)


def test_dedupe_preserves_sampling_fields(tmp_path: Path) -> None:
    registry = _registry(
        tmp_path,
        {"providers": {"openai": [{"id": "gpt-4.1", "defaultTopP": 0.8, "defaultTopK": 5}]}},
    )
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    assert (model.default_top_p, model.default_top_k) == (0.8, 5)


def test_upsert_model_persists_sampling_fields(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.upsert_model("openai", {"id": "custom", "defaultTopP": 0.7, "defaultTopK": 40})
    model = registry.find("openai", "custom")
    assert model is not None
    assert (model.default_top_p, model.default_top_k) == (0.7, 40)
    registry.upsert_model("openai", {"id": "custom", "defaultTopP": None, "defaultTopK": None})
    model = registry.find("openai", "custom")
    assert model is not None
    assert (model.default_top_p, model.default_top_k) == (None, None)


def test_dynamic_model_has_no_sampling_capability(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    model = registry.resolve("openai", "unknown-model", allow_dynamic=True)
    assert model is not None
    assert model.supported_parameters == frozenset()
    assert model.default_top_p is None and model.default_top_k is None


# ---------------------------------------------------------------------------
# Session state, persistence and runtime resolution
# ---------------------------------------------------------------------------


def _session(tmp_path: Path, **kwargs):
    from tests.support.tui import _mk_app_session

    return _mk_app_session(tmp_path, runtime_key="sk-test", **kwargs)


def test_session_set_sampling_persists_and_emits(tmp_path: Path) -> None:
    session = _session(tmp_path)
    events: list[dict] = []
    session.subscribe(events.append)

    result = session.set_sampling(top_p=0.95, top_k=20)
    assert result == {"topP": 0.95, "topK": 20}
    assert session.top_p == 0.95 and session.top_k == 20
    assert events == [{
        "type": "sampling_change", "topP": 0.95, "topK": 20,
        "topPExplicit": True, "topKExplicit": True,
    }]
    context = session.session_manager.build_session_context()
    assert context["topP"] == 0.95
    assert context["topK"] == 20
    assert context["samplingPresent"] is True


def test_session_clear_returns_to_model_default(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.model.default_top_p = 0.7
    session.model.default_top_k = 40
    session.set_sampling(top_p=0.2, top_k=5)
    assert session.effective_top_p == 0.2
    session.clear_top_p()
    session.clear_top_k()
    assert session.top_p is None and session.top_k is None
    assert session.effective_top_p == 0.7
    assert session.effective_top_k == 40
    context = session.session_manager.build_session_context()
    assert context["topP"] is None and context["topK"] is None
    assert context["samplingPresent"] is True


def test_session_rejects_invalid_sampling_without_mutation(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_sampling(top_p=0.5)
    with pytest.raises(ValueError):
        session.set_sampling(top_p=1.5)
    with pytest.raises(ValueError):
        session.set_sampling(top_k=-1)
    assert session.top_p == 0.5
    assert session.top_k is None


def test_session_restores_sampling_from_jsonl(tmp_path: Path) -> None:
    from one.core.agent_session import AgentSession
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager
    from tests.support.tui import _FakeLoader

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_sampling_change(top_p=0.9, top_k=10)
    session = AgentSession(manager, SettingsManager.in_memory(), registry, _FakeLoader(), model, "medium")
    assert session.top_p == 0.9
    assert session.top_k == 10


def test_sampling_change_requires_a_target(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.in_memory(str(tmp_path))
    with pytest.raises(ValueError):
        manager.append_sampling_change()


def test_corrupt_persisted_sampling_reads_as_unset(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.in_memory(str(tmp_path))
    manager._append({"type": "sampling_change", "id": "x", "parentId": None,
                     "timestamp": "2026-01-01T00:00:00Z", "topP": 5, "topK": -3})
    context = manager.build_session_context()
    assert context["topP"] is None
    assert context["topK"] is None
    assert context["samplingPresent"] is True


@pytest.mark.asyncio
async def test_runtime_resolves_model_default_and_resume(tmp_path: Path) -> None:
    from one.core.agent_session_runtime import create_agent_session_runtime
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    class Loader:
        async def reload(self) -> None:
            pass

        def get_extensions(self) -> dict[str, list[object]]:
            return {"extensions": []}

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    model.default_top_p = 0.8
    model.default_top_k = 30

    fresh = await create_agent_session_runtime(
        {"settingsManager": SettingsManager.in_memory(), "modelRegistry": registry, "model": model},
        {"cwd": str(tmp_path), "sessionManager": SessionManager.in_memory(str(tmp_path)), "resourceLoader": Loader()},
    )
    # A model default is not session state: it resolves through the effective
    # properties so a later model switch re-resolves it.
    assert fresh.session.top_p is None
    assert fresh.session.effective_top_p == 0.8
    assert fresh.session.effective_top_k == 30

    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_sampling_change(top_p=0.3, top_k=7)
    resumed = await create_agent_session_runtime(
        {"settingsManager": SettingsManager.in_memory(), "modelRegistry": registry, "model": model},
        {"cwd": str(tmp_path), "sessionManager": manager, "resourceLoader": Loader()},
    )
    assert resumed.session.top_p == 0.3
    assert resumed.session.top_k == 7
    assert resumed.session.effective_top_p == 0.3
    assert resumed.session.effective_top_k == 7


@pytest.mark.asyncio
async def test_runtime_explicit_bootstrap_wins_over_model_default(tmp_path: Path) -> None:
    from one.core.agent_session_runtime import create_agent_session_runtime
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    class Loader:
        async def reload(self) -> None:
            pass

        def get_extensions(self) -> dict[str, list[object]]:
            return {"extensions": []}

    auth = AuthStorage.in_memory()
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    model.default_top_p = 0.8
    runtime = await create_agent_session_runtime(
        {"settingsManager": SettingsManager.in_memory(), "modelRegistry": registry, "model": model,
         "topP": 0.4},
        {"cwd": str(tmp_path), "sessionManager": SessionManager.in_memory(str(tmp_path)), "resourceLoader": Loader()},
    )
    assert runtime.session.top_p == 0.4


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------


def test_openai_payload_top_p_and_top_k_gating() -> None:
    plain = OpenAICompatibleAdapter("openai", "https://api.openai.com")
    payload = plain._build_payload("gpt-4.1", MESSAGES, "off", top_p=0.9, top_k=20)
    assert payload["top_p"] == 0.9
    assert "top_k" not in payload

    local = OpenAICompatibleAdapter("llama.cpp", "http://127.0.0.1:8080", supports_top_k=True)
    payload = local._build_payload("local", MESSAGES, "off", top_p=0.9, top_k=20)
    assert payload["top_p"] == 0.9
    assert payload["top_k"] == 20


def test_gpt_62_omits_all_sampling_fields() -> None:
    adapter = OpenAICompatibleAdapter("openai", "https://api.openai.com", supports_top_k=True)
    payload = adapter._build_payload("gpt-6.2-sol", MESSAGES, "off", temperature=0.9, top_p=0.9, top_k=20)
    assert "temperature" not in payload
    assert "top_p" not in payload
    assert "top_k" not in payload


def test_with_base_url_preserves_top_k_capability() -> None:
    adapter = OpenAICompatibleAdapter("llama.cpp", "http://a", supports_top_k=True)
    assert adapter.with_base_url("http://b").supports_top_k is True


def test_ollama_native_payload_carries_sampling() -> None:
    adapter = OllamaCloudAdapter("https://example.invalid")
    payload = adapter._build_payload("m", MESSAGES, "off", top_p=0.9, top_k=20)
    assert payload["options"]["top_p"] == 0.9
    assert payload["options"]["top_k"] == 20


def test_ollama_native_payload_omits_options_when_unset() -> None:
    adapter = OllamaCloudAdapter("https://example.invalid")
    assert "options" not in adapter._build_payload("m", MESSAGES, "off")


def test_gemini_accepts_sampling_parameters() -> None:
    params = inspect.signature(GeminiAdapter.chat).parameters
    assert "top_p" in params and "top_k" in params


def test_anthropic_and_codex_do_not_accept_sampling() -> None:
    from one.providers.anthropic import AnthropicAdapter
    from one.providers.codex_responses import CodexResponsesAdapter

    for adapter in (AnthropicAdapter, CodexResponsesAdapter):
        params = inspect.signature(adapter.chat).parameters
        assert "top_p" not in params and "top_k" not in params


def test_session_omits_sampling_for_unsupported_adapter(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)
    events: list[dict] = []
    session.subscribe(events.append)

    def chat(api_key, model, messages, thinking_level):  # noqa: ANN001
        raise AssertionError("not called")

    kwargs: dict = {}
    session._apply_sampling_kwargs(kwargs, inspect.signature(chat))
    assert kwargs == {}
    warnings = [e for e in events if e.get("warning") == "sampling_unsupported"]
    assert {w["parameter"] for w in warnings} == {"top_p", "top_k"}


def test_session_skips_parameter_not_declared_by_model(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)
    session.model.supported_parameters = frozenset({"top_p"})

    def chat(api_key, model, messages, thinking_level, top_p=None, top_k=None):  # noqa: ANN001
        raise AssertionError("not called")

    kwargs: dict = {}
    session._apply_sampling_kwargs(kwargs, inspect.signature(chat))
    assert kwargs == {"top_p": 0.9}


@pytest.mark.asyncio
async def test_session_sends_sampling_to_supporting_adapter(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    session = _session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)
    captured: list[dict] = []

    class Provider:
        async def chat(self, api_key, model, messages, thinking_level, top_p=None, top_k=None, **kwargs):  # noqa: ANN001
            captured.append({"top_p": top_p, "top_k": top_k})
            return ChatResult(text="done", raw={}, usage={}, stop_reason="stop")

    session.providers = {"openai": Provider()}
    await session._run_subagent("child", session.model, ["finish"], 0)
    assert captured and captured[0] == {"top_p": 0.9, "top_k": 20}


# ---------------------------------------------------------------------------
# Presets and settings
# ---------------------------------------------------------------------------


def test_preset_accepts_sampling_fields() -> None:
    from one.core.presets import parse_preset

    preset = parse_preset(
        "---\nversion: 1\nid: sample\nname: Sample\ntop_p: 0.9\ntop_k: 20\n---\nbody\n"
    )
    assert preset.top_p == 0.9
    assert preset.top_k == 20


@pytest.mark.parametrize("line", ["top_p: 1.5", "top_k: -1", "top_k: 1.0"])
def test_preset_rejects_invalid_sampling(line: str) -> None:
    from one.core.presets import PresetError, parse_preset

    with pytest.raises(PresetError):
        parse_preset(f"---\nversion: 1\nid: sample\nname: Sample\n{line}\n---\nbody\n")


def _preset_session(tmp_path: Path):
    from one.core.presets import PresetDefinition

    session = _session(tmp_path)
    session._preset = PresetDefinition("default", "Default", "", "runtime")
    return session


def test_preset_snapshot_v3_roundtrip(tmp_path: Path) -> None:
    session = _preset_session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)
    state = session._preset_state(session._preset, session.model, session.temperature,
                                  session.thinking_level, session._base_tools, session._tool_policy)
    assert state["version"] == 3
    assert state["topP"] == 0.9 and state["topK"] == 20
    assert len(state["baseline"]) == 7


def test_preset_snapshot_v2_still_restores(tmp_path: Path) -> None:
    session = _preset_session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)
    state = session._preset_state(session._preset, session.model, session.temperature,
                                  session.thinking_level, session._base_tools, session._tool_policy)
    legacy = dict(state)
    legacy["version"] = 2
    legacy["baseline"] = state["baseline"][:5]
    legacy.pop("topP", None)
    legacy.pop("topK", None)
    session.restore_preset_state(legacy)
    # v2 has no sampling baseline, so the persisted session values survive.
    assert session.top_p == 0.9
    assert session.top_k == 20


def test_settings_sampling_fallback(tmp_path: Path) -> None:
    from one.core.settings_manager import SettingsManager

    settings = SettingsManager.in_memory({"generation": {"defaultTopP": 0.6, "defaultTopK": 12}})
    assert settings.get_default_top_p() == 0.6
    assert settings.get_default_top_k() == 12
    bad = SettingsManager.in_memory({"generation": {"defaultTopP": 3, "defaultTopK": -1}})
    assert bad.get_default_top_p() is None
    assert bad.get_default_top_k() is None


def test_settings_sampling_defaults_are_none() -> None:
    from one.core.settings_manager import SettingsManager

    settings = SettingsManager.in_memory()
    assert settings.get_default_top_p() is None
    assert settings.get_default_top_k() is None


def test_compaction_never_inherits_sampling(tmp_path: Path) -> None:
    session = _session(tmp_path)
    session.set_sampling(top_p=0.9, top_k=20)

    def chat(api_key, model, messages, thinking_level, top_p=None, top_k=None):  # noqa: ANN001
        raise AssertionError("not called")

    kwargs: dict = {}
    session._apply_sampling_kwargs(kwargs, inspect.signature(chat), purpose="compaction")
    assert kwargs == {}


def test_settings_fallback_used_when_model_has_no_default(tmp_path: Path) -> None:
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(
        tmp_path, runtime_key="sk-test",
        settings_override={"generation": {"defaultTopP": 0.6, "defaultTopK": 12}},
    )
    assert session.top_p is None and session.top_k is None
    assert session.effective_top_p == 0.6
    assert session.effective_top_k == 12


def test_model_default_wins_over_settings_fallback(tmp_path: Path) -> None:
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(
        tmp_path, runtime_key="sk-test",
        settings_override={"generation": {"defaultTopP": 0.6, "defaultTopK": 12}},
    )
    session.model.default_top_p = 0.85
    session.model.default_top_k = 25
    assert session.effective_top_p == 0.85
    assert session.effective_top_k == 25


# ---------------------------------------------------------------------------
# Regression: preset snapshot persistence vs. resume (review C1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sampling_change_survives_preset_snapshot_on_resume(tmp_path: Path) -> None:
    from one.core.agent_session_runtime import create_agent_session_runtime
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "p1.md").write_text(
        "---\nversion: 1\nid: p1\nname: P1\ntop_p: 0.1\ntop_k: 5\n---\nbody\n", encoding="utf-8"
    )

    class Loader:
        def __init__(self) -> None:
            self.agent_dir = str(tmp_path)

        async def reload(self) -> None:
            return None

        def get_extensions(self) -> dict[str, list[object]]:
            return {"extensions": []}

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "sk-test")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    manager = SessionManager.in_memory(str(tmp_path))
    runtime = await create_agent_session_runtime(
        {"agentDir": str(tmp_path), "settingsManager": SettingsManager.in_memory(),
         "modelRegistry": registry, "model": model, "preset": "p1"},
        {"cwd": str(tmp_path), "sessionManager": manager, "resourceLoader": Loader()},
    )
    runtime.session.set_sampling(top_p=0.9, top_k=50)
    snapshots = [e["state"] for e in manager.get_branch() if e.get("type") == "preset_state"]
    # The snapshot's effective keys must reflect the user's change, while the
    # baseline keeps the preset values so ``preset_modified`` stays accurate.
    assert snapshots[-1]["topP"] == 0.9 and snapshots[-1]["topK"] == 50
    assert snapshots[-1]["baseline"][5:] == [0.1, 5]

    resumed_manager = SessionManager.in_memory(str(tmp_path))
    for entry in manager.get_branch():
        resumed_manager._append(dict(entry))
    resumed = await create_agent_session_runtime(
        {"agentDir": str(tmp_path), "settingsManager": SettingsManager.in_memory(),
         "modelRegistry": registry, "model": model},
        {"cwd": str(tmp_path), "sessionManager": resumed_manager, "resourceLoader": Loader()},
    )
    assert resumed.session.top_p == 0.9
    assert resumed.session.top_k == 50


@pytest.mark.asyncio
async def test_legacy_v3_snapshot_without_top_keys_restores_baseline(tmp_path: Path) -> None:
    from one.core.presets import PresetDefinition
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    session._preset = PresetDefinition("default", "Default", "", "runtime")
    state = session._preset_state(
        session._preset, session.model, session.temperature, session.thinking_level,
        session._base_tools, session._tool_policy,
    )
    # Simulate an older v3 snapshot that only carried sampling in the baseline.
    state.pop("topP")
    state.pop("topK")
    state["baseline"][5], state["baseline"][6] = 0.6, 30
    session.restore_preset_state(state)
    assert session.top_p == 0.6
    assert session.top_k == 30
