# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json

from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry


def _registry(tmp_path):
    return ModelRegistry(AuthStorage.in_memory(), str(tmp_path / "models.json"))


def test_tombstone_hides_builtin_everywhere(tmp_path):
    registry = _registry(tmp_path)
    registry.delete_model("openai", "gpt-4o")
    assert registry.find("openai", "gpt-4o") is None
    assert ("openai", "gpt-4o") not in {(m.provider, m.id) for m in registry.all()}
    assert ("openai", "gpt-4o") not in {(m.provider, m.id) for m in registry.get_available()}
    assert registry.resolve("openai", "gpt-4o") is None
    assert ("openai", "gpt-4o") in registry._suppressed


def test_tombstone_survives_restart(tmp_path):
    registry = _registry(tmp_path)
    registry.delete_model("openai", "gpt-4o")
    fresh = _registry(tmp_path)
    assert fresh.find("openai", "gpt-4o") is None
    assert ("openai", "gpt-4o") not in {(m.provider, m.id) for m in fresh.all()}


def test_upsert_reenables_tombstoned_model(tmp_path):
    registry = _registry(tmp_path)
    registry.delete_model("openai", "gpt-4o")
    registry.upsert_model("openai", {"id": "gpt-4o", "contextWindow": 128000})
    model = registry.find("openai", "gpt-4o")
    assert model is not None and model.context_window == 128000
    assert ("openai", "gpt-4o") not in registry._suppressed
    data = json.loads(registry._models_path.read_text())
    entry = next(item for item in data["providers"]["openai"] if item["id"] == "gpt-4o")
    assert "disabled" not in entry


def test_reload_picks_up_external_file_changes(tmp_path):
    registry = _registry(tmp_path)
    path = registry._models_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"providers": {"ollama": [{"id": "outside", "url": "http://host/v1"}]}}))
    registry.reload_persisted()
    assert registry.find("ollama", "outside") is not None
    assert registry.catalog is not None


def test_malformed_file_stays_locked(tmp_path):
    registry = _registry(tmp_path)
    registry._models_path.parent.mkdir(parents=True, exist_ok=True)
    registry._models_path.write_text("not json")
    broken = _registry(tmp_path)
    assert broken.find("openai", "gpt-4.1") is not None
    try:
        broken.upsert_model("openai", {"id": "gpt-4.1"})
    except RuntimeError as exc:
        assert "malformed" in str(exc)
    else:  # pragma: no cover - defensive
        raise AssertionError("malformed models.json must block writes")
    assert broken._models_path.read_text() == "not json"


def test_tombstone_does_not_hide_other_models(tmp_path):
    registry = _registry(tmp_path)
    registry.delete_model("openai", "gpt-4o")
    assert registry.find("openai", "gpt-4.1") is not None
    assert registry.find("anthropic", "claude-3-7-sonnet-latest") is not None
