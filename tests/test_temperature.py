# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import math
from pathlib import Path

import pytest

from one.core.temperature import nearest_temperature_mode, normalize_temperature, temperature_for_mode
from one.providers.gemini import GeminiAdapter
from one.providers.ollama import OllamaCloudAdapter
from one.providers.openai_compatible import OpenAICompatibleAdapter


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, 0.0), ("0.0", 0.0), ("-0.0", 0.0), ("0.54", 0.5), ("0.55", 0.6), (1.2, 1.2)],
)
def test_temperature_normalizes_to_tenths(value: object, expected: float) -> None:
    assert normalize_temperature(value) == expected


def test_temperature_negative_zero_is_canonical_positive_zero() -> None:
    assert math.copysign(1, normalize_temperature("-0.0")) == 1


@pytest.mark.parametrize("value", [-0.1, 1.3, "no", True, float("inf")])
def test_temperature_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ValueError):
        normalize_temperature(value)


def test_temperature_presets_and_deterministic_nearest_mode() -> None:
    assert temperature_for_mode("creative") == 0.8
    assert nearest_temperature_mode(1.0) == "creative"  # tie uses preset order
    assert nearest_temperature_mode(0.9) == "creative"


def test_supported_provider_payloads_receive_exact_temperature() -> None:
    messages = [{"role": "user", "content": "hi"}]
    openai = OpenAICompatibleAdapter("test", "https://example.invalid")
    assert openai._build_payload("m", messages, "off", temperature=0.9)["temperature"] == 0.9

    ollama = OllamaCloudAdapter("https://example.invalid")
    assert ollama._build_payload("m", messages, "off", temperature=0.9)["options"]["temperature"] == 0.9

    assert "temperature" in __import__("inspect").signature(GeminiAdapter.chat).parameters


def _session(tmp_path: Path):
    from tests.support.tui import _mk_app_session

    return _mk_app_session(tmp_path, runtime_key="sk-test")


def test_session_temperature_change_is_emitted_and_persisted(tmp_path: Path) -> None:
    session = _session(tmp_path)
    events: list[dict] = []
    session.subscribe(events.append)

    assert session.set_temperature(0.0) == 0.0
    assert session.adjust_temperature(1.2) == 1.2
    assert session.temperature_mode == "experimental"
    assert events == [
        {"type": "temperature_change", "temperature": 0.0, "temperatureMode": "coder"},
        {"type": "temperature_change", "temperature": 1.2, "temperatureMode": "experimental"},
    ]
    context = session.session_manager.build_session_context()
    assert context["temperature"] == 1.2
    assert [entry["type"] for entry in session.session_manager.get_entries() if entry["type"] == "temperature_change"] == [
        "temperature_change",
        "temperature_change",
    ]


@pytest.mark.asyncio
async def test_subagent_temperature_inherits_overrides_and_does_not_change_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = _session(tmp_path)
    session.set_temperature(0.5)
    seen: list[float] = []

    async def capture(task, model, tools, depth, temperature=None, **kwargs):  # noqa: ANN001
        assert temperature is not None
        seen.append(temperature)
        return {"ok": True, "goalSuccess": True, "summary": task, "finished": True}

    monkeypatch.setattr(session, "_run_subagent", capture)
    await session._spawn_subagent({"task": "inherit"})
    await session._spawn_subagent({"task": "numeric", "temperature": "0.2", "temperatureMode": "creative"})
    await session._spawn_subagent({"task": "mode", "temperatureMode": "experimental"})
    assert seen == [0.5, 0.2, 1.2]
    assert session.temperature == 0.5
    with pytest.raises(ValueError):
        await session._spawn_subagent({"task": "bad", "temperature": "wat"})
    with pytest.raises(ValueError):
        await session._spawn_subagent({"task": "bad", "temperatureMode": "wat"})


@pytest.mark.asyncio
async def test_subagent_provider_receives_inherited_temperature(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    session = _session(tmp_path)
    session.set_temperature(0.8)
    captured: list[float] = []

    class Provider:
        async def chat(self, api_key, model, messages, thinking_level, temperature=None, **kwargs):  # noqa: ANN001
            captured.append(temperature)
            return ChatResult(text="done", raw={}, usage={}, stop_reason="stop")

    session.providers = {"openai": Provider()}
    result = await session._run_subagent("child", session.model, ["finish"], 0)
    assert captured and set(captured) == {0.8}
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_runtime_restores_persisted_temperature(tmp_path: Path) -> None:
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
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    assert model is not None
    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_temperature_change(0.2)
    runtime = await create_agent_session_runtime(
        {"settingsManager": SettingsManager.in_memory(), "modelRegistry": registry, "model": model},
        {"cwd": str(tmp_path), "sessionManager": manager, "resourceLoader": Loader()},
    )
    assert runtime.session.temperature == 0.2
    assert runtime.session.temperature_mode == "coder"


# ---------------------------------------------------------------------------
# Layer resolution: model defaultTemperature in models.json
# ---------------------------------------------------------------------------


def _runtime_loader(agent_dir: str | None = None):
    class _Loader:
        def __init__(self) -> None:
            self.agent_dir = agent_dir

        async def reload(self) -> None:
            return None

        def get_extensions(self) -> dict[str, list[object]]:
            return {"extensions": []}

    return _Loader()


async def _runtime(
    tmp_path: Path,
    *,
    models: dict | None = None,
    settings: dict | None = None,
    manager=None,
    bootstrap: dict | None = None,
    agent_dir: str | None = None,
    fresh: bool = False,
):
    import json

    from one.core.agent_session_runtime import create_agent_session_runtime
    from one.core.auth_storage import AuthStorage
    from one.core.model_registry import BUILTIN_MODELS, ModelRegistry
    from one.core.session_manager import SessionManager
    from one.core.settings_manager import SettingsManager

    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "sk-test")
    registry = ModelRegistry.create(auth, str(tmp_path / "models.json"))
    if models:
        (tmp_path / "models.json").write_text(json.dumps(models), encoding="utf-8")
        registry.reload_persisted()
    pinned = next(
        m for m in BUILTIN_MODELS if (m.provider, m.id) == ("openai", "gpt-4.1")
    )
    model = next(
        (m for m in registry.all() if (m.provider, m.id) == ("openai", "gpt-4.1")), pinned
    )
    base = {"agentDir": agent_dir or str(tmp_path), "settingsManager": SettingsManager.in_memory(settings or {}),
            "modelRegistry": registry, "model": model}
    base.update(bootstrap or {})
    return await create_agent_session_runtime(
        base,
        {
            "cwd": str(tmp_path),
            "sessionManager": manager or SessionManager.in_memory(str(tmp_path)),
            "resourceLoader": _runtime_loader(agent_dir),
            "freshSession": fresh,
        },
    )


@pytest.mark.asyncio
async def test_model_default_temperature_applies_to_new_session(tmp_path: Path) -> None:
    runtime = await _runtime(
        tmp_path, models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}}
    )
    assert runtime.session.model.default_temperature == 0.3
    assert runtime.session.temperature == 0.3
    assert runtime.session.temperature_source == "model"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_explicit_temperature_beats_model_default(tmp_path: Path) -> None:
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        bootstrap={"temperature": 0.9, "explicitTemperature": True},
    )
    assert runtime.session.temperature == 0.9
    assert runtime.session.temperature_source == "explicit"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_preset_temperature_beats_model_default(tmp_path: Path) -> None:
    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "cool.md").write_text(
        "---\nversion: 1\nid: cool\nname: Cool\ntemperature: 0.2\n---\nCool.\n", encoding="utf-8"
    )
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        bootstrap={"preset": "cool"},
        agent_dir=str(tmp_path),
    )
    assert runtime.session.temperature == 0.2
    assert runtime.session.temperature_source == "preset"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_settings_default_used_when_model_declares_none(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, settings={"defaultTemperature": 0.7})
    assert runtime.session.model.default_temperature is None
    assert runtime.session.temperature == 0.7
    assert runtime.session.temperature_source == "settings"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_absent_settings_key_keeps_balanced_default(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path)
    assert runtime.session.temperature == 0.5
    assert runtime.session.temperature_source == "settings"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_explicit_null_settings_means_no_forced_temperature(tmp_path: Path) -> None:
    from one.core.settings_manager import SettingsManager

    settings = SettingsManager.in_memory({"defaultTemperature": None})
    assert settings.get_temperature_default() is None
    # Legacy getter keeps its historical balanced value.
    assert settings.get_default_temperature() == 0.5
    runtime = await _runtime(tmp_path, settings={"defaultTemperature": None})
    assert runtime.session.temperature == 0.5  # display fallback only
    assert runtime.session.temperature_source == "none"
    assert runtime.session.effective_temperature is None
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_model_default_beats_settings_default(tmp_path: Path) -> None:
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        settings={"defaultTemperature": 0.7},
    )
    assert runtime.session.temperature == 0.3
    assert runtime.session.temperature_source == "model"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_resume_keeps_persisted_temperature_over_model_default(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_temperature_change(1.0)
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        manager=manager,
    )
    assert runtime.session.temperature == 1.0
    assert runtime.session.temperature_source == "explicit"
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_resume_keeps_persisted_temperature_over_preset_default(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "cool.md").write_text(
        "---\nversion: 1\nid: cool\nname: Cool\ntemperature: 0.2\n---\nCool.\n", encoding="utf-8"
    )
    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_temperature_change(1.0)
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        bootstrap={"preset": "cool"},
        manager=manager,
        agent_dir=str(tmp_path),
    )
    assert runtime.session.temperature == 1.0
    await runtime.session.dispose()


@pytest.mark.asyncio
async def test_fresh_session_ignores_persisted_temperature(tmp_path: Path) -> None:
    from one.core.session_manager import SessionManager

    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_temperature_change(1.0)
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}},
        manager=manager,
        fresh=True,
    )
    assert runtime.session.temperature == 0.3
    await runtime.session.dispose()


def test_resolve_temperature_returns_first_declared_layer() -> None:
    from one.core.temperature import resolve_temperature

    assert resolve_temperature(explicit=0.1, preset=0.2, model_default=0.3, settings_default=0.4) == 0.1
    assert resolve_temperature(preset=0.2, model_default=0.3, settings_default=0.4) == 0.2
    assert resolve_temperature(model_default=0.3, settings_default=0.4) == 0.3
    assert resolve_temperature(settings_default=0.4) == 0.4
    assert resolve_temperature() is None
    # 0.0 is a real value, never treated as "unset".
    assert resolve_temperature(explicit=0.0, model_default=0.3) == 0.0


@pytest.mark.asyncio
async def test_zero_temperature_is_sent_not_treated_as_unset(tmp_path: Path) -> None:
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.0}]}},
        settings={"defaultTemperature": 0.7},
    )
    assert runtime.session.temperature == 0.0
    assert runtime.session.temperature_source == "model"
    await runtime.session.dispose()


def test_model_switch_re_resolves_inherited_temperature(tmp_path: Path) -> None:
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    # Session started from settings default; a model default must re-resolve.
    assert session.temperature_source == "settings"
    session.model.default_temperature = 0.1
    session._refresh_temperature_for_model()
    assert session.temperature == 0.1
    assert session.temperature_source == "model"


def test_model_switch_keeps_explicit_temperature(tmp_path: Path) -> None:
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    session.set_temperature(0.9)
    session.model.default_temperature = 0.1
    session._refresh_temperature_for_model()
    assert session.temperature == 0.9
    assert session.temperature_source == "explicit"


@pytest.mark.asyncio
async def test_provider_receives_model_default_temperature(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    runtime = await _runtime(
        tmp_path, models={"providers": {"openai": [{"id": "gpt-4.1", "defaultTemperature": 0.3}]}}
    )
    session = runtime.session
    captured: list[float | None] = []

    class Provider:
        async def chat(self, api_key, model, messages, thinking_level, temperature=None, **kwargs):  # noqa: ANN001, ARG002
            captured.append(temperature)
            return ChatResult(text="done", raw={}, usage={}, stop_reason="stop")

    session.providers = {"openai": Provider()}
    await session._invoke_provider([{"role": "user", "content": "hi"}], allow_live_stream=False)
    assert captured == [0.3]
    await session.dispose()


@pytest.mark.asyncio
async def test_provider_omits_temperature_when_no_layer_forces_it(tmp_path: Path) -> None:
    from one.providers.base import ChatResult

    runtime = await _runtime(tmp_path, settings={"defaultTemperature": None})
    session = runtime.session
    captured: list[object] = []
    sentinel = object()

    class Provider:
        async def chat(self, api_key, model, messages, thinking_level, temperature=sentinel, **kwargs):  # noqa: ANN001, ARG002
            captured.append(temperature)
            return ChatResult(text="done", raw={}, usage={}, stop_reason="stop")

    session.providers = {"openai": Provider()}
    await session._invoke_provider([{"role": "user", "content": "hi"}], allow_live_stream=False)
    # The kwarg is never passed at all, so the provider default stays in force.
    assert captured == [sentinel]
    await session.dispose()


@pytest.mark.asyncio
async def test_settings_layer_follows_set_default_temperature_in_memory() -> None:
    from one.core.settings_manager import SettingsManager

    settings = SettingsManager.in_memory()
    assert settings.get_temperature_default() == 0.5
    settings.set_default_temperature(0.3)
    # The resolution layer must see the persisted change, not a stale initial copy.
    assert settings.get_temperature_default() == 0.3
    assert settings.get_default_temperature() == 0.3


@pytest.mark.asyncio
async def test_subagent_inherits_none_instead_of_display_fallback(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, settings={"defaultTemperature": None})
    parent = runtime.session
    assert parent.temperature_source == "none"
    captured: dict[str, object] = {}

    async def fake_run(task, sub_model, sub_tools, depth, temperature=None, thinking_level=None, **kwargs):  # noqa: ANN001
        captured["temperature"] = temperature
        captured["source"] = kwargs.get("temperature_source")
        return {"ok": True, "goalSuccess": True, "summary": task, "finished": True}

    parent._run_subagent = fake_run  # type: ignore[method-assign]
    await parent._spawn_subagent({"task": "child"})
    assert captured["temperature"] is None
    assert captured["source"] == "none"
    await parent.dispose()


@pytest.mark.asyncio
async def test_subagent_inherits_explicit_temperature(tmp_path: Path) -> None:
    runtime = await _runtime(tmp_path, settings={"defaultTemperature": 0.4})
    parent = runtime.session
    parent.set_temperature(0.9)
    captured: dict[str, object] = {}

    async def fake_run(task, sub_model, sub_tools, depth, temperature=None, thinking_level=None, **kwargs):  # noqa: ANN001
        captured["temperature"] = temperature
        captured["source"] = kwargs.get("temperature_source")
        return {"ok": True, "goalSuccess": True, "summary": task, "finished": True}

    parent._run_subagent = fake_run  # type: ignore[method-assign]
    await parent._spawn_subagent({"task": "child"})
    assert captured["temperature"] == 0.9
    assert captured["source"] == "explicit"
    await parent.dispose()


@pytest.mark.asyncio
async def test_preset_model_switch_re_resolves_inherited_temperature(tmp_path: Path) -> None:

    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "switch.md").write_text(
        "---\nversion: 1\nid: switch\nname: Switch\nmodel: openai/gpt-4o\n---\nbody\n", encoding="utf-8"
    )
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4o", "defaultTemperature": 1.1}]}},
    )
    session = runtime.session
    assert session.temperature_source == "settings"
    session.activate_preset("switch", str(tmp_path))
    assert session.model is not None and session.model.id == "gpt-4o"
    assert session.temperature == 1.1
    assert session.temperature_source == "model"
    await session.dispose()


@pytest.mark.asyncio
async def test_preset_temperature_still_wins_over_model_default_on_switch(tmp_path: Path) -> None:

    presets = tmp_path / "presets"
    presets.mkdir()
    (presets / "hot.md").write_text(
        "---\nversion: 1\nid: hot\nname: Hot\nmodel: openai/gpt-4o\ntemperature: 0.2\n---\nbody\n",
        encoding="utf-8",
    )
    runtime = await _runtime(
        tmp_path,
        models={"providers": {"openai": [{"id": "gpt-4o", "defaultTemperature": 1.1}]}},
    )
    session = runtime.session
    session.activate_preset("hot", str(tmp_path))
    assert session.temperature == 0.2
    assert session.temperature_source == "preset"
    await session.dispose()


def test_effective_temperature_is_projected_not_raw_fallback(tmp_path: Path) -> None:
    from tests.support.tui import _mk_app_session

    session = _mk_app_session(tmp_path)
    session.temperature_source = "none"
    session.temperature = 0.5
    # The raw attribute stays a display fallback; the effective projection and
    # the preset-visible settings must report "no forced value".
    assert session.effective_temperature is None
    assert session.preset_effective_settings["temperature"] is None
