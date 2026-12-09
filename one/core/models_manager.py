"""Model management operations shared by TUI modes and the runtime host.

The service owns validation, persistence ordering and safety guards for the
Models screen.  It never returns or logs API keys: the key is written straight
to ``AuthStorage`` (``auth.json``), while ``models.json`` only holds model
configuration.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from one.core.model_registry import BUILTIN_MODELS
from one.core.persistence import load_json_text_safe
from one.core.types import ModelInfo
from one.providers.registry import supported_provider_names

_MAX_TEXT = 1024


def _validate_model_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > _MAX_TEXT
        or value != value.strip()
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("Enter a valid model ID.")
    return value


def _validate_url(value: Any) -> str:
    from one.core.local_provider_setup import _url

    return _url(value)


def _validate_context_window(value: Any) -> int | None:
    if value in (None, ""):
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= 10_000_000:
        raise ValueError("Context window must be a positive integer.")
    return value


def _validate_generation_defaults(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate only the generation-default keys the caller actually sent.

    An absent key is left untouched so older callers cannot erase a stored
    model default; an explicit ``None``/blank clears it, which ``upsert_model``
    turns into key removal ("no forced value").
    """
    from one.core.sampling import normalize_supported_parameters, optional_top_k, optional_top_p
    from one.core.temperature import normalize_temperature

    out: dict[str, Any] = {}
    if "defaultTemperature" in payload:
        value = payload["defaultTemperature"]
        try:
            out["defaultTemperature"] = None if value in (None, "") else normalize_temperature(value)
        except ValueError as exc:
            raise ValueError(f"temperature default: {exc}") from exc
    if "defaultTopP" in payload:
        value = payload["defaultTopP"]
        try:
            out["defaultTopP"] = None if value in (None, "") else optional_top_p(value)
        except ValueError as exc:
            raise ValueError(f"top_p default: {exc}") from exc
    if "defaultTopK" in payload:
        value = payload["defaultTopK"]
        try:
            out["defaultTopK"] = None if value in (None, "") else optional_top_k(value)
        except ValueError as exc:
            raise ValueError(f"top_k default: {exc}") from exc
    if "supportedParameters" in payload:
        try:
            names = normalize_supported_parameters(payload["supportedParameters"])
        except ValueError as exc:
            raise ValueError(f"supported parameters: {exc}") from exc
        # An empty declaration would read as a restriction; the runtime treats
        # an empty set as "not declared", so store absence instead.
        out["supportedParameters"] = sorted(names) or None
    return out


def _read_models_document(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data, err = load_json_text_safe(path)
    if err is not None or not isinstance(data, dict):
        raise ValueError("models.json is malformed; repair it before changing models.")
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("models.json providers is not an object; repair it before changing models.")
    return data


def _builtin_ids() -> set[tuple[str, str]]:
    return {(item.provider, item.id) for item in BUILTIN_MODELS}


def _stored_entries(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Raw models.json entries keyed by identity (tombstones included)."""
    try:
        data = _read_models_document(path)
    except ValueError:
        return {}
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for provider, entries in data.get("providers", {}).items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                result[(provider, entry["id"])] = entry
    return result


def _entry_dto(
    session: Any,
    model: ModelInfo,
    *,
    persisted: bool,
    builtin: bool,
    suppressed: bool,
    stored: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    settings = session.settings_manager
    current = session.model
    status = status or session.model_registry.get_provider_auth_status(model.provider)
    # Only values physically present in models.json may be written back by the
    # editor.  ``contextWindow``/``url`` here include catalog and adapter
    # fallbacks, so persisting them verbatim would turn derived metadata into a
    # permanent manual override (and silently freeze future catalog updates).
    raw = stored or {}
    return {
        "provider": model.provider,
        "id": model.id,
        "url": model.base_url,
        "contextWindow": model.context_window,
        "storedUrl": raw.get("url") or raw.get("baseUrl") or "",
        "storedContextWindow": raw.get("contextWindow") if isinstance(raw.get("contextWindow"), int) else None,
        "reasoning": model.reasoning,
        "inputImage": model.input_image,
        # Sampling defaults are model-local config, never catalog-derived, so
        # the validated ModelInfo value is also the stored value.
        "defaultTemperature": model.default_temperature,
        "defaultTopP": model.default_top_p,
        "defaultTopK": model.default_top_k,
        "supportedParameters": sorted(model.supported_parameters),
        "persisted": persisted,
        "builtin": builtin,
        "suppressed": suppressed,
        "authConfigured": bool(status.get("configured")),
        "requiresApiKey": bool(status.get("requiresApiKey")),
        "isDefault": settings.get_default_provider() == model.provider and settings.get_default_model() == model.id,
        "isCurrent": bool(current and current.provider == model.provider and current.id == model.id),
        "metadataSource": model.metadata_source,
    }


def _entries(session: Any) -> dict[str, Any]:
    registry = session.model_registry
    stored = _stored_entries(registry._models_path)
    persisted = {key for key, entry in stored.items() if entry.get("disabled") is not True}
    builtin = _builtin_ids()
    statuses: dict[str, dict[str, Any]] = {}
    entries: list[dict[str, Any]] = []
    for model in registry.all():
        key = (model.provider, model.id)
        if model.provider not in statuses:
            statuses[model.provider] = registry.get_provider_auth_status(model.provider)
        entries.append(
            _entry_dto(
                session,
                model,
                persisted=key in persisted,
                builtin=key in builtin,
                suppressed=False,
                stored=stored.get(key),
                status=statuses[model.provider],
            )
        )
    seen = {(item["provider"], item["id"]) for item in entries}
    for provider, model_id in sorted(registry._suppressed):
        if (provider, model_id) in seen:
            continue
        model = ModelInfo(provider=provider, id=model_id)
        if provider not in statuses:
            statuses[provider] = registry.get_provider_auth_status(provider)
        entries.append(
            _entry_dto(
                session,
                model,
                persisted=True,
                builtin=(provider, model_id) in builtin,
                suppressed=True,
                stored=stored.get((provider, model_id)),
                status=statuses[provider],
            )
        )
        seen.add((provider, model_id))
    entries.sort(key=lambda item: (item["provider"], item["id"]))
    return {"ok": True, "entries": entries}


def _check_idle(session: Any) -> None:
    if session.is_streaming or getattr(session, "_is_compacting", False):
        raise ValueError("Wait for the current response or compaction to finish before changing models.")


def _project_conflict(session: Any, provider: str, model_id: str) -> None:
    manager = session.settings_manager
    project_path = getattr(manager, "_project_path", None)
    project = getattr(manager, "_project", {}) or {}
    if project_path:
        path = Path(project_path)
        if path.exists():
            data, err = load_json_text_safe(path)
            if err is not None or not isinstance(data, dict):
                raise ValueError("Project settings are malformed; repair them before saving.")
            project = data
    if any(
        key in project and project[key] not in (None, value)
        for key, value in (("defaultProvider", provider), ("defaultModel", model_id))
    ):
        raise ValueError("Project defaults conflict; update project settings before saving.")


async def _sync_model(session: Any, provider: str, model_id: str) -> None:
    registry = session.model_registry
    selected = registry.find(provider, model_id)
    if selected is None:
        return
    settings = session.settings_manager
    settings.set_default_provider(provider)
    settings.set_default_model(model_id)
    await session.set_model(selected, enrich=False)


async def _save(session: Any, payload: dict[str, Any], *, is_current: Callable[[], bool]) -> dict[str, Any]:
    _check_idle(session)
    provider = payload.get("provider")
    if not isinstance(provider, str) or provider not in supported_provider_names():
        raise ValueError("Choose a supported provider.")
    model_id = _validate_model_id(payload.get("model"))
    url_value = payload.get("url")
    url = _validate_url(url_value) if isinstance(url_value, str) and url_value.strip() else ""
    # Match the adapter chat paths: Ollama appends /chat/completions, llama.cpp
    # and Strata append /v1/chat/completions from the server root.
    if url and provider == "ollama" and not url.endswith("/v1"):
        url += "/v1"
    elif url and provider in {"llama.cpp", "strata"} and url.endswith("/v1"):
        url = url[:-3]
    context_window = _validate_context_window(payload.get("contextWindow"))
    reasoning = bool(payload.get("reasoning", True))
    input_image = bool(payload.get("inputImage", False))
    api_key = payload.get("apiKey")
    clear_key = bool(payload.get("clearKey", False))
    make_default = bool(payload.get("makeDefault", False))
    if api_key is not None and not isinstance(api_key, str):
        raise ValueError("API key must be text.")
    if api_key and len(api_key) > 8192:
        raise ValueError("API key is too long.")
    if api_key and clear_key:
        raise ValueError("Choose either a new API key or remove the stored key, not both.")
    if make_default:
        _project_conflict(session, provider, model_id)
    sampling = _validate_generation_defaults(payload)
    if "supportedParameters" in sampling:
        # The editor only exposes top_p/top_k.  Keep a declaration of any other
        # parameter (today: ``temperature``) that the entry already carried so
        # saving the form cannot silently narrow the model's capability.
        existing = _stored_entries(session.model_registry._models_path).get((provider, model_id), {})
        previous = existing.get("supportedParameters")
        if isinstance(previous, list):
            kept = {name for name in previous if isinstance(name, str) and name not in {"top_p", "top_k"}}
            merged = sorted(kept | set(sampling["supportedParameters"] or ()))
            sampling["supportedParameters"] = merged or None
    entry: dict[str, Any] = {
        "id": model_id,
        "reasoning": reasoning,
        "inputImage": input_image,
        **sampling,
    }
    if url:
        entry["url"] = url
    if context_window is not None:
        entry["contextWindow"] = context_window
    registry = session.model_registry
    if not is_current():
        raise ValueError("Session changed; reopen Models. Nothing was saved.")
    registry.upsert_model(provider, entry)
    current = getattr(session, "model", None)
    if current is not None and (current.provider, current.id) == (provider, model_id):
        # ``upsert_model`` reloads the registry into new objects; the live
        # session keeps the old ModelInfo.  Refresh the sampling fields so an
        # edit of the model in use applies immediately instead of at the next
        # switch.
        refreshed = registry.find(provider, model_id)
        if refreshed is not None:
            current.default_temperature = refreshed.default_temperature
            current.default_top_p = refreshed.default_top_p
            current.default_top_k = refreshed.default_top_k
            current.supported_parameters = refreshed.supported_parameters
            notify = getattr(session, "notify_sampling_defaults_changed", None)
            if callable(notify):
                notify()
    if api_key:
        registry.set_stored_api_key(provider, api_key)
    elif clear_key:
        registry.remove_stored_api_key(provider)
    if make_default:
        if not is_current():
            raise ValueError("Session changed; reopen Models and review saved configuration.")
        await _sync_model(session, provider, model_id)
    return {"ok": True, "provider": provider, "model": model_id}


async def _set_default(session: Any, payload: dict[str, Any], *, is_current: Callable[[], bool]) -> dict[str, Any]:
    """Select a registered model as default without rewriting its configuration."""
    _check_idle(session)
    provider = payload.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("Choose a provider.")
    model_id = _validate_model_id(payload.get("model"))
    if session.model_registry.find(provider, model_id) is None:
        raise ValueError(f"Model {provider}/{model_id} is not configured.")
    _project_conflict(session, provider, model_id)
    if not is_current():
        raise ValueError("Session changed; reopen Models. Nothing was saved.")
    await _sync_model(session, provider, model_id)
    return {"ok": True, "provider": provider, "model": model_id}


async def _delete(session: Any, payload: dict[str, Any], *, is_current: Callable[[], bool]) -> dict[str, Any]:
    _check_idle(session)
    provider = payload.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        raise ValueError("Choose a provider.")
    model_id = _validate_model_id(payload.get("model"))
    current = session.model
    if current and current.provider == provider and current.id == model_id:
        raise ValueError("Cannot delete the model in use. Switch to another model first.")
    settings = session.settings_manager
    if settings.get_default_provider() == provider and settings.get_default_model() == model_id:
        raise ValueError("Cannot delete the default model. Choose another default first.")
    if not is_current():
        raise ValueError("Session changed; reopen Models. Nothing was deleted.")
    session.model_registry.delete_model(provider, model_id)
    return {"ok": True, "provider": provider, "model": model_id}


async def _discover(session: Any, payload: dict[str, Any]) -> dict[str, Any]:
    provider = payload.get("provider")
    if provider not in {"ollama", "llama.cpp", "strata"}:
        raise ValueError("Fetching models is only available for local providers.")
    url = _validate_url(payload.get("url"))
    from one.core.local_provider_setup import _discover as discover

    return {"ok": True, "provider": provider, "url": url, "models": await discover(provider, url)}


async def models_registry_operation(
    session: Any,
    operation: str,
    payload: dict[str, Any] | None = None,
    *,
    is_current: Callable[[], bool] = lambda: True,
) -> dict[str, Any]:
    """Run a Models-screen operation, returning ``{"ok": False, "error": ...}``."""
    payload = payload or {}
    try:
        if operation == "models_entries":
            return _entries(session)
        if operation == "models_save":
            return await _save(session, payload, is_current=is_current)
        if operation == "models_delete":
            return await _delete(session, payload, is_current=is_current)
        if operation == "models_default":
            return await _set_default(session, payload, is_current=is_current)
        if operation == "models_discover":
            return await _discover(session, payload)
        raise ValueError("Unknown model operation.")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    except RuntimeError as exc:
        return {"ok": False, "error": str(exc)}


__all__ = ["models_registry_operation"]
