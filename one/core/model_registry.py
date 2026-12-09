# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from one.config import get_models_path
from one.core.auth_storage import AuthStorage
from one.core.model_catalog import ModelCatalog
from one.core.persistence import atomic_write_text, ensure_private_dir, ensure_private_file, load_json_text_safe
from one.core.run_pricing import PriceSnapshot
from one.core.types import ModelInfo


def _strict_bool(value: Any) -> bool:
    """Strictly coerce *value* to bool — no string coercion.

    Native ``bool`` is returned as-is.  ``int`` 1 → True, 0 → False.
    ``None`` → False.  Every other type (including any non-empty string
    such as ``"false"`` or ``"true"``) → False.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    if value is None:
        return False
    # Everything else (str, list, object, etc.) → False
    return False


def _positive_limit(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 10_000_000 else None


def _sampling_defaults(
    provider: str, model_id: str, entry: dict[str, Any], errors: list[dict[str, Any]]
) -> dict[str, Any]:
    """Parse optional sampling defaults/capability from a models.json entry.

    A malformed value is reported and dropped instead of failing the whole
    registry: one bad model entry must not make every other model unusable.
    """
    from one.core.sampling import normalize_supported_parameters, optional_top_k, optional_top_p
    from one.core.temperature import normalize_temperature

    out: dict[str, Any] = {}
    if "defaultTemperature" in entry:
        try:
            out["default_temperature"] = normalize_temperature(entry["defaultTemperature"])
        except ValueError as error:
            errors.append({"scope": "models", "error": ValueError(
                f"Invalid defaultTemperature for {provider}/{model_id}: {error}"
            )})
    if "defaultTopP" in entry:
        try:
            out["default_top_p"] = optional_top_p(entry["defaultTopP"])
        except ValueError as error:
            errors.append({"scope": "models", "error": ValueError(
                f"Invalid defaultTopP for {provider}/{model_id}: {error}"
            )})
    if "defaultTopK" in entry:
        try:
            out["default_top_k"] = optional_top_k(entry["defaultTopK"])
        except ValueError as error:
            errors.append({"scope": "models", "error": ValueError(
                f"Invalid defaultTopK for {provider}/{model_id}: {error}"
            )})
    if "supportedParameters" in entry:
        try:
            out["supported_parameters"] = normalize_supported_parameters(entry["supportedParameters"])
        except ValueError as error:
            errors.append({"scope": "models", "error": ValueError(
                f"Invalid supportedParameters for {provider}/{model_id}: {error}"
            )})
    return out

BUILTIN_MODELS: list[ModelInfo] = [
    ModelInfo("openai", "gpt-4.1", reasoning=True, context_window=1_000_000, input_image=True),
    ModelInfo("openai", "gpt-4o", reasoning=True, context_window=128_000, input_image=True),
    ModelInfo("anthropic", "claude-3-7-sonnet-latest", reasoning=True, context_window=200_000, input_image=True),
    ModelInfo("anthropic", "claude-3-5-haiku-latest", reasoning=True, context_window=200_000),
    ModelInfo("gemini", "gemini-2.5-pro", reasoning=True, context_window=1_000_000, input_image=True),
    ModelInfo("gemini", "gemini-2.5-flash", reasoning=True, context_window=1_000_000, input_image=True),
    ModelInfo("openrouter", "openai/gpt-4.1", reasoning=True, context_window=1_000_000, input_image=True),
    ModelInfo("ollama-cloud", "glm-5:cloud", reasoning=True, context_window=128_000),
    ModelInfo(
        "ollama-cloud",
        "glm-5.3-flash:cloud",
        reasoning=True,
        context_window=1_000_000,
        input_image=True,
    ),
    ModelInfo(
        "llama.cpp",
        "local",
        reasoning=False,
        context_window=32_768,
        # No hardcoded base URL: default to the provider registry, which reads
        # LLAMA_CPP_BASE_URL / --llama-cpp-url. A models.json `url` still wins.
        base_url=None,
        tool_parser=[{"type": "raw-function-call"}, {"type": "json"}],
    ),
    ModelInfo(
        "ollama",
        "local",
        reasoning=False,
        context_window=32_768,
        # No hardcoded base URL: default to the provider registry, which reads
        # OLLAMA_BASE_URL / --ollama-url. A models.json `url` still wins.
        base_url=None,
        tool_parser=[{"type": "raw-function-call"}, {"type": "json"}],
    ),
    ModelInfo(
        "strata",
        "strata",
        # Strata reasoning arrives through chat_template_kwargs; the served
        # context is read live from /props, so nothing is hardcoded here.
        reasoning=True,
        context_window=None,
        # No hardcoded base URL: default to the provider registry, which reads
        # STRATA_BASE_URL / --strata-url. A models.json `url` still wins.
        base_url=None,
        tool_parser=[{"type": "raw-function-call"}, {"type": "json"}],
    ),
    ModelInfo("xai", "grok-4", reasoning=True, context_window=256_000),
    ModelInfo("deepseek", "deepseek-chat", reasoning=False, context_window=128_000),
    ModelInfo("deepseek", "deepseek-reasoner", reasoning=True, context_window=128_000),
    ModelInfo("mistral", "mistral-large-latest", reasoning=True, context_window=128_000),
    ModelInfo("groq", "llama-3.3-70b-versatile", reasoning=False, context_window=128_000),
    # ChatGPT/Codex subscription backend (Responses API); the real slug list
    # is fetched live from /models after login. Known vision models as of 2026-10;
    # catalog volatile — windows unpublished for Codex backend, gauge falls back.
    # These slugs support image input via the Responses API (input_image
    # content parts); built-in vision capability is preserved by
    # register_models when a persisted entry tries to downgrade it.
    ModelInfo("chatgpt", "gpt-5.6-sol", reasoning=True, context_window=None, input_image=True),
    ModelInfo("chatgpt", "gpt-5.6-terra", reasoning=True, context_window=None, input_image=True),
    ModelInfo("chatgpt", "gpt-5.6-luna", reasoning=True, context_window=None, input_image=True),
    ModelInfo("chatgpt", "gpt-6.1-sol", reasoning=True, context_window=None, input_image=True),
    ModelInfo("chatgpt", "gpt-6-luna", reasoning=True, context_window=None, input_image=True),
    # GPT-6.2 exposes a real ~1.05M context window (models.dev reports
    # 1_050_000); unlike earlier Codex slugs we advertise it so the gauge
    # and context budget do not fall back to "unknown".
    ModelInfo("chatgpt", "gpt-6.2-sol", reasoning=True, context_window=1_050_000, input_image=True),
    ModelInfo("chatgpt", "gpt-6.2-astra", reasoning=True, context_window=1_050_000, input_image=True),
]

NO_AUTH_PROVIDERS: set[str] = {"llama.cpp", "ollama"}
# Providers that work without an API key but send a bearer token when one is
# configured (runtime, stored auth.json, or STRATA_API_KEY).  Keeping these
# separate from NO_AUTH_PROVIDERS preserves local usability without discarding
# an explicitly supplied key.
OPTIONAL_AUTH_PROVIDERS: set[str] = {"strata"}


def _is_placeholder_key(key: str | None) -> bool:
    """True when a key is missing or is a template placeholder (e.g. from /login defaults).

    Placeholder keys must not count as "configured auth", otherwise providers
    like openai become "available" and get selected before working local models.
    """
    if not key:
        return True
    low = key.strip().lower()
    if (
        low.startswith("your_")
        or low in {"changeme", "sk-xxx", "none", "null", "placeholder", "enter", "insert", "xxx"}
        or ("your" in low and "here" in low)
        or (low.startswith("<") and low.endswith(">"))
    ):
        return True
    return False


class ModelRegistry:
    def __init__(self, auth_storage: AuthStorage, models_path: str | None = None, *, read_only: bool = False) -> None:
        self._auth = auth_storage
        self._models: list[ModelInfo] = []
        self._models_path = Path(models_path or get_models_path())
        self.catalog = ModelCatalog(self._models_path.parent)
        self._errors: list[dict[str, Any]] = []
        # Guard: refuse to overwrite a known-malformed models.json.
        self._models_path_is_locked: bool = False
        # Builtin/registered IDs disabled through models.json tombstones.  They
        # stay out of ``_models`` so every consumer sees the same projection.
        self._suppressed: set[tuple[str, str]] = set()
        self._load_persisted(read_only=read_only)

    def _load_persisted(self, *, read_only: bool = False) -> None:
        """Rebuild ``_models`` from builtins + models.json, minus tombstones."""
        out: list[ModelInfo] = [ModelInfo(**vars(model)) for model in BUILTIN_MODELS]
        suppressed: set[tuple[str, str]] = set()
        locked = False
        p = self._models_path
        if p.exists():
            data, err = load_json_text_safe(p)
            if err is not None:
                self._errors.append({"scope": "models", "error": err})
                locked = True
            elif isinstance(data, dict):
                providers = data.get("providers", {})
                if not isinstance(providers, dict):
                    self._errors.append(
                        {"scope": "models", "error": ValueError("models.json providers is not a dict")}
                    )
                else:
                    for provider, models in providers.items():
                        if not isinstance(models, list):
                            self._errors.append(
                                {
                                    "scope": "models",
                                    "error": ValueError(
                                        f"models.json providers.{provider} is not a list"
                                    ),
                                }
                            )
                            continue
                        for model in models:
                            if isinstance(model, dict) and model.get("id"):
                                if model.get("disabled") is True:
                                    suppressed.add((provider, str(model["id"])))
                                    continue
                                out.append(
                                ModelInfo(
                                    provider=provider,
                                    id=model["id"],
                                    pricing=self._load_pricing(provider, model["id"], model),
                                    reasoning=model.get("reasoning", True),
                                    context_window=_positive_limit(model.get("contextWindow")),
                                    base_url=model.get("url") or model.get("baseUrl"),
                                    tool_parser=model.get("toolParser"),
                                    input_image=_strict_bool(model.get("inputImage") or model.get("input_image")),
                                    input_limit=_positive_limit(model.get("inputLimit")),
                                    output_limit=_positive_limit(model.get("outputLimit")),
                                    effective_input_budget=_positive_limit(model.get("effectiveInputBudget")),
                                    max_context_window=_positive_limit(model.get("maxContextWindow")),
                                    server_context_window=_positive_limit(model.get("serverContextWindow")),
                                    metadata_source="models.json",
                                    manual_fields=frozenset(
                                        attr for key, attr in {
                                            "contextWindow": "context_window", "inputLimit": "input_limit",
                                            "outputLimit": "output_limit", "effectiveInputBudget": "effective_input_budget",
                                            "maxContextWindow": "max_context_window", "serverContextWindow": "server_context_window",
                                            "defaultContextWindow": "default_context_window", "defaultInputBudget": "default_input_budget",
                                        }.items() if _positive_limit(model.get(key))
                                    ),
                                    default_context_window=_positive_limit(model.get("defaultContextWindow")),
                                    default_input_budget=_positive_limit(model.get("defaultInputBudget")),
                                    **_sampling_defaults(provider, str(model["id"]), model, self._errors),
                                )
                                )
            else:
                # Valid JSON but not a dict.
                self._errors.append(
                    {"scope": "models", "error": ValueError("models state is not a JSON object")}
                )
                locked = True
            # Tighten existing file/dir on POSIX.
            if not read_only:
                ensure_private_dir(p.parent)
                ensure_private_file(p, 0o600)
        self._models_path_is_locked = locked
        self._suppressed = suppressed
        self._models = self._dedupe_models(
            [model for model in out if (model.provider, model.id) not in suppressed]
        )

    def reload_persisted(self) -> None:
        """Reload models.json into memory without losing catalog or auth."""
        self._load_persisted()

    def drain_errors(self) -> list[dict[str, Any]]:
        out = self._errors[:]
        self._errors = []
        return out

    def _load_pricing(self, provider: str, model: str, entry: dict[str, Any]) -> PriceSnapshot | None:
        if "pricing" not in entry:
            return None
        try:
            return PriceSnapshot.from_config(provider, model, entry["pricing"])
        except (ValueError, TypeError) as error:
            self._errors.append({"scope": "models", "error": ValueError(
                f"Invalid pricing for {provider}/{model}: {error}"
            )})
            return None

    def get_price_snapshot(self, model: ModelInfo) -> PriceSnapshot | None:
        """Exact registered identity/endpoint only; no catalogue or alias fallback.

        The immutable result is captured at reservation so later registry
        changes cannot reprice an in-flight request.
        """
        registered = self.find(model.provider, model.id)
        if registered is None or registered.base_url != model.base_url:
            return None
        price = registered.pricing
        if price is None or (price.provider, price.model) != (model.provider, model.id):
            return None
        return price

    @staticmethod
    def _dedupe_models(models: list[ModelInfo]) -> list[ModelInfo]:
        out: list[ModelInfo] = []
        index_by_key: dict[tuple[str, str], int] = {}
        for m in models:
            key = (m.provider, m.id)
            idx = index_by_key.get(key)
            if idx is None:
                index_by_key[key] = len(out)
                out.append(m)
            else:
                # Later definitions (e.g. models.json) override builtin entries,
                # BUT known built-in capabilities win over stale persisted false.
                builtin = next(
                    (b for b in BUILTIN_MODELS if b.provider == m.provider and b.id == m.id),
                    None,
                )
                if builtin and (
                    (builtin.input_image and not m.input_image)
                    or (builtin.provider == "chatgpt" and builtin.reasoning and not m.reasoning)
                ):
                    out[idx] = ModelInfo(
                        provider=m.provider,
                        id=m.id,
                        reasoning=builtin.reasoning or m.reasoning,
                        context_window=m.context_window,
                        base_url=m.base_url,
                        tool_parser=m.tool_parser,
                        input_image=True,  # preserve builtin vision
                        input_limit=m.input_limit,
                        output_limit=m.output_limit,
                        effective_input_budget=m.effective_input_budget,
                        max_context_window=m.max_context_window,
                        server_context_window=m.server_context_window,
                        metadata_source=m.metadata_source,
                        metadata_updated_at=m.metadata_updated_at,
                        manual_fields=m.manual_fields,
                        catalog_fields=m.catalog_fields,
                        catalog_baseline=m.catalog_baseline,
                        catalog_values=m.catalog_values,
                        endpoint_fields=m.endpoint_fields,
                        server_output_limit=m.server_output_limit,
                        pricing=m.pricing,
                        default_temperature=m.default_temperature,
                        default_top_p=m.default_top_p,
                        default_top_k=m.default_top_k,
                        supported_parameters=m.supported_parameters,
                    )
                else:
                    out[idx] = m
        return out

    def all(self) -> list[ModelInfo]:
        return [self.catalog.apply(ModelInfo(**vars(model))) for model in self._models]

    def providers(self) -> list[str]:
        return sorted({m.provider for m in self._models})

    def models_for_provider(self, provider: str) -> list[ModelInfo]:
        return [self.catalog.apply(ModelInfo(**vars(m))) for m in self._models if m.provider == provider]

    def find(self, provider: str, model_id: str) -> ModelInfo | None:
        for m in self._models:
            if m.provider == provider and m.id == model_id:
                return self.catalog.apply(ModelInfo(**vars(m)))
        return None

    def resolve(self, provider: str, model_id: str, *, allow_dynamic: bool = False) -> ModelInfo | None:
        found = self.find(provider, model_id)
        if found:
            return found
        if allow_dynamic and provider.strip() and model_id.strip():
            return ModelInfo(
                provider=provider,
                id=model_id,
                reasoning=True,
                context_window=None,
                base_url=None,
                tool_parser=None,
                input_image=False,  # conservative: unknown models default to unsupported
            )
        return None

    # --- Auth predicate (shared by has_configured_auth and get_provider_auth_status) ---

    @staticmethod
    def _has_usable_auth(auth: AuthStorage, provider: str) -> bool:
        """Return True when the provider has usable auth: a real API key or a
        structurally valid OAuth record.  Environment keys count; they cannot
        be removed by logout (they are runtime-supplied, not one-managed).

        An OAuth record is "usable" when it is a dict with type==oauth and a
        non-empty access token.
        """
        if provider in NO_AUTH_PROVIDERS:
            return True
        if provider in OPTIONAL_AUTH_PROVIDERS:
            # Usable with or without a key; an explicit key is still preferred
            # wherever a key is actually consulted.
            return True
        # OAuth record takes precedence — a valid record means configured.
        record = auth.get_oauth_record(provider)
        if record and isinstance(record, dict):
            if record.get("type") == "oauth":
                acc = record.get("access")
                if isinstance(acc, str) and acc.strip():
                    return True
        # Fallback to API key (runtime > stored > env); must not be a placeholder.
        if not _is_placeholder_key(auth.get_api_key(provider)):
            return True
        return False

    def has_configured_auth(self, model: ModelInfo) -> bool:
        """Delegate to the shared predicate — NO_AUTH is handled inside."""
        return self._has_usable_auth(self._auth, model.provider)

    def get_available(self) -> list[ModelInfo]:
        return [self.catalog.apply(ModelInfo(**vars(m))) for m in self._models if self.has_configured_auth(m)]

    def select_default(self, default_provider: str | None, default_model: str | None) -> ModelInfo | None:
        """Pick the model to use when none was requested explicitly.

        Prefer an exact provider+model match, then the default provider's first
        registered model, then the first available model. Never silently jumps
        to a different provider just because the default model id is stale.
        """
        # Local servers expose user-selected IDs absent from the registry.
        # Reuse explicit resolution without changing cloud fallback behavior.
        dynamic_default = default_provider in NO_AUTH_PROVIDERS or default_provider in OPTIONAL_AUTH_PROVIDERS
        if dynamic_default and default_model and default_model.strip():
            return self.resolve(default_provider, default_model, allow_dynamic=True)
        avail = self.get_available()
        if not avail:
            allm = self.all()
            return allm[0] if allm else None
        if default_provider and default_model:
            found = next((m for m in avail if m.provider == default_provider and m.id == default_model), None)
            if found:
                return found
        if default_provider:
            found = next((m for m in avail if m.provider == default_provider), None)
            if found:
                return found
        return avail[0]

    def get_api_key_and_headers(self, model: ModelInfo) -> dict[str, Any]:
        if model.provider in NO_AUTH_PROVIDERS:
            return {"ok": True, "apiKey": "", "headers": {}}
        key = self._auth.get_api_key(model.provider)
        if model.provider in OPTIONAL_AUTH_PROVIDERS and (not key or _is_placeholder_key(key)):
            # No key configured: the local server answers unauthenticated.
            return {"ok": True, "apiKey": "", "headers": {}}
        headers: dict[str, Any] = {}
        if not key or _is_placeholder_key(key):
            # Fall back to a subscription-OAuth access token when present
            # (Phase 18); ChatGPT additionally needs the account id header.
            record = self._auth.get_oauth_record(model.provider)
            if record and record.get("access"):
                key = str(record["access"])
                if record.get("accountId"):
                    headers["ChatGPT-Account-Id"] = str(record["accountId"])
        if not key or _is_placeholder_key(key):
            env_var = self._auth.env_var_for_provider(model.provider)
            hint = f" (set {env_var} or use /login)" if env_var else " (use /login)"
            return {"ok": False, "error": f"No API key found for {model.provider}{hint}"}
        return {"ok": True, "apiKey": key, "headers": headers}

    async def ensure_oauth_fresh(self, provider: str) -> None:
        """Refresh the provider's subscription OAuth token when near expiry.

        No-op for providers without an OAuth flow or without a stored record.
        Raises ``OAuthError`` when the refresh fails.
        """
        from one.core.oauth import ensure_fresh_token, is_oauth_provider

        if not is_oauth_provider(provider):
            return
        if not self._auth.get_oauth_record(provider):
            return
        await ensure_fresh_token(self._auth, provider)

    def set_oauth_record(self, provider: str, record: dict[str, Any]) -> None:
        """Store/replace the provider's OAuth record (delegates to auth storage).

        HOTFIX-4: ``provider_login.run_oauth_login`` receives only the registry
        (sessions do not expose auth storage), so the write path must be
        delegated here just like the reads above.
        """
        self._auth.set_oauth_record(provider, record)

    @staticmethod
    def _normalize_entries(model_ids: list[str | dict[str, Any]]) -> list[tuple[str, int | None]]:
        """Accept plain ids or {"id", "contextWindow"} dicts → (id, window) pairs."""
        out: list[tuple[str, int | None]] = []
        for entry in model_ids:
            if isinstance(entry, dict) and entry.get("id"):
                window = entry.get("contextWindow")
                out.append((entry["id"], window if isinstance(window, int) and not isinstance(window, bool) and window > 0 else None))
            elif isinstance(entry, str):
                out.append((entry, None))
        return out

    def register_models(self, provider: str, model_ids: list[str | dict[str, Any]]) -> int:
        """Register fetched models in memory (dedupe); returns how many were added.

        Entries may be plain ids or dictionaries with endpoint capacity facts.
        Refresh endpoint facts without overwriting explicit manual fields.

        When a fetched model id matches a builtin that declares
        ``input_image=True``, the builtin capability is preserved.
        """
        added = 0
        for entry in model_ids:
            raw = entry if isinstance(entry, dict) else {"id": entry}
            mid = raw.get("id")
            if not isinstance(mid, str) or not mid:
                continue
            fields = {
                "context_window": _positive_limit(raw.get("contextWindow")),
                "input_limit": _positive_limit(raw.get("inputLimit")),
                "output_limit": _positive_limit(raw.get("outputLimit")),
                "max_context_window": _positive_limit(raw.get("maxContextWindow")),
                "default_context_window": _positive_limit(raw.get("defaultContextWindow")),
                "default_input_budget": _positive_limit(raw.get("defaultInputBudget")),
                "server_context_window": _positive_limit(raw.get("serverContextWindow")),
            }
            existing = next((item for item in self._models if item.provider == provider and item.id == mid), None)
            if existing is not None:
                endpoint = set(existing.endpoint_fields)
                for name, value in fields.items():
                    if value and name not in existing.manual_fields:
                        setattr(existing, name, value)
                        endpoint.add(name)
                existing.endpoint_fields = frozenset(endpoint)
                if endpoint and not existing.manual_fields and existing.metadata_source != "models.json":
                    existing.metadata_source = "provider endpoint"
                # Preserve builtin vision capability when the id matches.
                builtin = next(
                    (b for b in BUILTIN_MODELS if b.provider == provider and b.id == mid),
                    None,
                )
                if builtin and builtin.input_image and not existing.input_image:
                    existing.input_image = True
                continue
            # Check if this is a known vision model from builtins with the same id.
            builtin = next(
                (b for b in BUILTIN_MODELS if b.provider == provider and b.id == mid),
                None,
            )
            has_vision = builtin.input_image if builtin else False
            self._models.append(
                ModelInfo(
                    provider=provider,
                    id=mid,
                    reasoning=True,
                    context_window=fields["context_window"],
                    base_url=None,
                    tool_parser=None,
                    input_image=has_vision,
                    input_limit=fields["input_limit"],
                    output_limit=fields["output_limit"],
                    max_context_window=fields["max_context_window"],
                    default_context_window=fields["default_context_window"],
                    default_input_budget=fields["default_input_budget"],
                    server_context_window=fields["server_context_window"],
                    endpoint_fields=frozenset(name for name, value in fields.items() if value),
                    metadata_source="provider endpoint" if any(fields.values()) else None,
                )
            )
            added += 1
        return added

    def persist_models(self, provider: str, model_ids: list[str | dict[str, Any]]) -> None:
        """Merge fetched models into models.json (providers.<provider>).

        Entries may be plain ids or ``{"id", "contextWindow"}`` dicts. Existing
        entries keep their fields; only missing ids are added with defaults.
        Discovered capacity facts are not persisted as manual configuration.

        When a model is known to support ``input_image`` (via builtins or
        previously persisted), the stored entry keeps ``"inputImage": true``.

        Raises RuntimeError if the existing models.json is known to be malformed.
        """
        # If we already know the file is corrupt, refuse to overwrite it.
        if self._models_path_is_locked:
            raise RuntimeError(
                "models.json is malformed or not a JSON object; "
                "repair it before the agent can persist models"
            )
        data: dict[str, Any] = {}
        if self._models_path.exists():
            loaded_data, err = load_json_text_safe(self._models_path)
            if err is not None:
                # First time encountering the error during persist (lazy check).
                self._errors.append({"scope": "models", "error": err})
                self._models_path_is_locked = True
                raise RuntimeError(
                    "models.json is malformed or not a JSON object; "
                    "repair it before the agent can persist models"
                )
            if isinstance(loaded_data, dict):
                data = loaded_data
            else:
                self._errors.append(
                    {"scope": "models", "error": ValueError("models state is not a JSON object")}
                )
                self._models_path_is_locked = True
                raise RuntimeError(
                    "models.json is malformed or not a JSON object; "
                    "repair it before the agent can persist models"
                )
        providers = data.setdefault("providers", {})
        existing: dict[str, dict[str, Any]] = {}
        for m in providers.get(provider, []) or []:
            if isinstance(m, dict) and m.get("id"):
                existing[m["id"]] = m
        for mid, _window in self._normalize_entries(model_ids):
            entry = existing.setdefault(mid, {"id": mid, "reasoning": True, "inputImage": False})
            # Preserve vision capability: if the in-memory model has input_image=True
            # (from builtins or prior login), mark it in the persisted entry.
            mem_model = self.find(provider, mid)
            if mem_model and mem_model.input_image:
                entry["inputImage"] = True
        providers[provider] = list(existing.values())
        atomic_write_text(self._models_path, json.dumps(data, indent=2) + "\n")
        # After a successful write the file is known-good again.
        self._models_path_is_locked = False

    def _load_models_document_for_write(self) -> dict[str, Any]:
        """Load models.json for a mutation, refusing to overwrite bad data."""
        if self._models_path_is_locked:
            raise RuntimeError(
                "models.json is malformed or not a JSON object; "
                "repair it before changing models"
            )
        data: dict[str, Any] = {}
        if self._models_path.exists():
            loaded_data, err = load_json_text_safe(self._models_path)
            if err is not None or not isinstance(loaded_data, dict):
                self._errors.append(
                    {"scope": "models", "error": err or ValueError("models state is not a JSON object")}
                )
                self._models_path_is_locked = True
                raise RuntimeError(
                    "models.json is malformed or not a JSON object; "
                    "repair it before changing models"
                )
            data = loaded_data
        providers = data.setdefault("providers", {})
        if not isinstance(providers, dict):
            self._models_path_is_locked = True
            raise RuntimeError("models.json providers is not an object; repair it before changing models")
        return data

    @staticmethod
    def _provider_entries(data: dict[str, Any], provider: str) -> list[dict[str, Any]]:
        providers = data["providers"]
        entries = providers.setdefault(provider, [])
        if not isinstance(entries, list) or any(
            not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not entry["id"].strip()
            for entry in entries
        ):
            raise RuntimeError(f"models.json providers.{provider} is malformed; repair it before changing models")
        return entries

    def upsert_model(self, provider: str, entry: dict[str, Any]) -> None:
        """Create or update a models.json entry, then reload in-memory state.

        Unknown keys in an existing entry are preserved.  ``disabled`` is always
        cleared because saving an entry means the model is enabled again.
        """
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider is required")
        model_id = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(model_id, str) or not model_id.strip() or model_id != model_id.strip():
            raise ValueError("model ID is required")
        data = self._load_models_document_for_write()
        entries = self._provider_entries(data, provider)
        matches = [item for item in entries if item["id"] == model_id]
        if len(matches) > 1:
            raise ValueError("Duplicate model IDs in configuration; repair it before saving.")
        target = matches[0] if matches else {"id": model_id}
        target.pop("disabled", None)
        if "url" in entry:
            if entry["url"] in (None, ""):
                target.pop("url", None)
                target.pop("baseUrl", None)
            else:
                target["url"] = entry["url"]
        if "contextWindow" in entry:
            window = _positive_limit(entry["contextWindow"])
            if window is None:
                target.pop("contextWindow", None)
            else:
                target["contextWindow"] = window
        if "reasoning" in entry:
            target["reasoning"] = bool(entry["reasoning"])
        if "inputImage" in entry:
            target["inputImage"] = bool(entry["inputImage"])
        # Sampling defaults/capability: absent key keeps the stored value, an
        # explicit null clears it.  Validate before writing so a bad value can
        # never reach models.json.
        from one.core.sampling import normalize_supported_parameters, optional_top_k, optional_top_p
        from one.core.temperature import normalize_temperature

        if "defaultTemperature" in entry:
            if entry["defaultTemperature"] is None:
                target.pop("defaultTemperature", None)
            else:
                target["defaultTemperature"] = normalize_temperature(entry["defaultTemperature"])
        if "defaultTopP" in entry:
            if entry["defaultTopP"] is None:
                target.pop("defaultTopP", None)
            else:
                target["defaultTopP"] = optional_top_p(entry["defaultTopP"])
        if "defaultTopK" in entry:
            if entry["defaultTopK"] is None:
                target.pop("defaultTopK", None)
            else:
                target["defaultTopK"] = optional_top_k(entry["defaultTopK"])
        if "supportedParameters" in entry:
            if entry["supportedParameters"] is None:
                target.pop("supportedParameters", None)
            else:
                target["supportedParameters"] = sorted(
                    normalize_supported_parameters(entry["supportedParameters"])
                )
        if not matches:
            entries.append(target)
        atomic_write_text(self._models_path, json.dumps(data, indent=2) + "\n")
        ensure_private_file(self._models_path, 0o600)
        self._models_path_is_locked = False
        self.reload_persisted()

    def delete_model(self, provider: str, model_id: str) -> None:
        """Remove a models.json entry or tombstone a builtin model."""
        if not isinstance(provider, str) or not provider.strip():
            raise ValueError("provider is required")
        if not isinstance(model_id, str) or not model_id.strip():
            raise ValueError("model ID is required")
        data = self._load_models_document_for_write()
        entries = self._provider_entries(data, provider)
        builtin = any(item.provider == provider and item.id == model_id for item in BUILTIN_MODELS)
        remaining = [item for item in entries if item["id"] != model_id]
        if builtin:
            remaining.append({"id": model_id, "disabled": True})
        elif len(remaining) == len(entries):
            raise ValueError(f"Model {provider}/{model_id} is not configured.")
        data["providers"][provider] = remaining
        atomic_write_text(self._models_path, json.dumps(data, indent=2) + "\n")
        ensure_private_file(self._models_path, 0o600)
        self._models_path_is_locked = False
        self.reload_persisted()

    def set_stored_api_key(self, provider: str, api_key: str) -> None:
        self._auth.set_stored_api_key(provider, api_key)

    def remove_stored_api_key(self, provider: str) -> None:
        self._auth.remove_stored_api_key(provider)

    def remove_provider_credentials(self, provider: str) -> None:
        """Delegate complete credential removal to auth storage (Phase 30.4)."""
        self._auth.remove_provider_credentials(provider)

    def requires_api_key(self, provider: str) -> bool:
        return provider not in NO_AUTH_PROVIDERS and provider not in OPTIONAL_AUTH_PROVIDERS

    def get_provider_auth_status(self, provider: str) -> dict[str, Any]:
        return {
            "provider": provider,
            "requiresApiKey": self.requires_api_key(provider),
            "configured": self._has_usable_auth(self._auth, provider),
            "envVar": self._auth.env_var_for_provider(provider),
        }

    def register_provider(self, _name: str, _config: dict[str, Any]) -> None:
        return

    @classmethod
    def create(cls, auth_storage: AuthStorage, models_path: str | None = None) -> ModelRegistry:
        return cls(auth_storage, models_path)
