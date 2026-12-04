# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from one.core.auth_storage import AuthStorage
from one.core.model_registry import BUILTIN_MODELS, ModelRegistry
from one.core.models_manager import models_registry_operation
from one.core.settings_manager import SettingsManager
from one.core.types import ModelInfo
from one.providers.registry import build_provider_registry


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://example.test:11434/v1")
    manager = SettingsManager(str(tmp_path), str(tmp_path / "state"))
    registry = ModelRegistry(AuthStorage.in_memory(), str(tmp_path / "state" / "models.json"))
    return SimpleNamespace(settings_manager=manager, model_registry=registry, providers=build_provider_registry(),
                           model=None, is_streaming=False, _is_compacting=False,
                           set_model=AsyncMock())


async def _entries(session) -> list[dict]:
    result = await models_registry_operation(session, "models_entries", {})
    assert result["ok"]
    return result["entries"]


@pytest.mark.asyncio
async def test_entries_list_builtins_and_persisted_without_keys(session):
    session.model_registry.upsert_model("ollama", {"id": "local-model", "url": "http://host/v1"})
    session.model_registry.set_stored_api_key("openai", "secret-key")
    entries = await _entries(session)
    keys = {(entry["provider"], entry["id"]) for entry in entries}
    assert ("openai", "gpt-4.1") in keys
    assert ("ollama", "local-model") in keys
    ollama = next(entry for entry in entries if entry["id"] == "local-model")
    assert ollama["persisted"] is True and ollama["url"] == "http://host/v1"
    openai = next(entry for entry in entries if entry["id"] == "gpt-4.1")
    assert openai["builtin"] is True and openai["authConfigured"] is True
    assert "secret-key" not in json.dumps(entries)
    assert all("apiKey" not in entry for entry in entries)


@pytest.mark.asyncio
async def test_save_writes_models_and_auth_separately(session):
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": 500000,
        "reasoning": True, "inputImage": True, "apiKey": "sk-test", "clearKey": False,
        "makeDefault": True,
    })
    assert result["ok"], result
    models = json.loads(session.model_registry._models_path.read_text())
    assert "sk-test" not in json.dumps(models)
    entry = next(item for item in models["providers"]["openai"] if item["id"] == "gpt-4.1")
    assert entry["contextWindow"] == 500000
    assert session.model_registry.get_api_key_and_headers(ModelInfo("openai", "gpt-4.1"))["apiKey"] == "sk-test"
    assert session.settings_manager.get_default_model() == "gpt-4.1"
    assert session.set_model.await_args.args[0].id == "gpt-4.1"


@pytest.mark.asyncio
async def test_save_clear_key_and_keep_on_blank(session):
    await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "sk-test", "clearKey": False,
        "makeDefault": False,
    })
    # Blank key keeps the stored key.
    await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    status = session.model_registry.get_provider_auth_status("openai")
    assert status["configured"] is True
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": True,
        "makeDefault": False,
    })
    assert result["ok"]
    assert session.model_registry.get_provider_auth_status("openai")["configured"] is False


@pytest.mark.asyncio
async def test_save_normalizes_local_urls_and_rejects_bad_input(session):
    result = await models_registry_operation(session, "models_save", {
        "provider": "ollama", "model": "m", "url": "http://host:11434", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    assert result["ok"] and session.model_registry.find("ollama", "m").base_url == "http://host:11434/v1"
    bad = await models_registry_operation(session, "models_save", {
        "provider": "nope", "model": "m", "url": "http://host", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    assert bad["ok"] is False
    for payload in (
        {"provider": "openai", "model": "", "url": "", "contextWindow": None, "reasoning": True,
         "inputImage": False, "apiKey": "", "clearKey": False, "makeDefault": False},
        {"provider": "openai", "model": "gpt-4o", "url": "file:///tmp", "contextWindow": None,
         "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False, "makeDefault": False},
        {"provider": "openai", "model": "gpt-4o", "url": "", "contextWindow": -4, "reasoning": True,
         "inputImage": False, "apiKey": "", "clearKey": False, "makeDefault": False},
    ):
        result = await models_registry_operation(session, "models_save", payload)
        assert result["ok"] is False


@pytest.mark.asyncio
async def test_delete_removes_entry_and_tombstones_builtin(session):
    session.model_registry.upsert_model("ollama", {"id": "temp", "url": "http://host/v1"})
    removed = await models_registry_operation(session, "models_delete", {"provider": "ollama", "model": "temp"})
    assert removed["ok"]
    assert session.model_registry.find("ollama", "temp") is None
    tombstoned = await models_registry_operation(session, "models_delete", {"provider": "openai", "model": "gpt-4o"})
    assert tombstoned["ok"]
    assert session.model_registry.find("openai", "gpt-4o") is None
    data = json.loads(session.model_registry._models_path.read_text())
    assert {"id": "gpt-4o", "disabled": True} in data["providers"]["openai"]
    # Restart keeps it suppressed.
    fresh = ModelRegistry(AuthStorage.in_memory(), str(session.model_registry._models_path))
    assert fresh.find("openai", "gpt-4o") is None


@pytest.mark.asyncio
async def test_delete_blocks_current_and_default(session):
    session.model = ModelInfo("openai", "gpt-4.1")
    result = await models_registry_operation(session, "models_delete", {"provider": "openai", "model": "gpt-4.1"})
    assert result["ok"] is False and "in use" in result["error"]
    session.model = None
    session.settings_manager.set_default_provider("openai")
    session.settings_manager.set_default_model("gpt-4.1")
    result = await models_registry_operation(session, "models_delete", {"provider": "openai", "model": "gpt-4.1"})
    assert result["ok"] is False and "default" in result["error"]


@pytest.mark.asyncio
async def test_save_rejects_malformed_and_stale_session(session):
    session.model_registry._models_path.parent.mkdir(parents=True, exist_ok=True)
    session.model_registry._models_path.write_text("broken")
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    assert result["ok"] is False and "malformed" in result["error"]
    session.model_registry._models_path.unlink()
    session.model_registry.reload_persisted()
    result = await models_registry_operation(
        session, "models_save",
        {"provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
         "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False, "makeDefault": False},
        is_current=lambda: False,
    )
    assert result["ok"] is False and "Session changed" in result["error"]
    assert not session.model_registry._models_path.exists()


@pytest.mark.asyncio
async def test_discover_is_local_only_and_validates_url(session, monkeypatch):
    async def fake(provider, url):
        return ["served"]

    monkeypatch.setattr("one.core.local_provider_setup._discover", fake)
    result = await models_registry_operation(session, "models_discover", {"provider": "ollama", "url": "http://host"})
    assert result == {"ok": True, "provider": "ollama", "url": "http://host", "models": ["served"]}
    result = await models_registry_operation(session, "models_discover", {"provider": "openai", "url": "http://host"})
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_builtin_list_is_stable(session):
    entries = await _entries(session)
    builtin_pairs = {(item.provider, item.id) for item in BUILTIN_MODELS}
    assert builtin_pairs <= {(entry["provider"], entry["id"]) for entry in entries}


@pytest.mark.asyncio
async def test_busy_session_rejects_mutations(session):
    session.is_streaming = True
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    assert result["ok"] is False and "Wait" in result["error"]


def test_upsert_preserves_unknown_fields(tmp_path):
    registry = ModelRegistry(AuthStorage.in_memory(), str(tmp_path / "models.json"))
    path = registry._models_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": {"openai": [{"id": "gpt-4.1", "custom": "keep", "url": "http://old"}]}}))
    registry.reload_persisted()
    registry.upsert_model("openai", {"id": "gpt-4.1", "contextWindow": 1234})
    entry = json.loads(path.read_text())["providers"]["openai"][0]
    assert entry["custom"] == "keep" and entry["url"] == "http://old" and entry["contextWindow"] == 1234


def test_delete_unknown_entry_is_an_error(tmp_path):
    registry = ModelRegistry(AuthStorage.in_memory(), str(tmp_path / "models.json"))
    with pytest.raises(ValueError):
        registry.delete_model("openai", "not-configured")


@pytest.mark.asyncio
async def test_set_default_does_not_persist_builtin_as_override(session):
    before = session.model_registry._models_path
    result = await models_registry_operation(session, "models_default", {
        "provider": "openai", "model": "gpt-4.1",
    })
    assert result["ok"], result
    assert not before.exists()
    assert session.settings_manager.get_default_provider() == "openai"
    assert session.settings_manager.get_default_model() == "gpt-4.1"
    assert session.model_registry.find("openai", "gpt-4.1") is not None


@pytest.mark.asyncio
async def test_entries_expose_stored_values_separately_from_derived(session):
    entries = await _entries(session)
    model = next(item for item in entries if item["id"] == "gpt-4.1")
    # Catalog-derived context must not be presented as a stored manual value.
    assert model["contextWindow"] is not None
    assert model["storedContextWindow"] is None
    assert model["storedUrl"] == ""

    session.model_registry.upsert_model("ollama", {"id": "kept", "url": "http://host/v1", "contextWindow": 8192})
    entries = await _entries(session)
    kept = next(item for item in entries if item["id"] == "kept")
    assert kept["storedContextWindow"] == 8192
    assert kept["storedUrl"] == "http://host/v1"


@pytest.mark.asyncio
async def test_editing_builtin_does_not_freeze_derived_context(session):
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": False, "inputImage": False, "apiKey": "", "clearKey": False,
        "makeDefault": False,
    })
    assert result["ok"], result
    entry = json.loads(session.model_registry._models_path.read_text())["providers"]["openai"][0]
    assert "contextWindow" not in entry
    assert "url" not in entry
    assert entry["reasoning"] is False


@pytest.mark.asyncio
async def test_save_rejects_new_key_and_clear_together(session):
    result = await models_registry_operation(session, "models_save", {
        "provider": "openai", "model": "gpt-4.1", "url": "", "contextWindow": None,
        "reasoning": True, "inputImage": False, "apiKey": "sk-new", "clearKey": True,
        "makeDefault": False,
    })
    assert result["ok"] is False
    assert "either" in result["error"].lower()


@pytest.mark.asyncio
async def test_default_rejects_unregistered_model(session):
    result = await models_registry_operation(session, "models_default", {
        "provider": "openai", "model": "does-not-exist",
    })
    assert result["ok"] is False and "not configured" in result["error"]
