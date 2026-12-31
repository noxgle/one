# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

from one.config import default_web_connect_user_agent, get_agent_dir
from one.core.persistence import atomic_write_text, ensure_private_dir, ensure_private_file, load_json_text_safe
from one.core.temperature import DEFAULT_TEMPERATURE, normalize_temperature

if TYPE_CHECKING:
    from one.core.run_context import RunLimits

DEFAULT_SETTINGS: dict[str, Any] = {
    "defaultProvider": None,
    "defaultModel": None,
    "defaultThinkingLevel": "medium",
    "context": {"policy": "endpoint-max"},
    "generation": {"maxOutputTokens": 16384, "defaultTopP": None, "defaultTopK": None},
    "defaultTemperature": DEFAULT_TEMPERATURE,
    "enabledModels": [],
    "favoriteModels": [],
    "compaction": {
        "enabled": True,
        "thresholdPercent": 80,
        "recentTokens": 8192,
        "minKeptMessages": 20,
        "summarizeWithModel": True,
        "maxSummaryInputTokens": 20000,
        "experimentalV2": True,
        "strategy": "auto",
        "cacheAware": True,
        "buffer": {"percent": 15, "minTokens": 16000},
        "summary": {"schema": "v2", "maxOutputTokens": 4000, "toolOutputs": "clipped", "clipChars": 2000, "retryOnInvalid": 1},
        "constraints": {"enabled": True, "maxTokens": 2000, "overflowPolicy": "archive"},
        "failure": {"mode": "keep_history", "latchAfter": 2},
        "send": {"minOutputTokens": "auto"},
        "fidelity": {"enabled": True, "maxMessages": 20, "maxTokens": 6000},
        "elideToolResults": True,
        "native": {"chatgpt": "auto", "anthropic": "off"},
        "rehydrate": {"enabled": False, "maxFiles": 5, "maxTokens": 12000},
        "precompute": {"enabled": False},
    },
    "toolOutputPruning": {
        "enabled": False,
        "recentTokens": 8192,
        "minResultTokens": 2048,
        "marker": "Stale tool output pruned from active context. Re-run the tool if details are required.",
    },
    # Explicit progress handoff and selective working context.  Both are off by
    # default: they change the provider request, not the stored session.
    "workingContext": {
        "enabled": False,
        "injectSummary": True,
        "selectRecentPairs": True,
        "recentToolPairs": 5,
        "summaryMaxChars": 1000,
        "echoSummaryInToolResult": False,
    },
    # T031: segmented evidence sidecar retention.  Only unpinned segments expire.
    "evidence": {
        "maxSegments": 32,
        "retentionDays": 30,
    },
    # A normal enabled retry mode has a finite, useful default.  An explicitly
    # configured zero remains meaningful: it disables generic retries.
    "retry": {"enabled": True, "mode": "on", "maxRetries": 3, "baseDelayMs": 1500, "maxDelayMs": 20000},
    "image": {"autoResize": True, "blockImages": False},
    "sessionDir": None,
    "theme": "hacker",
    "tui": {
        "infoPanel": "top",
        "manualBashMode": "strict",
        "toolResultPreviewLines": 100,
        "transcriptBufferLines": 500,
        "transcriptJournal": False,
    },
    "defaultMode": "tui",
    "quietStartup": False,
    "steeringMode": "interrupt",
    "followUpMode": "queue",
    "transport": "http",
    "thinkingBudgets": {},
    # Per-provider overrides. Provider profiles are open-ended by design, so
    # nested validation (and doctor discovery) must not assume a fixed map.
    "providerProfiles": {},
    "shellCommandPrefix": None,
    "tools": {"maxSteps": 100, "timeoutSec": 30, "maxParallelCalls": 4, "approval": False, "approvalTools": ["bash", "write", "edit", "plan", "apply_patch"]},
    # Independent autonomy axis: whether the agent may work without asking a
    # human question.  It is never derived from tools.approval at runtime; the
    # only derivation is the read-time compatibility rule below for settings
    # written before this key existed.
    "agent": {"autonomous": True},
    "bash": {"showOutput": False},
    "webConnect": {
        "timeoutSec": 15,
        "maxResponseBytes": 2_000_000,
        "maxOutputChars": 12_000,
        "maxRedirects": 5,
        "extractMainContent": True,
        "preserveLinks": True,
        "preserveCodeBlocks": True,
        # Derived from the package version so the advertised identity tracks
        # releases.  Never written into a user's settings file: the default is
        # applied at read time only.
        "userAgent": default_web_connect_user_agent(),
    },
    "subagents": {
        "enabled": True,
        "maxConcurrent": 2,
        "maxDepth": 3,
        # Retained for serialized/default compatibility; new configurations use
        # idleTimeoutSec and it takes precedence whenever explicitly supplied.
        "timeoutSec": 1800,
        "idleTimeoutSec": 1800,
        "maxDurationSec": 0,
    },
    "askUser": {"timeoutSec": 0},
    "parentInput": {"timeoutSec": 1800},
    "providers": {"timeoutSec": 300},
    "packages": [],
    "budget": {"maxTokens": 0, "maxTimeSec": 0},
}

THINKING_LEVELS = ("off", "on", "minimal", "low", "medium", "high", "xhigh")

# Favorite models are a UI convenience stored in the global settings layer.  A
# hard cap keeps the sidebar panel and the model picker bounded no matter what
# a hand-edited settings file contains.
FAVORITE_MODEL_LIMIT = 24

# Guard band for a single subagent timeout in seconds.  Values above the ceiling
# are treated as invalid (fallback default) because they are never a real
# operator intent, and a non-finite value such as JSON ``Infinity`` must never
# silently disarm a lifecycle watchdog.
SUBAGENT_TIMEOUT_CEILING_SEC = 86_400


def _bounded_subagent_timeout_seconds(raw: Any, *, default: int) -> int:
    """Coerce one raw timeout value to a safe non-negative int.

    Only a plain finite integer in ``[0, SUBAGENT_TIMEOUT_CEILING_SEC]`` (or a
    float with no fractional part, which JSON settings can produce) is honored.
    ``Infinity``/``NaN``, booleans and out-of-range values fall back to
    ``default`` so a malformed setting can never disable a lifecycle watchdog or
    turn into an effectively infinite deadline.
    """
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer():
            return default
        seconds = int(raw)
    elif isinstance(raw, int):
        seconds = raw
    else:
        try:
            seconds = int(raw)
        except (TypeError, ValueError):
            return default
    if seconds < 0 or seconds > SUBAGENT_TIMEOUT_CEILING_SEC:
        return default
    return seconds



def model_identity(provider: Any, model_id: Any) -> str | None:
    """Encode one pickable model as the stored ``provider/id`` string.

    Model IDs may themselves contain ``/``, so the provider is always the part
    before the first separator.  Returns ``None`` when either part is missing,
    so a caller never stores an identity that cannot be resolved again.
    """
    if not isinstance(provider, str) or not isinstance(model_id, str):
        return None
    provider = provider.strip()
    model_id = model_id.strip()
    if not provider or not model_id or "/" in provider:
        return None
    return f"{provider}/{model_id}"


def split_model_identity(value: Any) -> tuple[str, str] | None:
    """Decode a stored ``provider/id`` value, splitting on the first ``/`` only."""
    if not isinstance(value, str):
        return None
    provider, separator, model_id = value.partition("/")
    provider = provider.strip()
    model_id = model_id.strip()
    if not separator or not provider or not model_id or "/" in provider:
        return None
    return provider, model_id


def normalize_favorite_models(values: Any) -> list[str]:
    """Return the sorted, de-duplicated identities stored in a favorite list.

    Malformed values (a non-list, non-string items, a missing provider or id)
    are dropped instead of raising, so a settings layer written by another or a
    newer build cannot break the model picker or the sidebar.
    """
    if not isinstance(values, list):
        return []
    identities: set[str] = set()
    for item in values:
        parts = split_model_identity(item)
        if parts is None:
            continue
        identity = model_identity(*parts)
        if identity is not None:
            identities.add(identity)
    return sorted(identities)


def _deep_merge(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# --- Shared write-time validation surface (#137) -----------------------------
#
# A setting's rule belongs to the setting, not to the exact dotted key the user
# happened to type.  ``set_config_value()`` therefore validates the RESULTING
# subtree through the same getter/validator the runtime uses, so a parent write
# (`one config webConnect '{...}'`) cannot bypass a leaf guard, and
# ``validate_config_value()`` exposes the same rule to every caller (CLI, TUI,
# interactive, RPC, runtime host) instead of letting each mode re-derive it.
#
# Boundary: only settings with one authoritative validator/getter are listed.
# Open-ended groups (``providerProfiles``, ``mcpServers``, ``thinkingBudgets``,
# ``compaction`` sub-maps, ``tools.*``, ``tui.*``) are normalized to defaults by
# their getters at read time today; adding a write-time rule for them would be a
# behavior change beyond #137, so they stay unvalidated here on purpose.
#
# Totality rule: a validator on this surface may raise ``ValueError`` and nothing
# else.  ``math.isfinite()`` and ``float()`` raise ``OverflowError`` for an
# arbitrarily large int, and every caller of this surface (CLI, TUI, interactive,
# RPC, the runtime host and the Doctor) handles ``ValueError`` only, so a leaked
# ``OverflowError``/``TypeError`` would escape the rollback in
# ``set_config_value()`` or abort a whole Doctor check.
CONTEXT_POLICIES = ("endpoint-max", "provider-default")
ASK_USER_TIMEOUT_MIN_SEC = 0
PROVIDER_TIMEOUT_MIN_SEC = 10


def _is_finite_number(value: Any) -> bool:
    """``math.isfinite`` that never raises: an oversized int is not finite.

    ``math.isfinite(10**400)`` and ``float(10**400)`` both raise
    ``OverflowError``, so a plain range check is not total.  This is the one
    finite-number test the settings validators use.
    """
    try:
        return bool(math.isfinite(value))
    except (OverflowError, TypeError):
        return False


def _validate_web_connect_user_agent(value: Any) -> str:
    """The User-Agent rule, imported lazily from the tool that sends the header.

    Lazy on purpose: ``one.tools.web_connect`` pulls in httpx/BeautifulSoup, and
    settings loading must not depend on them.
    """
    from one.tools.web_connect import validate_web_connect_user_agent

    return validate_web_connect_user_agent(value)


def validate_web_connect_settings(raw: Any) -> dict[str, int | float | bool | str]:
    """Validate one ``webConnect`` subtree with the tool's own rules.

    Single rule source for the whole group: the settings getter, the write-time
    guard and the Doctor all call this, so a stored layer, a new write and the
    request that uses the limits cannot drift apart.  Defaults come from
    ``DEFAULT_SETTINGS`` so a partial subtree validates like the getter does.
    """
    if not isinstance(raw, dict):
        raise ValueError("webConnect settings must be an object")

    def positive_number(name: str) -> int | float:
        value = raw.get(name, DEFAULT_SETTINGS["webConnect"][name])
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"webConnect.{name} must be a positive finite number")
        if not _is_finite_number(value) or value <= 0:
            raise ValueError(f"webConnect.{name} must be a positive finite number")
        return value

    def positive_integer(name: str) -> int:
        value = raw.get(name, DEFAULT_SETTINGS["webConnect"][name])
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"webConnect.{name} must be a positive integer")
        return value

    def boolean(name: str) -> bool:
        value = raw.get(name, DEFAULT_SETTINGS["webConnect"][name])
        if not isinstance(value, bool):
            raise ValueError(f"webConnect.{name} must be a boolean")
        return value

    redirects = raw.get("maxRedirects", DEFAULT_SETTINGS["webConnect"]["maxRedirects"])
    if isinstance(redirects, bool) or not isinstance(redirects, int) or redirects < 0:
        raise ValueError("webConnect.maxRedirects must be a non-negative integer")
    return {
        "timeoutSec": positive_number("timeoutSec"),
        "maxResponseBytes": positive_integer("maxResponseBytes"),
        "maxOutputChars": positive_integer("maxOutputChars"),
        "maxRedirects": redirects,
        "extractMainContent": boolean("extractMainContent"),
        "preserveLinks": boolean("preserveLinks"),
        "preserveCodeBlocks": boolean("preserveCodeBlocks"),
        "userAgent": _validate_web_connect_user_agent(
            raw.get("userAgent", DEFAULT_SETTINGS["webConnect"]["userAgent"])
        ),
    }


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _validate_context_policy(value: Any) -> str:
    if not isinstance(value, str) or value not in CONTEXT_POLICIES:
        raise ValueError("context.policy must be 'endpoint-max' or 'provider-default'")
    return value


def _validate_max_output_tokens(value: Any) -> int:
    if not _is_positive_int(value):
        raise ValueError("generation.maxOutputTokens must be a positive integer")
    return value


def _validate_top_p(value: Any) -> float | None:
    """generation.defaultTopP through ``one/core/sampling.py``.

    The oversized-int guard lives here because ``normalize_top_p()`` calls
    ``float(value)``, which raises ``OverflowError`` for an arbitrarily large int,
    and this surface is ValueError-only.  Every other case keeps the sampling
    module's own message so the rule stays in ``one/core/sampling.py``.
    """
    from one.core.sampling import optional_top_p

    if isinstance(value, int) and not isinstance(value, bool) and not _is_finite_number(value):
        raise ValueError("generation.defaultTopP must be a finite number from 0.0 to 1.0")
    try:
        return optional_top_p(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"generation.defaultTopP: {exc}") from exc


def _validate_top_k(value: Any) -> int | None:
    from one.core.sampling import optional_top_k

    if isinstance(value, int) and not isinstance(value, bool) and not _is_finite_number(value):
        raise ValueError("generation.defaultTopK must be a finite whole number from 0 to 1000000")
    try:
        return optional_top_k(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError(f"generation.defaultTopK: {exc}") from exc


def _validate_ask_user_timeout(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < ASK_USER_TIMEOUT_MIN_SEC:
        raise ValueError(f"askUser.timeoutSec must be an integer >= {ASK_USER_TIMEOUT_MIN_SEC}")
    return value


def _validate_provider_timeout(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < PROVIDER_TIMEOUT_MIN_SEC:
        raise ValueError(f"providers.timeoutSec must be an integer >= {PROVIDER_TIMEOUT_MIN_SEC}")
    return value


def _read_config_path(settings: dict[str, Any], parts: list[str]) -> Any:
    cur: Any = settings
    for index, part in enumerate(parts):
        if not isinstance(cur, dict):
            raise ValueError(f"{'.'.join(parts[:index])} must be an object")
        cur = cur.get(part)
    return cur


def _validate_run_budget(value: Any) -> Any:
    """runBudget rule: ``RunLimits.from_config``, kept ValueError-only.

    ``PresetError`` subclasses ``ValueError``; ``TypeError``/``OverflowError`` are
    converted so every settings caller handles exactly one exception type.
    """
    from one.core.run_context import RunLimits

    try:
        return RunLimits.from_config(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(str(exc)) from exc


def _validate_presets(value: Any) -> Any:
    """presets rule: ``validate_preset_overrides``, kept ValueError-only."""
    from one.core.presets import validate_preset_overrides

    try:
        return validate_preset_overrides(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(str(exc)) from exc


def _validate_budget_number(name: str, value: Any) -> Any:
    """One legacy ``budget`` limit: a number ``int()`` can actually convert.

    ``budget`` is the pre-runBudget setting, and its getter converts with ``int()``.
    A stored ``1e999`` (JSON parses it to ``inf``) made that conversion raise
    ``OverflowError`` inside ``AgentSession._budget_exceeded()``, i.e. inside the model
    loop (#137 review P3).  The rule is exactly the getter's usability rule, so no
    config that used to work is refused: a float, ``null`` and an arbitrarily large
    integer stay accepted (Python converts them and a huge limit just means "no
    limit"), while a non-number, a bool and ``inf``/``-inf``/``nan`` are refused before
    anything is persisted.  Unknown ``budget`` keys stay unvalidated for the Doctor to
    report, exactly like unknown ``webConnect`` keys.
    """
    if value is None:
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"budget.{name} must be a finite number")
    try:
        int(value)
    except (OverflowError, ValueError) as exc:
        # ``int(inf)``/``int(nan)`` are the conversions the getter could never finish.
        raise ValueError(f"budget.{name} must be a finite number") from exc
    return value


def _validate_budget_settings(value: Any) -> Any:
    """budget rule: the object its getters read, kept ValueError-only."""
    if not isinstance(value, dict):
        raise ValueError("budget must be an object")
    for name in ("maxTokens", "maxTimeSec"):
        if name in value:
            _validate_budget_number(name, value[name])
    return value


# Leaf settings: one validator per dotted key.  The same function normalizes the
# value before it is persisted and re-checks the effective value after a write,
# so what ONE persists is exactly what ONE accepts.
_CONFIG_VALUE_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "context.policy": _validate_context_policy,
    "generation.maxOutputTokens": _validate_max_output_tokens,
    "generation.defaultTopP": _validate_top_p,
    "generation.defaultTopK": _validate_top_k,
    "webConnect.userAgent": _validate_web_connect_user_agent,
    "askUser.timeoutSec": _validate_ask_user_timeout,
    "providers.timeoutSec": _validate_provider_timeout,
}

# Group settings: one validator for the whole subtree, so a parent write hits the
# same rules as its leaf keys.  This is what makes `one config webConnect '{...}'`
# fail on the leaf that is actually unusable.
_CONFIG_GROUP_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "webConnect": validate_web_connect_settings,
    "runBudget": _validate_run_budget,
    "presets": _validate_presets,
    "budget": _validate_budget_settings,
}


def _normalize_web_connect_group(value: Any) -> Any:
    """Normalize only the ``webConnect`` keys a parent write actually supplies.

    ``validate_web_connect_settings()`` fills in every default; persisting its
    result would freeze derived defaults (notably the version-tracked
    ``userAgent``) into the user's file.  The validated subtree is therefore
    applied back onto the written subtree key by key, and unknown keys stay
    untouched for the Doctor to report.
    """
    if not isinstance(value, dict):
        return value
    validated = validate_web_connect_settings(value)
    normalized = dict(value)
    for name, item in validated.items():
        if name in value:
            normalized[name] = item
    return normalized


# Groups whose persisted form is the validated form, so a parent write and a leaf
# write persist the same bytes.  ``runBudget``/``presets`` validate but do not
# rewrite the written object.
_CONFIG_GROUP_NORMALIZERS: dict[str, Callable[[Any], Any]] = {
    "webConnect": _normalize_web_connect_group,
}

#: Settings whose runtime getters validate every raw layer before merging:
#: ``get_run_limits`` and ``get_preset_overrides``.  A write is accepted only when
#: those same layers hold valid values, because otherwise the write leaves its own
#: getter unusable (#137 review P2).  ``webConnect`` is deliberately absent:
#: ``get_web_connect_settings`` validates the merged view, so a value there that is
#: shadowed by another layer is a Doctor concern, not a reason to block every
#: unrelated write in the group.  ``budget`` is absent for the same reason:
#: ``get_budget_settings`` reads the merged settings only.
_PER_LAYER_VALIDATED_SETTINGS: frozenset[str] = frozenset({"runBudget", "presets"})


def _validate_effective_setting(settings: dict[str, Any], dotted: str) -> Any:
    """Run one setting's rule against the settings the runtime getters read."""
    group_validator = _CONFIG_GROUP_VALIDATORS.get(dotted)
    if group_validator is not None:
        return group_validator(settings.get(dotted, {}))
    return _CONFIG_VALUE_VALIDATORS[dotted](_read_config_path(settings, dotted.split(".")))


def _config_validated_keys_intersecting(parts: list[str]) -> list[str]:
    """Validated settings a write to ``parts`` can change, most specific first.

    A leaf write intersects its own setting and every group above it; a group
    write intersects the group and every validated leaf below it.  The order is
    part of the message contract: the setting the user named is reported before
    an ancestor group, and a group before the leaves below it.
    """
    typed = ".".join(parts)
    matched: list[str] = []
    for dotted in list(_CONFIG_GROUP_VALIDATORS) + list(_CONFIG_VALUE_VALIDATORS):
        validated = dotted.split(".")
        if validated[: len(parts)] == parts or parts[: len(validated)] == validated:
            matched.append(dotted)
    matched.sort(key=lambda dotted: (0 if dotted == typed or dotted.startswith(typed + ".") else 1, dotted))
    return matched


def _config_default_is_text(key: str) -> bool:
    """True when the default for ``key`` is a string, i.e. bare text is a value.

    This is what separates ``one config theme dark`` (a plain string is the value)
    from ``one config webConnect.maxRedirects dark`` (the value must be JSON).
    """
    try:
        return isinstance(_read_config_path(DEFAULT_SETTINGS, key.split(".")), str)
    except ValueError:
        return False


def parse_config_value_text(settings: Any, key: str, raw: str) -> Any:
    """Parse one raw ``/config`` value token the same way in every mode.

    The CLI, the legacy TUI ``/config`` handler and the interactive ``/config``
    handler each had their own ``json.loads`` with a bare ``except: pass``, so the
    same text could persist as a string in one mode and be rejected in another.
    JSON is tried first, so ``theme '"dark"'``, numbers, booleans and objects keep
    working.  Text that is not JSON stays a plain string only for a key whose
    default is a string (``theme dark``, ``context.policy provider-default``);
    otherwise it raises ``ValueError`` naming the key once.  A settings object
    without the shared validator (a duck-typed test double) keeps the old
    behavior.
    """
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    validator = getattr(settings, "validate_config_value", None)
    if validator is None:
        return raw
    try:
        return validator(key, raw)
    except ValueError as exc:
        if _config_default_is_text(key):
            raise ValueError(str(exc)) from exc
        raise ValueError(f"{key} requires a JSON value (number, boolean, string or object)") from exc


class SettingsManager:
    def __init__(self, cwd: str, agent_dir: str, in_memory: bool = False, initial: dict[str, Any] | None = None) -> None:
        self._cwd = cwd
        self._agent_dir = agent_dir
        # Intentionally uses the *injected* agent_dir (may be custom/TEST)
        # rather than consulting ``get_agent_dir()`` — preserves test isolation
        # and allows CLI --agent-dir to control global settings path.
        self._global_path = Path(agent_dir) / "settings.json" if not in_memory else None
        self._project_path = Path(cwd) / ".one" / "settings.json" if not in_memory else None
        self._errors: list[dict[str, Any]] = []
        self._in_memory = in_memory
        self._initial = deepcopy(initial or {}) if in_memory else None
        # When this manager loaded its settings layers. A settings file changed
        # by another process (e.g. `one config`) is not picked up by an already
        # loaded manager, so this timestamp documents when the effective values
        # were read (T092 reload contract).
        self._loaded_at = time.time()
        self._loaded_global_mtime: float | None = None
        if self._global_path is not None:
            try:
                self._loaded_global_mtime = self._global_path.stat().st_mtime
            except OSError:
                self._loaded_global_mtime = None
        # True when a caller (typically a runtime override) explicitly set the
        # key after construction.  A real manager still treats its global file
        # layer as the raw source.
        self._agent_autonomous_override: bool | None = None
        # Guard: refuse to overwrite a known-malformed global settings file.
        self._global_is_locked: bool = False
        # Project settings use the same protection when they are the selected
        # persistence scope.
        self._project_is_locked: bool = False
        if in_memory:
            self._global = _deep_merge(DEFAULT_SETTINGS, initial or {})
            self._project = {}
        else:
            self._global, self._global_is_locked = self._load_global(self._global_path)
            self._project, self._project_is_locked = self._load_project(self._project_path)

    @classmethod
    def read_only(cls, cwd: str, agent_dir: str) -> SettingsManager:
        """Load both layers without permission changes or persistent writes.

        Errors have the same scope and shape as normal loading. Subsequent
        mutations affect only this in-memory instance.
        """
        manager = cls(cwd, agent_dir, in_memory=True)
        # Use the normal two-layer getter semantics while keeping save paths
        # unset. In-memory initial settings have different alias precedence.
        manager._in_memory = False
        manager._initial = None
        manager._global, manager._global_is_locked = manager._load_layer(
            Path(agent_dir) / "settings.json", "global"
        )
        manager._project, manager._project_is_locked = manager._load_layer(
            Path(cwd) / ".one" / "settings.json", "project"
        )
        return manager

    def _load_global(self, path: Path | None) -> tuple[dict[str, Any], bool]:
        """Load global settings and return (parsed, is_locked).

        ``is_locked`` is True when the file is malformed or non-dict, so
        that subsequent saves are refused.  Tightens file/dir to 0600/0700
        on POSIX for ALL branches (valid, malformed, non-dict).
        """
        if not path or not path.exists():
            return {}, False
        data, err = load_json_text_safe(path)
        # Always tighten existing global file/dir on POSIX.
        try:
            ensure_private_dir(path.parent)
            ensure_private_file(path, 0o600)
        except Exception:
            pass
        if err is not None:
            self._errors.append({"scope": "global", "error": err})
            return {}, True
        if isinstance(data, dict):
            return data, False
        # Valid JSON but not a dict — record and lock.
        self._errors.append(
            {"scope": "global", "error": ValueError("global settings is not a JSON object")}
        )
        return {}, True

    def _load_project(self, path: Path | None) -> tuple[dict[str, Any], bool]:
        """Load project settings and retain malformed-file protection.

        Project settings are repository content, so their permissions are not
        changed while loading.
        """
        return self._load_layer(path, "project")

    def _load_layer(self, path: Path | None, scope: str) -> tuple[dict[str, Any], bool]:
        if not path:
            return {}, False
        data, err = load_json_text_safe(path)
        if isinstance(err, FileNotFoundError):
            return {}, False
        if err is not None:
            self._errors.append({"scope": scope, "error": err})
            return {}, True
        if isinstance(data, dict):
            return data, False
        self._errors.append({"scope": scope, "error": ValueError(f"{scope} settings is not a JSON object")})
        return {}, True

    def _save_global(self) -> None:
        if self._in_memory or not self._global_path:
            return
        # Refuse to overwrite a known-malformed global file.
        if self._global_is_locked:
            raise RuntimeError(
                "global settings file is malformed or not a JSON object; "
                "repair it before the agent can persist config"
            )
        atomic_write_text(self._global_path, json.dumps(self._global, indent=2) + "\n")

    def _save_project(self) -> None:
        if self._in_memory or not self._project_path:
            return
        if self._project_is_locked:
            raise RuntimeError(
                "project settings file is malformed or not a JSON object; "
                "repair it before the agent can persist config"
            )
        atomic_write_text(self._project_path, json.dumps(self._project, indent=2) + "\n")

    # --- Writability guard ---

    def _require_writable_global(self) -> None:
        """Raise before mutation if the global file is malformed."""
        if self._global_is_locked:
            raise RuntimeError(
                "global settings file is malformed or not a JSON object; "
                "repair it before the agent can persist config"
            )

    def drain_errors(self) -> list[dict[str, Any]]:
        out = self._errors[:]
        self._errors = []
        return out

    def merged(self) -> dict[str, Any]:
        return _deep_merge(_deep_merge(DEFAULT_SETTINGS, self._global), self._project)

    def loaded_at(self) -> float:
        """Epoch when this manager read its settings layers (stable for its life)."""
        return self._loaded_at

    def global_file_changed_after_load(self) -> bool:
        """True when settings.json changed on disk since this manager loaded it.

        Another process writing the file does not refresh a live manager; callers
        report that the new value applies to the next session or run (T092).
        """
        if self._global_path is None or self._in_memory:
            return False
        try:
            mtime = self._global_path.stat().st_mtime
        except OSError:
            return False
        return self._loaded_global_mtime is None or mtime > self._loaded_global_mtime

    def get_preset_overrides(self) -> dict[str, dict[str, Any]]:
        """Validate each settings scope before merging, including shadowed values."""
        from one.core.presets import PresetError, validate_preset_overrides

        for scope, settings in (("global", self._global), ("project", self._project)):
            if "presets" in settings:
                try:
                    validate_preset_overrides(settings["presets"])
                except PresetError as exc:
                    raise PresetError(f"{scope} settings: {exc}") from exc
        return validate_preset_overrides(self.merged().get("presets", {}))

    def get_global_settings(self) -> dict[str, Any]:
        return _deep_merge(DEFAULT_SETTINGS, self._global)

    def get_project_settings(self) -> dict[str, Any]:
        return self._project

    def get_default_provider(self) -> str | None:
        return self.merged().get("defaultProvider")

    def get_default_model(self) -> str | None:
        return self.merged().get("defaultModel")

    def get_default_thinking_level(self) -> str:
        level = self.merged().get("defaultThinkingLevel", "medium")
        return level if level in THINKING_LEVELS else "medium"

    def get_default_temperature(self) -> float:
        try:
            return normalize_temperature(self.merged().get("defaultTemperature", DEFAULT_TEMPERATURE))
        except ValueError:
            return DEFAULT_TEMPERATURE

    def get_temperature_default(self) -> float | None:
        """Return the settings layer for temperature resolution.

        An absent key keeps the historical balanced default (``0.5``).  An
        explicit ``"defaultTemperature": null`` opts out: no layer forces a
        value, so the provider's own default applies.  This is the only way to
        reach "no forced value" without changing the existing default.
        """
        # Read the same two layers the other getters use: ``set_default_temperature``
        # writes ``_global`` even for in-memory instances, so consulting
        # ``_initial`` there would silently ignore a persisted change.
        configured = _deep_merge(self._global or {}, self._project)
        if "defaultTemperature" not in configured:
            return DEFAULT_TEMPERATURE
        value = configured["defaultTemperature"]
        if value is None:
            return None
        try:
            return normalize_temperature(value)
        except ValueError:
            return DEFAULT_TEMPERATURE

    def get_enabled_models(self) -> list[str]:
        return list(self.merged().get("enabledModels", []))

    def get_favorite_models(self) -> list[str]:
        """Return the stored favorite model identities as ``provider/id`` strings.

        Favorites are a user preference like ``theme``: they are written to the
        global layer only, and malformed stored entries are dropped rather than
        raising.
        """
        return normalize_favorite_models(self.merged().get("favoriteModels", []))

    def get_session_dir(self) -> str | None:
        return self.merged().get("sessionDir")

    def get_theme(self) -> str:
        theme = self.merged().get("theme", "hacker")
        return theme if isinstance(theme, str) else "hacker"

    def get_tui_info_panel(self) -> str:
        """Return the validated startup information-panel layout."""
        tui = self.merged().get("tui", {})
        value = tui.get("infoPanel", "top") if isinstance(tui, dict) else "top"
        return value if value in {"top", "sidebar"} else "top"

    def get_tui_manual_bash_mode(self) -> str:
        """Return the global-only manual-command policy mode.

        A repository must not be able to relax this safety setting through its
        project settings file.
        """
        tui = self.get_global_settings().get("tui", {})
        value = tui.get("manualBashMode", "strict") if isinstance(tui, dict) else "strict"
        return value if isinstance(value, str) and value in {"strict", "dev"} else "strict"

    def get_tui_tool_result_preview_lines(self) -> int:
        """Return the bounded logical-line preview limit for TUI tool results."""
        tui = self.merged().get("tui", {})
        value = tui.get("toolResultPreviewLines", 100) if isinstance(tui, dict) else 100
        # bool is an int subclass but is never a valid configuration value.
        return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 1000 else 100

    def get_tui_transcript_journal(self) -> bool:
        """Return whether the TUI renders the transcript from journal pages.

        The legacy in-memory renderer remains available as a rollback path.
        """
        tui = self.merged().get("tui", {})
        value = tui.get("transcriptJournal", False) if isinstance(tui, dict) else False
        return value if isinstance(value, bool) else False

    def get_tui_transcript_buffer_lines(self) -> int:
        """Return the logical-line budget for the active TUI transcript window.

        This is a presentation limit only: it never bounds durable session
        history, evidence, or the model context.  Older history remains
        available through on-demand paging.
        """
        tui = self.merged().get("tui", {})
        value = tui.get("transcriptBufferLines", 500) if isinstance(tui, dict) else 500
        # bool is an int subclass but is never a valid configuration value.
        return value if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 10000 else 500

    def get_default_mode(self) -> str:
        mode = str(self.merged().get("defaultMode") or "tui").lower()
        return mode if mode in {"tui", "cli"} else "tui"

    def get_quiet_startup(self) -> bool:
        return bool(self.merged().get("quietStartup", False))

    def get_steering_mode(self) -> str:
        return self.merged().get("steeringMode", "interrupt")

    def get_follow_up_mode(self) -> str:
        return self.merged().get("followUpMode", "queue")

    def get_subagents_timeout_sec(self) -> int:
        """Compatibility alias for the normalized idle timeout."""
        return self.get_subagents_idle_timeout_sec()

    def get_subagents_idle_timeout_sec(self) -> int:
        """Return idle timeout; zero explicitly disables the idle watchdog.

        The legacy ``timeoutSec`` is used only when ``idleTimeoutSec`` is absent
        from the highest-priority layer that configures either key.  Invalid and
        negative values fall back to the safe 1800-second default.
        """
        try:
            # Inspect raw layers because merged defaults otherwise hide whether
            # the new key was absent and prevent the legacy alias taking effect.
            selected = self._select_subagents_timeout_setting()
            raw = selected[1] if selected is not None else None
            return _bounded_subagent_timeout_seconds(raw, default=1800)
        except (TypeError, ValueError):
            return 1800

    def _raw_subagents_layers(self) -> list[tuple[dict[str, Any], str]]:
        """Raw ``subagents`` layers in ascending priority order (never merged).

        Timeout keys must be resolved per raw layer: merging the ``subagents``
        object first would let a stale ``idleTimeoutSec`` in one layer silently
        shadow a deliberate ``timeoutSec`` written by ``one config`` in another
        layer.  A non-object layer counts as unset so one malformed layer cannot
        break a valid one.
        """
        if self._initial is not None:
            raw_layers: list[tuple[Any, str]] = [(self._initial.get("subagents", {}), "initial")]
        else:
            raw_layers = [
                (self._global.get("subagents", {}), "global"),
                (self._project.get("subagents", {}), "project"),
            ]
        return [(layer if isinstance(layer, dict) else {}, scope) for layer, scope in raw_layers]

    def _select_subagents_timeout_setting(self) -> tuple[str, Any, str] | None:
        """Resolve the effective raw timeout setting as ``(key, raw_value, scope)``.

        The new name is resolved across the raw layers first, then the legacy
        alias, and the highest-priority layer that configures a key wins.  A
        raw ``idleTimeoutSec`` therefore still outranks a project-level
        ``timeoutSec`` (unchanged getter contract); the Doctor reports that
        shadowing as ``settings.timeout_idle_effective`` plus
        ``settings.timeout_legacy_ignored`` instead of hiding it, and
        ``set_config_value`` writes both names into the same layer so a value
        the user just wrote cannot be shadowed by a stale key elsewhere.
        """
        for key in ("idleTimeoutSec", "timeoutSec"):
            for subagents, scope in reversed(self._raw_subagents_layers()):
                if key in subagents:
                    return key, subagents[key], scope
        return None

    def get_subagents_max_duration_sec(self) -> int:
        """Return hard subagent duration; zero disables only this absolute cap."""
        try:
            max_duration = None
            for subagents, _scope in reversed(self._raw_subagents_layers()):
                if "maxDurationSec" in subagents:
                    max_duration = subagents["maxDurationSec"]
                    break
            return _bounded_subagent_timeout_seconds(max_duration, default=0)
        except (TypeError, ValueError):
            return 0

    def get_transport(self) -> str:
        return self.merged().get("transport", "http")

    def get_thinking_budgets(self) -> dict[str, Any]:
        return self.merged().get("thinkingBudgets", {})

    def get_shell_command_prefix(self) -> str | None:
        return self.merged().get("shellCommandPrefix")

    def get_image_auto_resize(self) -> bool:
        return bool(self.merged().get("image", {}).get("autoResize", True))

    def get_block_images(self) -> bool:
        return bool(self.merged().get("image", {}).get("blockImages", False))

    def get_retry_settings(self) -> dict[str, Any]:
        settings = self.merged().get("retry", {})
        return settings if isinstance(settings, dict) else {}

    def get_retry_enabled(self) -> bool:
        """Whether retries are enabled by both the legacy flag and retry mode."""
        enabled = self.get_retry_settings().get("enabled", True)
        mode = self.get_retry_mode()
        return bool(enabled) and mode in ("on", "unlimited")

    def get_retry_mode(self) -> str:
        """Return the retry mode: 'off', 'on', or 'unlimited'."""
        return str(self.get_retry_settings().get("mode", "on"))

    def set_retry_mode(self, mode: str) -> None:
        """Persist a retry mode ('off', 'on', or 'unlimited')."""
        self._require_writable_global()
        retry = self._global.get("retry", {})
        if mode not in ("off", "on", "unlimited"):
            raise ValueError(f"Invalid retry mode: {mode}")
        retry["mode"] = mode
        self._global["retry"] = retry
        self._save_global()

    def get_compaction_settings(self) -> dict[str, Any]:
        settings = self.merged().get("compaction", {})
        settings = deepcopy(settings) if isinstance(settings, dict) else {}
        defaults = DEFAULT_SETTINGS["compaction"]

        def boolean(values: dict[str, Any], key: str, default: bool) -> None:
            if not isinstance(values.get(key), bool):
                values[key] = default

        def integer(values: dict[str, Any], key: str, default: int, minimum: int, maximum: int | None = None) -> None:
            value = values.get(key)
            if (isinstance(value, bool) or not isinstance(value, int) or value < minimum
                    or (maximum is not None and value > maximum)):
                values[key] = default

        def choice(values: dict[str, Any], key: str, default: str, choices: tuple[str, ...]) -> None:
            if not isinstance(values.get(key), str) or values[key] not in choices:
                values[key] = default

        boolean(settings, "experimentalV2", True)
        boolean(settings, "cacheAware", True)
        boolean(settings, "elideToolResults", True)
        choice(settings, "strategy", "auto", ("auto", "local_cache_aware", "local_separate", "extractive", "native_openai"))
        for key in ("buffer", "summary", "constraints", "failure", "send", "fidelity", "native", "rehydrate", "precompute"):
            if not isinstance(settings.get(key), dict):
                settings[key] = deepcopy(defaults[key])

        buffer = settings["buffer"]
        integer(buffer, "percent", 15, 0, 100)
        integer(buffer, "minTokens", 16000, 0)
        summary = settings["summary"]
        choice(summary, "schema", "v2", ("v2",))
        choice(summary, "toolOutputs", "clipped", ("clipped",))
        integer(summary, "maxOutputTokens", 4000, 1)
        integer(summary, "clipChars", 2000, 1)
        integer(summary, "retryOnInvalid", 1, 0)
        constraints = settings["constraints"]
        boolean(constraints, "enabled", True)
        integer(constraints, "maxTokens", 2000, 1)
        choice(constraints, "overflowPolicy", "archive", ("archive", "fail"))
        failure = settings["failure"]
        choice(failure, "mode", "keep_history", ("keep_history",))
        integer(failure, "latchAfter", 2, 1)
        send = settings["send"]
        value = send.get("minOutputTokens")
        if value != "auto" and (isinstance(value, bool) or not isinstance(value, int) or value < 1):
            send["minOutputTokens"] = "auto"
        fidelity = settings["fidelity"]
        boolean(fidelity, "enabled", True)
        integer(fidelity, "maxMessages", 20, 0)
        integer(fidelity, "maxTokens", 6000, 0)
        native = settings["native"]
        choice(native, "chatgpt", "auto", ("auto", "off"))
        choice(native, "anthropic", "off", ("auto", "off"))
        rehydrate = settings["rehydrate"]
        boolean(rehydrate, "enabled", False)
        integer(rehydrate, "maxFiles", 5, 1)
        integer(rehydrate, "maxTokens", 12000, 1)
        boolean(settings["precompute"], "enabled", False)
        return settings

    def get_compaction_experimental_v2(self) -> bool:
        return self.get_compaction_settings()["experimentalV2"]

    def get_compaction_strategy(self) -> str:
        return self.get_compaction_settings()["strategy"]

    def get_compaction_cache_aware(self) -> bool:
        return self.get_compaction_settings()["cacheAware"]

    def get_compaction_elide_tool_results(self) -> bool:
        """Whether compaction may elide stale tool results to fit the budget."""
        return self.get_compaction_settings()["elideToolResults"]

    def get_compaction_buffer(self) -> dict[str, Any]:
        return self.get_compaction_settings()["buffer"]

    def get_compaction_summary(self) -> dict[str, Any]:
        return self.get_compaction_settings()["summary"]

    def get_compaction_constraints(self) -> dict[str, Any]:
        return self.get_compaction_settings()["constraints"]

    def get_compaction_failure(self) -> dict[str, Any]:
        return self.get_compaction_settings()["failure"]

    def get_compaction_min_output_tokens(self) -> int | None:
        """Return the configured minimum output reservation, or ``None`` for auto.

        An explicit positive ``compaction.send.minOutputTokens`` is honored; any
        other value (including the default ``"auto"``) returns ``None`` so the
        caller derives a per-model minimum from the observed output cap.
        """
        value = self.get_compaction_settings()["send"].get("minOutputTokens")
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None

    def get_compaction_native(self) -> dict[str, Any]:
        return self.get_compaction_settings()["native"]

    def get_compaction_fidelity(self) -> dict[str, Any]:
        """Bounded restoration of recent elided tool output for summarization.

        ``enabled: false`` or a zero limit restores nothing, which reproduces the
        pre-fidelity behaviour exactly (the summary sees the elided projection).
        """
        settings = self.get_compaction_settings().get("fidelity", {})
        if not isinstance(settings, dict):
            settings = {}
        enabled = settings.get("enabled", True) is not False

        def bounded(key: str, default: int) -> int:
            value = settings.get(key, default)
            return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default

        return {"enabled": enabled, "maxMessages": bounded("maxMessages", 20),
                "maxTokens": bounded("maxTokens", 6000)}

    def get_compaction_rehydrate(self) -> dict[str, Any]:
        return self.get_compaction_settings()["rehydrate"]

    def get_compaction_precompute(self) -> dict[str, Any]:
        return self.get_compaction_settings()["precompute"]

    def get_generation_max_output_tokens(self) -> int:
        generation = self.merged().get("generation", {})
        value = generation.get("maxOutputTokens") if isinstance(generation, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 16384

    def get_explicit_generation_max_output_tokens(self) -> int | None:
        """Return the configured cap, excluding the built-in fallback."""
        global_settings = self._initial if self._in_memory else self._global
        configured = _deep_merge(global_settings or {}, self._project)
        generation = configured.get("generation", {})
        value = generation.get("maxOutputTokens") if isinstance(generation, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None

    def get_default_top_p(self) -> float | None:
        """Optional global/project fallback for ``top_p``.

        The model default wins over this value; it exists only so a user can
        set a house-wide preference without editing every model entry.
        """
        from one.core.sampling import optional_top_p

        generation = self.merged().get("generation", {})
        value = generation.get("defaultTopP") if isinstance(generation, dict) else None
        try:
            return optional_top_p(value)
        except ValueError:
            return None

    def get_default_top_k(self) -> int | None:
        from one.core.sampling import optional_top_k

        generation = self.merged().get("generation", {})
        value = generation.get("defaultTopK") if isinstance(generation, dict) else None
        try:
            return optional_top_k(value)
        except ValueError:
            return None

    def get_context_policy(self) -> str:
        context = self.merged().get("context", {})
        policy = context.get("policy") if isinstance(context, dict) else None
        # ``CONTEXT_POLICIES`` is the one list of accepted policies; the read-time
        # fallback stays silent, the write-time guard raises (see
        # ``_validate_context_policy``).
        return policy if isinstance(policy, str) and policy in CONTEXT_POLICIES else "endpoint-max"

    def get_compaction_threshold_percent(self) -> float:
        return float(self.get_compaction_settings().get("thresholdPercent", 80))

    def get_compaction_recent_tokens(self) -> int:
        return int(self.get_compaction_settings().get("recentTokens", 8192))

    def get_compaction_min_kept_messages(self) -> int:
        return int(self.get_compaction_settings().get("minKeptMessages", 20))

    def _effective_compaction_retention(self, key: str, default: int) -> int:
        configured = _deep_merge(self._initial if self._in_memory else self._global, self._project)
        section = configured.get("compaction", {})
        value = section.get(key) if isinstance(section, dict) else None
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else default

    def get_effective_compaction_recent_tokens(self) -> int:
        default = 15000 if self.get_compaction_experimental_v2() else 8192
        return self._effective_compaction_retention("recentTokens", default)

    def get_effective_compaction_min_kept_messages(self) -> int:
        default = 8 if self.get_compaction_experimental_v2() else 20
        return self._effective_compaction_retention("minKeptMessages", default)

    def get_compaction_summarize_with_model(self) -> bool:
        return bool(self.get_compaction_settings().get("summarizeWithModel", True))

    def get_compaction_max_summary_input_tokens(self) -> int:
        return int(self.get_compaction_settings().get("maxSummaryInputTokens", 20000))

    def get_tool_output_pruning_settings(self) -> dict[str, Any]:
        settings = self.merged().get("toolOutputPruning", {})
        return settings if isinstance(settings, dict) else {}

    def get_tool_output_pruning_enabled(self) -> bool:
        enabled = self.get_tool_output_pruning_settings().get("enabled", False)
        return enabled if isinstance(enabled, bool) else False

    def get_tool_output_pruning_recent_tokens(self) -> int:
        try:
            return max(0, int(self.get_tool_output_pruning_settings().get("recentTokens", 8192)))
        except (TypeError, ValueError):
            return 8192

    def get_tool_output_pruning_min_result_tokens(self) -> int:
        try:
            return max(1, int(self.get_tool_output_pruning_settings().get("minResultTokens", 2048)))
        except (TypeError, ValueError):
            return 2048

    def get_tool_output_pruning_marker(self) -> str:
        marker = self.get_tool_output_pruning_settings().get(
            "marker", "Stale tool output pruned from active context. Re-run the tool if details are required."
        )
        return str(marker).strip()[:512] or "Stale tool output pruned from active context."

    def get_working_context_settings(self) -> dict[str, Any]:
        settings = self.merged().get("workingContext", {})
        return settings if isinstance(settings, dict) else {}

    def get_working_context_enabled(self) -> bool:
        enabled = self.get_working_context_settings().get("enabled", False)
        return enabled if isinstance(enabled, bool) else False

    def get_working_context_inject_summary(self) -> bool:
        enabled = self.get_working_context_settings().get("injectSummary", True)
        return enabled if isinstance(enabled, bool) else True

    def get_working_context_select_recent_pairs(self) -> bool:
        enabled = self.get_working_context_settings().get("selectRecentPairs", True)
        return enabled if isinstance(enabled, bool) else True

    def get_working_context_echo_summary_in_tool_result(self) -> bool:
        enabled = self.get_working_context_settings().get("echoSummaryInToolResult", False)
        return enabled if isinstance(enabled, bool) else False

    def get_working_context_recent_tool_pairs(self) -> int:
        try:
            return max(0, int(self.get_working_context_settings().get("recentToolPairs", 5)))
        except (TypeError, ValueError):
            return 5

    def get_working_context_summary_max_chars(self) -> int:
        try:
            return max(1, int(self.get_working_context_settings().get("summaryMaxChars", 1000)))
        except (TypeError, ValueError):
            return 1200

    def get_tool_settings(self) -> dict[str, Any]:
        settings = self.merged().get("tools", {})
        return settings if isinstance(settings, dict) else {}

    def get_tool_max_steps(self) -> int:
        return int(self.get_tool_settings().get("maxSteps", 100))

    def toggle_tool_max_steps(self) -> int:
        """Persist the requested global limit, respecting project precedence."""
        current = self.get_tool_max_steps()
        self._require_writable_global()
        tools = dict(self._global.get("tools", {}))
        if current > 0:
            tools["lastPositiveMaxSteps"] = current
            target = 0
        else:
            remembered = tools.get("lastPositiveMaxSteps", 100)
            target = remembered if isinstance(remembered, int) and not isinstance(remembered, bool) and remembered > 0 else 100
        tools["maxSteps"] = target
        self._global["tools"] = tools
        self._save_global()
        return target

    def get_tool_timeout_sec(self) -> int:
        return int(self.get_tool_settings().get("timeoutSec", 30))

    def get_tool_max_parallel_calls(self) -> int:
        """Fan-out bound for a native tool batch of explicitly parallel-safe calls.

        ``1`` is the sequential dispatch ONE had before this setting existed, and
        an unusable value falls back to that default rather than to a guessed
        fan-out.  The bound is a semaphore, not a request for that many calls.
        """
        try:
            value = int(self.get_tool_settings().get("maxParallelCalls", 4))
        except (TypeError, ValueError):
            return 4
        return max(1, value)

    def get_tool_approval(self) -> bool:
        return bool(self.get_tool_settings().get("approval", False))

    def get_tool_approval_tools(self) -> list[str]:
        return list(self.get_tool_settings().get("approvalTools", ["bash", "write", "edit", "plan", "apply_patch"]))

    def set_tool_approval(self, enabled: bool, persist: bool = True) -> None:
        """Set global tools.approval without changing the approved-tool list."""
        if persist:
            self._require_writable_global()
        previous = self._global.get("tools")
        tools = dict(previous) if isinstance(previous, dict) else {}
        tools["approval"] = bool(enabled)
        self._global["tools"] = tools
        if persist:
            try:
                self._save_global()
            except Exception:
                if previous is None:
                    self._global.pop("tools", None)
                else:
                    self._global["tools"] = previous
                raise

    def get_agent_settings(self) -> dict[str, Any]:
        settings = self.merged().get("agent", {})
        return settings if isinstance(settings, dict) else {}

    def has_explicit_agent_autonomous(self) -> bool:
        """Whether a settings layer explicitly pins ``agent.autonomous``.

        The check must look at raw layers, never at merged defaults: the
        compatibility rule is only allowed to derive autonomy when the user
        did not express a preference.

        In-memory managers deep-merge ``DEFAULT_SETTINGS`` into their stored
        global layer, so their raw source is the ``initial`` mapping instead.
        A real manager keeps file layers unmerged.
        """
        layers = (self._project, self._initial if self._in_memory else self._global)
        for layer in layers:
            if not isinstance(layer, dict):
                continue
            agent = layer.get("agent")
            if isinstance(agent, dict) and "autonomous" in agent:
                return True
        return self._agent_autonomous_override is not None

    def get_agent_autonomous(self) -> bool:
        """Effective autonomy, with read-time compatibility for old configs.

        An explicit ``agent.autonomous`` always wins.  Otherwise an enabled
        ``tools.approval`` implies the historical cooperation behaviour
        (autonomy off); without it, the new default is autonomous work.  This
        never writes to disk.
        """
        if self.has_explicit_agent_autonomous():
            if self._agent_autonomous_override is not None:
                return self._agent_autonomous_override
            return bool(self.get_agent_settings().get("autonomous", True))
        return not self.get_tool_approval()

    def set_agent_autonomous(self, enabled: bool, persist: bool = True) -> None:
        """Persist ``agent.autonomous`` without touching the approval axis.

        Project precedence mirrors ``subagents.enabled``: an existing project
        value stays the selected scope; otherwise the global file is used.
        """
        project_agent = self._project.get("agent")
        target = self._project if isinstance(project_agent, dict) and "autonomous" in project_agent else self._global
        if persist and target is self._global:
            self._require_writable_global()
        if persist and target is self._project and self._project_is_locked:
            raise RuntimeError(
                "project settings file is malformed or not a JSON object; "
                "repair it before the agent can persist config"
            )
        previous = target.get("agent")
        agent = dict(previous) if isinstance(previous, dict) else {}
        agent["autonomous"] = bool(enabled)
        target["agent"] = agent
        # Remember the explicit choice even when this is a non-persisted
        # per-run override or an in-memory manager whose raw mapping is
        # intentionally immutable.
        self._agent_autonomous_override = bool(enabled)
        # ``_initial`` is only a load-time source for in-memory managers.  All
        # reads and writes go through the merged layer, so mutating the raw
        # mapping would create a second, stale source of truth.
        if persist:
            if target is self._project:
                self._save_project()
            else:
                self._save_global()

    def get_subagents_max_concurrent(self) -> int:
        return int(self.merged().get("subagents", {}).get("maxConcurrent", 2))

    def get_subagents_max_depth(self) -> int:
        return int(self.merged().get("subagents", {}).get("maxDepth", 3))

    def get_subagents_enabled(self) -> bool:
        return bool(self.merged().get("subagents", {}).get("enabled", True))

    def set_subagents_enabled(self, enabled: bool, persist: bool = True) -> None:
        project_subagents = self._project.get("subagents")
        target = self._project if isinstance(project_subagents, dict) and "enabled" in project_subagents else self._global
        if persist and target is self._global:
            self._require_writable_global()
        if persist and target is self._project and self._project_is_locked:
            raise RuntimeError(
                "project settings file is malformed or not a JSON object; "
                "repair it before the agent can persist config"
            )
        subagents = dict(target.get("subagents", {}))
        subagents["enabled"] = bool(enabled)
        target["subagents"] = subagents
        if persist:
            if target is self._project:
                self._save_project()
            else:
                self._save_global()

    def get_parent_input_timeout_sec(self) -> int:
        """T109: max seconds a DAG node may wait for parent input (0 = no limit)."""
        try:
            return max(0, int((self.merged().get("parentInput") or {}).get("timeoutSec", 1800) or 0))
        except (TypeError, ValueError):
            return 1800

    def get_ask_user_timeout_sec(self) -> int:
        try:
            return max(0, int((self.merged().get("askUser") or {}).get("timeoutSec", 0) or 0))
        except (TypeError, ValueError):
            return 0

    def get_provider_timeout_sec(self) -> int:
        """Timeout for a single provider call (outer asyncio.wait_for backstop).

        Default 300 s. The SSE idle watchdog remains shorter and catches
        streams that stop producing data. Overridable via
        /config providers.timeoutSec.
        """
        try:
            return max(10, int((self.merged().get("providers") or {}).get("timeoutSec", 300) or 300))
        except (TypeError, ValueError):
            return 300

    def get_chatgpt_stable_session_id(self) -> bool:
        """Whether ChatGPT requests use stable official affinity headers.

        Stable ``session-id``/``thread-id`` headers group a session's requests
        for provider-side prompt caching.  This is the default because a fresh
        random id per request defeats cache affinity; setting the profile flag
        explicitly to ``false`` restores the legacy random ``session_id`` only.
        """
        profiles = self.merged().get("providerProfiles")
        profile = profiles.get("chatgpt") if isinstance(profiles, dict) else None
        if not isinstance(profile, dict):
            return True
        value = profile.get("experimentalStableSessionId", True)
        return value if isinstance(value, bool) else True

    def get_prompt_cache_settings(self, provider: str) -> dict[str, Any]:
        """Return the validated ``promptCache`` profile for *provider*.

        Defaults are all-off so existing users see no payload change **for the adapters
        that consume the profile**: `AgentSession` passes it only to an adapter whose
        ``chat()`` accepts ``prompt_cache``, which today is the Codex Responses adapter.
        Anthropic builds its own ``cache_control`` breakpoints unconditionally and Gemini
        sends no cache fields at all, so this profile has no effect on either (issue #112
        review).  The returned dict always contains the full key set with defaults applied.
        """
        profiles = self.merged().get("providerProfiles")
        profile = profiles.get(provider) if isinstance(profiles, dict) else None
        raw = profile.get("promptCache") if isinstance(profile, dict) else None
        if not isinstance(raw, dict):
            raw = {}
        defaults = {
            "enabled": False,
            "ttl": "30m",
            "stableBreakpoint": True,
            "toolResultBreakpoints": False,
            "key": "off",
            "prewarm": False,
        }
        out = dict(defaults)
        for key in defaults:
            if key in raw:
                out[key] = raw[key]
        # Validate the contract eagerly so misconfiguration fails loudly at
        # read time instead of producing a payload the backend rejects.
        ttl = out["ttl"]
        if ttl not in ("30m", "12h"):
            raise ValueError(
                f"providerProfiles.{provider}.promptCache.ttl must be '30m' or '12h' "
                f"(got {ttl!r}); '24h' is legacy and unsupported for GPT-6.2"
            )
        key = out["key"]
        if key not in ("off", "account"):
            raise ValueError(
                f"providerProfiles.{provider}.promptCache.key must be 'off' or 'account' (got {key!r})"
            )
        for flag in ("enabled", "stableBreakpoint", "toolResultBreakpoints", "prewarm"):
            if not isinstance(out[flag], bool):
                raise ValueError(f"providerProfiles.{provider}.promptCache.{flag} must be a boolean")
        return out

    def get_prompt_cache_enabled(self, provider: str) -> bool:
        return bool(self.get_prompt_cache_settings(provider).get("enabled"))

    def get_bash_show_output(self) -> bool:
        bash = self.merged().get("bash", {})
        return bool(bash.get("showOutput", False)) if isinstance(bash, dict) else False

    def get_web_connect_settings(self) -> dict[str, int | float | bool | str]:
        """Return validated limits for the GET-only ``web_connect`` tool.

        The rules live in ``validate_web_connect_settings`` so the read-time
        getter, the write-time guard and the Doctor share one source.
        """
        return validate_web_connect_settings(self.merged().get("webConnect", {}))

    def set_bash_show_output(self, enabled: bool, persist: bool = True) -> None:
        if persist:
            self._require_writable_global()
        bash = dict(self._global.get("bash", {}))
        bash["showOutput"] = bool(enabled)
        self._global["bash"] = bash
        if persist:
            self._save_global()

    def get_budget_settings(self) -> dict[str, Any]:
        return self.merged().get("budget", {}) or {}

    def get_run_limits(self) -> RunLimits:
        """Validate each scope, including values shadowed by project settings."""
        from one.core.run_context import RunLimits

        for scope, locked in (("global", self._global_is_locked), ("project", self._project_is_locked)):
            if locked:
                raise ValueError(f"Cannot validate runBudget: {scope} settings could not be read as an object")
        for scope, settings in (("global", self._global), ("project", self._project)):
            if "runBudget" in settings:
                try:
                    RunLimits.from_config(settings["runBudget"])
                except ValueError as exc:
                    raise ValueError(f"{scope} settings: {exc}") from exc
        return RunLimits.from_config(self.merged().get("runBudget", {}))

    def get_budget_max_tokens(self) -> int:
        return self._budget_limit("maxTokens")

    def get_budget_max_time_sec(self) -> int:
        return self._budget_limit("maxTimeSec")

    def _budget_limit(self, name: str) -> int:
        """One legacy ``budget`` limit as an int, on the ValueError-only contract.

        ``budget`` is validated on write now (see ``_validate_budget_number``), so the
        config surface cannot persist a value this conversion cannot finish.  The guard
        stays for a value that is already in a settings file: a stored ``1e999`` (JSON
        parses it to ``inf``) made ``int()`` raise ``OverflowError`` inside
        ``AgentSession._budget_exceeded()``, i.e. inside the model loop (#137 review P3).
        A value ``int()`` could already handle keeps its exact previous behavior,
        including an arbitrarily large integer, which Python converts and which simply
        means "effectively no limit".  Only a value that could not be converted raises,
        and it names the setting instead of surfacing an unchecked exception class.
        """
        value = self.get_budget_settings().get(name) or 0
        try:
            return int(value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError(f"budget.{name} must be a finite number") from exc

    def get_packages(self) -> list[str]:
        return list(self.merged().get("packages", []))

    def get_mcp_servers(self) -> dict[str, Any]:
        """MCP server config: {name: {command, args, env}} from settings.json."""
        return self.merged().get("mcpServers", {}) or {}

    def set_mcp_server_enabled(self, name: str, enabled: bool) -> None:
        """Persist the enabled flag for an MCP server config entry."""
        self._require_writable_global()
        mcp = dict(self._global.get("mcpServers", {}) or {})
        entry = dict(mcp.get(name, {}) or {})
        entry["enabled"] = bool(enabled)
        mcp[name] = entry
        self._global["mcpServers"] = mcp
        self._save_global()

    def set_retry_enabled(self, enabled: bool) -> None:
        """Toggle retry as an explicit user action.

        Legacy ``enabled: false`` and ``maxRetries: 0`` remain respected when
        loaded from configuration.  A user turning retry back on deliberately
        clears those disable sentinels and restores the finite default.
        """
        self._require_writable_global()
        retry = dict(self._global.get("retry", {}) or {})
        if enabled:
            current = str(retry.get("mode", self.get_retry_mode()))
            retry["enabled"] = True
            if int(retry.get("maxRetries", DEFAULT_SETTINGS["retry"]["maxRetries"])) <= 0:
                retry["maxRetries"] = DEFAULT_SETTINGS["retry"]["maxRetries"]
            self._global["retry"] = retry
            self._save_global()
            if current != "unlimited":
                self.set_retry_mode("on")
        else:
            retry["enabled"] = False
            self._global["retry"] = retry
            self._save_global()
            self.set_retry_mode("off")

    def set_steering_mode(self, mode: str) -> None:
        self._require_writable_global()
        self._global["steeringMode"] = mode
        self._save_global()

    def set_follow_up_mode(self, mode: str) -> None:
        self._require_writable_global()
        self._global["followUpMode"] = mode
        self._save_global()

    def set_theme(self, theme: str) -> None:
        self._require_writable_global()
        self._global["theme"] = theme
        self._save_global()

    def set_default_provider(self, provider: str | None) -> None:
        self._require_writable_global()
        self._global["defaultProvider"] = provider
        self._save_global()

    def set_default_model(self, model: str | None) -> None:
        self._require_writable_global()
        self._global["defaultModel"] = model
        self._save_global()

    def set_favorite_models(self, models: list[str]) -> list[str]:
        """Replace the global favorite list with a normalized copy of ``models``."""
        self._require_writable_global()
        favorites = normalize_favorite_models(models)
        if len(favorites) > FAVORITE_MODEL_LIMIT:
            raise ValueError(f"Favorite model limit is {FAVORITE_MODEL_LIMIT}; remove one first")
        self._global["favoriteModels"] = favorites
        self._save_global()
        return list(favorites)

    def toggle_favorite_model(self, provider: str, model_id: str) -> list[str]:
        """Add or remove one favorite identity in the global layer; return the new list.

        One call means exactly one persisted write, so a repeated picker toggle
        cannot churn ``settings.json``.
        """
        self._require_writable_global()
        identity = model_identity(provider, model_id)
        if identity is None:
            raise ValueError(f"Invalid favorite model identity: {provider}/{model_id}")
        favorites = self.get_favorite_models()
        if identity in favorites:
            favorites.remove(identity)
        else:
            favorites = sorted({*favorites, identity})
            if len(favorites) > FAVORITE_MODEL_LIMIT:
                raise ValueError(f"Favorite model limit is {FAVORITE_MODEL_LIMIT}; remove one first")
        self._global["favoriteModels"] = favorites
        self._save_global()
        return list(favorites)

    def set_default_thinking_level(self, level: str) -> None:
        self._require_writable_global()
        if level not in THINKING_LEVELS:
            raise ValueError(f"Invalid thinking level: {level}")
        self._global["defaultThinkingLevel"] = level
        self._save_global()

    def set_default_temperature(self, temperature: float) -> None:
        self._require_writable_global()
        value = normalize_temperature(temperature)
        self._global["defaultTemperature"] = value
        self._save_global()

    def set_default_top_p(self, top_p: float | None) -> None:
        from one.core.sampling import optional_top_p

        self._require_writable_global()
        generation = dict(self._global.get("generation", {}))
        generation["defaultTopP"] = optional_top_p(top_p)
        self._global["generation"] = generation
        self._save_global()

    def set_default_top_k(self, top_k: int | None) -> None:
        from one.core.sampling import optional_top_k

        self._require_writable_global()
        generation = dict(self._global.get("generation", {}))
        generation["defaultTopK"] = optional_top_k(top_k)
        self._global["generation"] = generation
        self._save_global()

    def set_tool_settings(self, max_steps: int | None = None, timeout_sec: int | None = None) -> None:
        self._require_writable_global()
        tools = dict(self._global.get("tools", {}))
        if max_steps is not None:
            max_steps = int(max_steps)
            if max_steps < 0:
                raise ValueError(f"maxSteps must be >= 0, got {max_steps}")
            tools["maxSteps"] = max_steps
        if timeout_sec is not None:
            tools["timeoutSec"] = int(timeout_sec)
        self._global["tools"] = tools
        self._save_global()

    def set_packages(self, packages: list[str]) -> None:
        self._require_writable_global()
        self._global["packages"] = sorted(set(packages))
        self._save_global()

    def set_config_value(self, key: str, value: Any) -> str:
        """Dotted-path setter for config edits, validated at write time.

        Returns the settings scope the value was written to (``"global"``, or
        ``"project"`` for a repair write; see ``_config_repair_scope``).

        Order is the contract: the key segments are validated before anything is
        mutated, the value is normalized through the setting's own validator
        (leaf or group), and the RESULTING settings are validated through the
        same rules the runtime getters use (see ``validate_config_value``).  A
        rejected value leaves no file and no in-memory change, mirroring the
        rollback style of ``set_tool_approval``: ``_save_global()`` never runs for
        a rejection.  The rollback catches every exception a validator could
        possibly raise, so a validator bug can never leave a poisoned layer.
        """
        self._require_writable_global()
        parts = self._config_key_parts(key)
        self._reject_descend_through_leaf(parts)
        dotted = ".".join(parts)
        normalized = self._normalize_config_value(parts, value)
        alias_parts = self._settings_write_alias(dotted)
        validated = self._validated_keys_for_write(parts, alias_parts)
        if not validated:
            # No setting on this path has a rule, so there is nothing to validate
            # and nothing to roll back: no layer copy is made for such a write.
            self._apply_config_write(self._global, parts, normalized, alias_parts)
            self._save_global()
            return "global"

        # Which stored layers already hold an invalid value for each setting this
        # write can change.  Captured before the write so a message can tell a
        # pre-existing value in another file apart from the value just written.
        stored = self._stored_config_offenders(validated)
        previous_global = deepcopy(self._global)
        previous_initial = deepcopy(self._initial) if self._initial is not None else None
        previous_project: dict[str, Any] | None = None
        try:
            self._apply_config_write(self._global, parts, normalized, alias_parts)
            failure = self._first_config_failure(self.merged(), validated)
            if failure is None:
                # The merged view can hide an invalid value in one raw layer for a
                # setting whose getter validates the layers; accepting the write would
                # leave that getter unusable (#137 review P2).
                failure = self._first_layer_config_failure(self._config_write_layers(), validated)
            if failure is None:
                self._save_global()
                return "global"
            blamed, message = failure
            if not self._config_repair_possible(stored, blamed):
                raise self._config_error(blamed, message, parts, stored.get(blamed, []))
            # Repair: the value is shadowed by the project layer, so a global-only
            # write can never make the effective settings valid.  Apply the same
            # write to the layer that holds the invalid value instead.
            self._global = previous_global
            self._initial = previous_initial
            previous_project = deepcopy(self._project)
            self._apply_config_write(self._project, parts, normalized, alias_parts)
            failure = self._first_config_failure(self.merged(), validated)
            if failure is None:
                failure = self._first_layer_config_failure(self._config_write_layers(), validated)
            if failure is not None:
                self._project = previous_project
                raise self._config_error(failure[0], failure[1], parts, stored.get(failure[0], []))
        except (ValueError, OverflowError, TypeError):
            self._global = previous_global
            self._initial = previous_initial
            if previous_project is not None:
                self._project = previous_project
            raise
        self._save_project()
        return "project"

    def validate_config_value(self, key: str, value: Any) -> Any:
        """Return the normalized value ONE would persist for ``key``.

        The shared validation surface for every caller (CLI, TUI, interactive,
        RPC, runtime host): the dotted key is validated first, the value is
        normalized through its own validator (leaf or group, so normalization is
        what gets persisted), and every validated setting the write can affect is
        checked against the settings the runtime getters would read.  A parent
        write such as ``webConnect`` therefore hits the same rules as its leaf
        keys, and a rejection carries the same scoped message ``set_config_value``
        would raise.  Nothing is mutated or persisted here; ``set_config_value``
        is the enforcement point.
        """
        parts = self._config_key_parts(key)
        self._reject_descend_through_leaf(parts)
        dotted = ".".join(parts)
        normalized = self._normalize_config_value(parts, value)
        alias_parts = self._settings_write_alias(dotted)
        validated = self._validated_keys_for_write(parts, alias_parts)
        if not validated:
            return normalized
        stored = self._stored_config_offenders(validated)
        candidate = deepcopy(self.merged())
        # The same two views the setter checks: the merged settings and the raw
        # layers the per-layer getters validate (#137 review P2).
        preview = self._preview_config_layers()
        self._write_into(candidate, parts, normalized, alias_parts)
        self._write_into(preview[0][1], parts, normalized, alias_parts)
        failure = self._first_config_failure(candidate, validated)
        if failure is None:
            failure = self._first_layer_config_failure(preview, validated)
        if failure is not None and self._config_repair_possible(stored, failure[0]):
            # Mirror the repair rule so a preview never rejects a value the setter
            # would accept.
            candidate = deepcopy(self.merged())
            preview = self._preview_config_layers()
            self._write_into(candidate, parts, normalized, alias_parts)
            self._write_into(preview[1][1], parts, normalized, alias_parts)
            failure = self._first_config_failure(candidate, validated)
            if failure is None:
                failure = self._first_layer_config_failure(preview, validated)
        if failure is not None:
            raise self._config_error(failure[0], failure[1], parts, stored.get(failure[0], []))
        return normalized

    @staticmethod
    def _config_key_parts(key: str) -> list[str]:
        """Split and validate a dotted config key before any mutation."""
        if not isinstance(key, str):
            raise ValueError("Invalid config key")
        parts = key.split(".")
        if not parts:
            raise ValueError("Invalid config key")
        for part in parts:
            if not part:
                # Empty segments used to be dropped silently, so
                # ``webConnect..maxRedirects`` wrote ``webConnect.maxRedirects``.
                raise ValueError(f"Invalid config key segment: {key!r} has an empty segment")
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", part):
                raise ValueError(f"Invalid config key segment: {part}")
        return parts

    @staticmethod
    def _reject_descend_through_leaf(parts: list[str]) -> None:
        """Refuse a key that descends through a validated scalar setting.

        ``webConnect.maxRedirects`` is a number, not an object, so
        ``webConnect.maxRedirects.extra`` would persist a subtree that every getter
        rejects (#137 review m2).
        """
        for index in range(1, len(parts)):
            leaf = ".".join(parts[:index])
            if leaf in _CONFIG_VALUE_VALIDATORS:
                raise ValueError(
                    f"Invalid config key: {leaf} is a setting, not an object (cannot write {'.'.join(parts)})"
                )

    @staticmethod
    def _normalize_config_value(parts: list[str], value: Any) -> Any:
        """Normalize a written value through its setting's own validator.

        A leaf write uses the leaf validator; a write whose parts equal a
        validated GROUP key uses the group normalizer, so a parent write persists
        the same normalized subtree a leaf write would (#137 review M3).
        """
        dotted = ".".join(parts)
        normalizer = _CONFIG_VALUE_VALIDATORS.get(dotted) or _CONFIG_GROUP_NORMALIZERS.get(dotted)
        return normalizer(value) if normalizer is not None else value

    @staticmethod
    def _validated_keys_for_write(parts: list[str], alias_parts: list[str] | None) -> list[str]:
        """Validated settings a write (and its alias) can change."""
        validated = _config_validated_keys_intersecting(parts)
        if alias_parts is not None:
            validated += [dotted for dotted in _config_validated_keys_intersecting(alias_parts)
                          if dotted not in validated]
        return validated

    def _config_layers(self) -> tuple[tuple[str, dict[str, Any], Path | None], ...]:
        """The raw layers the merged settings are built from, with their files.

        For an in-memory manager the raw global source is ``_initial`` (the
        mapping it was constructed with), exactly like the getters treat it.
        """
        global_layer = self._initial if self._in_memory else self._global
        return (("global", global_layer if global_layer is not None else {}, self._global_path),
                ("project", self._project, self._project_path))

    def _stored_config_offenders(
        self, validated: list[str]
    ) -> dict[str, list[tuple[str, Path | None, str]]]:
        """Stored layers that already hold an invalid value, per validated setting.

        Computed before the write so the rejection message can name the scope and
        file of a value the user did not just write (``project settings: ...``),
        mirroring ``get_run_limits`` and ``get_preset_overrides``.  Each entry also
        carries that layer's own failure message: two layers can fail the same setting
        for different reasons, and each must be reported as its own defect (#137 review
        P2 follow-up).
        """
        layers = self._config_layers()
        return {
            dotted: [offender
                      for scope, layer, path in layers
                      if (offender := self._layer_offender(scope, layer, path, dotted)) is not None]
            for dotted in validated
        }

    @staticmethod
    def _first_config_failure(settings: dict[str, Any], validated: list[str]) -> tuple[str, str] | None:
        """First validated setting ``settings`` fails, with that setting's message."""
        for dotted in validated:
            try:
                _validate_effective_setting(settings, dotted)
            except (ValueError, OverflowError, TypeError) as exc:
                return dotted, str(exc)
        return None

    @staticmethod
    def _layer_failure(layer: dict[str, Any], dotted: str) -> str | None:
        """The message one raw layer fails with for ``dotted``, or None when it is valid.

        ``None`` is the valid answer, so a caller tests ``is not None``: a validator may
        report an empty message.
        """
        try:
            _validate_effective_setting(layer, dotted)
        except (ValueError, OverflowError, TypeError) as exc:
            return str(exc)
        return None

    @staticmethod
    def _layer_names_setting(layer: dict[str, Any], dotted: str) -> bool:
        """Whether one raw layer actually holds a value for ``dotted``.

        The getters only validate a scope that names the setting (``get_run_limits``
        checks ``if "runBudget" in settings``), so an absent key contributes no value
        and cannot be the layer holding an invalid one.  A layer whose ancestor is not
        an object does name the setting badly, so it stays an offender and reports its
        own message (``generation must be an object``).
        """
        current: Any = layer
        for part in dotted.split("."):
            if not isinstance(current, dict):
                return True
            if part not in current:
                return False
            current = current[part]
        return True

    @classmethod
    def _layer_offender(
        cls, scope: str, layer: dict[str, Any], path: Path | None, dotted: str
    ) -> tuple[str, Path | None, str] | None:
        """``(scope, file, that layer's own message)`` when the layer holds an invalid value."""
        if not cls._layer_names_setting(layer, dotted):
            return None
        message = cls._layer_failure(layer, dotted)
        if message is None:
            return None
        return scope, path, message

    def _config_write_layers(self) -> tuple[tuple[str, dict[str, Any]], ...]:
        """The two raw mappings the per-layer getters validate.

        ``get_run_limits`` and ``get_preset_overrides`` validate ``_global`` and
        ``_project``, so the write-time rule reads those two rather than
        ``_config_layers()``, which reports ``_initial`` as the global source of an
        in-memory manager.
        """
        return (("global", self._global), ("project", self._project))

    def _preview_config_layers(self) -> tuple[tuple[str, dict[str, Any]], ...]:
        """Detached copies of the write layers, for a mutation-free preview."""
        scope, layer = self._config_write_layers()[0]
        return ((scope, deepcopy(layer)), ("project", deepcopy(self._project)))

    @staticmethod
    def _first_layer_config_failure(
        layers: tuple[tuple[str, dict[str, Any]], ...], validated: list[str]
    ) -> tuple[str, str] | None:
        """First per-layer setting for which a raw layer still holds an invalid value.

        Mirrors ``get_run_limits``/``get_preset_overrides``, which validate each scope
        before merging and therefore raise on a value the merged view hides: a global
        ``runBudget.maxTokens = -1`` shadowed by a valid project ``runBudget`` merges
        clean, yet the getter still fails (#137 review P2).  Only
        ``_PER_LAYER_VALIDATED_SETTINGS`` are examined, with the getters' own presence
        guard -- a layer that does not name the setting contributes no value, so an
        absent key never invents a failure.
        """
        for dotted in validated:
            if dotted not in _PER_LAYER_VALIDATED_SETTINGS:
                continue
            for _scope, layer in layers:
                if dotted not in layer:
                    continue
                try:
                    _validate_effective_setting(layer, dotted)
                except (ValueError, OverflowError, TypeError) as exc:
                    return dotted, str(exc)
        return None

    def _config_repair_possible(self, stored: dict[str, list[tuple[str, Path | None, str]]], blamed: str) -> bool:
        """True when the invalid value lives in a writable project layer.

        Chosen semantics for #137 (review M1): the settings the runtime getters
        read must be valid, so an invalid value in the project layer does block an
        unrelated global write — the message then names the project scope and file.
        But a project value also *shadows* the global layer, so a global-only write
        of that key could never repair it.  When the stored invalid value is in the
        project layer, the same write is retried against that layer (the precedence
        the dedicated setters ``set_subagents_enabled``/``set_agent_autonomous``
        already follow), and it is accepted only if the merged settings become
        valid.  A write that would have succeeded never changes layer because of
        this rule; it only decides where a would-be rejection lands.  A malformed
        project file is never repaired from here: it stays locked and the caller
        must edit it by hand.
        """
        if self._project_is_locked:
            return False
        return any(scope == "project" for scope, _path, _message in stored.get(blamed, []))

    def _config_error(self, blamed: str, message: str, parts: list[str],
                      offenders: list[tuple[str, Path | None, str]]) -> ValueError:
        """Build a rejection message that names the scope, the key and the file.

        Mirrors ``get_run_limits``/``get_preset_overrides``, which prefix the
        offending scope: a value the user never wrote must not be reported as if it
        were theirs, and the message says where to fix it.  When the invalid value
        came from this write instead of a stored layer, the message names the dotted
        key the user typed and the setting that key replaced.
        """
        typed = ".".join(parts)
        if not offenders:
            if blamed == typed:
                return ValueError(message)
            if typed.startswith(blamed + "."):
                # The blamed setting is an ancestor of the key the user typed
                # (`webConnect.maxRedirects.extra`), so the message must also name
                # the key that was actually written.
                return ValueError(f"{message} (from the write to {typed})")
            # A parent write: the rule names the leaf the typed key replaced.
            return ValueError(f"{message} (the write to {typed} replaced {blamed})")
        segments = []
        for scope, path, offender_message in offenders:
            location = f"the {scope} settings file ({path})" if path is not None else f"the {scope} settings layer"
            segments.append(f"{scope} settings: {offender_message}; fix it in {location}")
        return ValueError("; ".join(segments))

    def _apply_config_write(
        self, target: dict[str, Any], parts: list[str], value: Any, alias_parts: list[str] | None
    ) -> None:
        """Write one normalized value (and its alias) into one settings layer."""
        self._write_into(target, parts, value, alias_parts)
        if self._initial is not None and target is self._global:
            self._write_into(self._initial, parts, deepcopy(value), alias_parts)

    def _write_into(
        self, root: dict[str, Any], parts: list[str], value: Any, alias_parts: list[str] | None
    ) -> None:
        """Write one value into a settings layer, plus its alias when it has one.

        ``subagents.timeoutSec`` is the legacy name of the child idle timeout.
        Persisting only the legacy name let a newer ``idleTimeoutSec`` in another
        layer silently shadow the value the user just wrote, so both names are
        written into the same layer (the same normalization the Doctor v0->1
        migration performs).
        """
        self._write_config_path(root, parts, value)
        if alias_parts is not None:
            self._write_config_path(root, alias_parts, value)

    @staticmethod
    def _write_config_path(root: dict[str, Any], parts: list[str], value: Any) -> None:
        cur = root
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value

    @staticmethod
    def _settings_write_alias(key: str) -> list[str] | None:
        """Return the dotted alias key that must accompany a settings write."""
        if key == "subagents.timeoutSec":
            return ["subagents", "idleTimeoutSec"]
        return None

    @classmethod
    def create(cls, cwd: str | None = None, agent_dir: str | None = None) -> SettingsManager:
        from pathlib import Path

        return cls(str(Path(cwd or Path.cwd()).resolve()), agent_dir or get_agent_dir())

    @classmethod
    def in_memory(cls, initial: dict[str, Any] | None = None) -> SettingsManager:
        from pathlib import Path

        return cls(str(Path.cwd()), get_agent_dir(), in_memory=True, initial=initial)
