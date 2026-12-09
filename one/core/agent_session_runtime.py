# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import logging
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from one.config import get_agent_dir
from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.presets import PresetError, apply_preset_overrides, discover_presets
from one.core.sampling import optional_top_k, optional_top_p
from one.core.session_manager import SessionManager, get_default_session_dir
from one.core.settings_manager import SettingsManager
from one.core.temperature import normalize_temperature
from one.resources.default_skill_installer import install_default_skills
from one.resources.resource_loader import DefaultResourceLoader
from one.tools.index import DEFAULT_TOOL_NAMES

_LOG = logging.getLogger(__name__)


@dataclass
class AgentSessionRuntime:
    session: AgentSession
    model_fallback_message: str | None
    cwd: str
    session_manager: SessionManager
    resource_loader: DefaultResourceLoader


def _resolve_runtime_agent_dir(bootstrap: dict[str, Any]) -> str:
    """Resolve *agentDir* for runtime — explicit nonempty value wins."""
    explicit = bootstrap.get("agentDir")
    if explicit:
        return str(Path(explicit).resolve())
    return get_agent_dir()


async def create_agent_session_runtime(bootstrap: dict[str, Any], options: dict[str, Any]) -> AgentSessionRuntime:
    cwd = str(options.get("cwd") or Path.cwd())
    agent_dir = _resolve_runtime_agent_dir(bootstrap)
    install_default_skills(agent_dir, cwd)
    # ── Auth storage (explicit > default under agentDir > global helper) ──
    auth_storage = bootstrap.get("authStorage")
    if auth_storage is None:
        auth_storage = AuthStorage.create(str(Path(agent_dir) / "auth.json"))
    # ── Model registry (explicit > default under agentDir) ──────────────
    model_registry = bootstrap.get("modelRegistry")
    if model_registry is None:
        model_registry = ModelRegistry.create(auth_storage, str(Path(agent_dir) / "models.json"))
    # ── Settings manager (explicit > default under agentDir) ────────────
    settings_manager = bootstrap.get("settingsManager")
    if settings_manager is None:
        settings_manager = SettingsManager.create(cwd, agent_dir)
    # ── Resource loader (explicit > bootstrap > default) ─────────────────
    explicit_loader = options.get("resourceLoader")
    if explicit_loader is not None:
        resource_loader = explicit_loader
    else:
        bootstrap_loader = bootstrap.get("resourceLoader")
        if bootstrap_loader is not None:
            resource_loader = bootstrap_loader
        else:
            resource_loader = DefaultResourceLoader(
                cwd=cwd,
                agent_dir=agent_dir,
                settings_manager=settings_manager,
                additional_extension_paths=bootstrap.get("resourceLoaderOptions", {}).get("additionalExtensionPaths"),
                additional_skill_paths=bootstrap.get("resourceLoaderOptions", {}).get("additionalSkillPaths"),
                additional_prompt_template_paths=bootstrap.get("resourceLoaderOptions", {}).get("additionalPromptTemplatePaths"),
                additional_theme_paths=bootstrap.get("resourceLoaderOptions", {}).get("additionalThemePaths"),
                no_extensions=bootstrap.get("resourceLoaderOptions", {}).get("noExtensions", False),
                no_skills=bootstrap.get("resourceLoaderOptions", {}).get("noSkills", False),
                no_prompt_templates=bootstrap.get("resourceLoaderOptions", {}).get("noPromptTemplates", False),
                no_themes=bootstrap.get("resourceLoaderOptions", {}).get("noThemes", False),
                system_prompt=bootstrap.get("resourceLoaderOptions", {}).get("systemPrompt"),
                append_system_prompt=bootstrap.get("resourceLoaderOptions", {}).get("appendSystemPrompt"),
            )
    # The TUI worker bootstraps resources before starting transports/session
    # construction so it can publish detached startup diagnostics.  Other
    # callers retain the established runtime-owned reload behavior.
    if not bootstrap.get("resourceLoaderAlreadyLoaded", False):
        await resource_loader.reload()

    # ── Session manager (explicit > default under agentDir) ──────────────
    explicit_session = options.get("sessionManager")
    if explicit_session is not None:
        session_manager = explicit_session
    else:
        session_manager = SessionManager.create(
            cwd,
            settings_manager.get_session_dir() or get_default_session_dir(cwd, agent_dir),
        )

    model = bootstrap.get("model")
    # A loaded session's latest persisted model/thinking choice is its runtime
    # state, not merely display metadata.  Fresh sessions retain bootstrap
    # selection/default behavior.
    restored = session_manager.build_session_context()
    restored_model = restored.get("model") if options.get("sessionManager") is not None else None
    if isinstance(restored_model, dict) and restored_model.get("provider") and restored_model.get("modelId"):
        try:
            restored_candidate = model_registry.resolve(
                str(restored_model["provider"]), str(restored_model["modelId"])
            )
        except (KeyError, TypeError, ValueError):
            restored_candidate = None
        if restored_candidate is not None:
            model = restored_candidate
    if not model:
        avail = model_registry.get_available()
        requested_provider = bootstrap.get("provider")
        if requested_provider:
            model = next((m for m in avail if m.provider == requested_provider), None)
        if avail:
            default_provider = settings_manager.get_default_provider()
            default_model = settings_manager.get_default_model()
            model = model or next((m for m in avail if m.provider == default_provider and m.id == default_model), None) or avail[0]

    if not model:
        all_models = model_registry.all()
        requested_provider = bootstrap.get("provider")
        model = next((m for m in all_models if m.provider == requested_provider), None) if requested_provider else None
        model = model or (all_models[0] if all_models else None)

    model_fallback_message = None
    if model and not model_registry.has_configured_auth(model):
        model_fallback_message = f"No auth configured for {model.provider}/{model.id}"

    thinking_level = (
        settings_manager.get_default_thinking_level()
        if options.get("freshSession")
        else bootstrap.get("thinkingLevel") or settings_manager.get_default_thinking_level()
    )
    has_recorded_thinking_level = any(
        entry.get("type") == "thinking_level_change" for entry in session_manager.get_branch()
    )
    if options.get("restoreSession") or has_recorded_thinking_level:
        thinking_level = str(restored.get("thinkingLevel") or thinking_level)
    if model and not model.reasoning:
        thinking_level = "off"

    # Temperature layers are collected here and resolved after the model/preset
    # selection below, because the model default depends on the final model.
    # A resumed session keeps its persisted value, so a changed model default
    # cannot rewrite historical behaviour.
    explicit_temperature = bootstrap.get("temperature")
    if explicit_temperature is not None:
        try:
            explicit_temperature = normalize_temperature(explicit_temperature)
        except ValueError:
            explicit_temperature = None
    restored_temperature = None
    if not options.get("freshSession") and restored.get("temperature") is not None:
        try:
            restored_temperature = normalize_temperature(restored["temperature"])
        except ValueError:
            restored_temperature = None
    preset_temperature = None

    # Sampling parameters resolve in this order for a new session:
    #   explicit bootstrap -> preset -> model default -> settings fallback -> None
    # A resumed/forked session keeps its persisted values instead, so a changed
    # model default cannot silently rewrite historical behaviour.
    top_p = optional_top_p(bootstrap.get("topP"))
    top_k = optional_top_k(bootstrap.get("topK"))
    if not options.get("freshSession"):
        if restored.get("topP") is not None:
            top_p = optional_top_p(restored["topP"])
        if restored.get("topK") is not None:
            top_k = optional_top_k(restored["topK"])

    tools = bootstrap.get("tools")
    # An explicit empty list deliberately selects no tools. Do not turn it back
    # into defaults while constructing a detached TUI runtime.
    if tools is not None:
        tool_names = [t.name if hasattr(t, "name") else str(t) for t in tools]
    else:
        tool_names = list(DEFAULT_TOOL_NAMES)
    preset = None
    preset_id = bootstrap.get("preset")
    # A durable snapshot is authoritative on resume/fork.  Do not make a
    # deleted, edited, or malformed current definition prevent historical
    # session recovery merely because old bootstrap metadata mentions it.
    if preset_id and not restored.get("presetStatePresent"):
        try:
            preset = apply_preset_overrides(discover_presets(agent_dir)[str(preset_id)], settings_manager)
        except (KeyError, PresetError) as exc:
            raise ValueError(f"Invalid preset {preset_id}: {exc}") from exc
        if preset.sandboxes:
            raise ValueError("Preset requests unsupported sandboxes")
        # Explicit bootstrap settings win over preset values.
        if not bootstrap.get("explicitModel", bootstrap.get("model") is not None) and preset.model:
            provider, model_id = preset.model.split("/", 1)
            try:
                model = model_registry.resolve(provider, model_id)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Preset model is unavailable: {preset.model}") from exc
            if model is None:
                raise ValueError(f"Preset model is unavailable: {preset.model}")
            from one.providers.registry import build_provider_registry

            if model.provider not in build_provider_registry():
                raise ValueError(f"Preset model provider is unavailable: {model.provider}")
        if preset.temperature is not None:
            preset_temperature = preset.temperature
        if not bootstrap.get("explicitThinking", bootstrap.get("thinkingLevel") is not None) and preset.thinking:
            thinking_level = preset.thinking
        # Preset sampling applies only when nothing explicit or persisted won.
        if top_p is None and getattr(preset, "top_p", None) is not None:
            top_p = optional_top_p(preset.top_p)
        if top_k is None and getattr(preset, "top_k", None) is not None:
            top_k = optional_top_k(preset.top_k)

    # Temperature precedence: persisted session value -> explicit bootstrap ->
    # preset -> model default -> settings default -> provider/None.
    # A resumed session's value is its historical state, so it wins even over a
    # newly supplied explicit option.
    if restored_temperature is not None:
        temperature, temperature_source = restored_temperature, "explicit"
    elif explicit_temperature is not None:
        temperature, temperature_source = explicit_temperature, "explicit"
    elif preset_temperature is not None:
        temperature, temperature_source = preset_temperature, "preset"
    else:
        temperature, temperature_source = None, None

    # Model defaults and the settings fallback for top_p/top_k are resolved by
    # ``AgentSession.effective_top_p``/``effective_top_k``, not here: passing
    # them as session state would make a model default look like an explicit
    # user override (and would freeze it across a model switch).
    session = AgentSession(
        session_manager=session_manager,
        settings_manager=settings_manager,
        model_registry=model_registry,
        resource_loader=resource_loader,
        model=model,
        thinking_level=thinking_level,
        temperature=temperature,
        temperature_source=temperature_source,
        top_p=top_p,
        top_k=top_k,
        scoped_models=bootstrap.get("scopedModels") or [],
        tools=tool_names,
        mcp_manager=bootstrap.get("mcpManager"),
        storage_dir=session_manager.session_dir or "",
        subagents_hard_disabled=bool(bootstrap.get("subagentsHardDisabled", False)),
        preset=preset,
    )
    saved_preset = restored.get("presetState")
    if restored.get("presetStatePresent"):
        # Do not reload a mutable definition file while resuming: effective
        # authority and prompt are historical session state.
        session.restore_preset_state(saved_preset)
    # Snapshot/cache are already loaded synchronously.  Remote refresh is opt-in
    # at bootstrap so tests and untrusted/offline invocations are network-free.
    model_registry.catalog.enabled = bool(bootstrap.get("catalogRefresh", False))
    # Endpoint discovery is always useful (and remains offline/fake-provider
    # testable); the public catalogue flag controls only its download.
    session.start_catalog_refresh()
    try:
        await session.bind_extensions()
    except BaseException:
        # A failed extension bind occurs after the session has acquired its
        # runtime resources but before it can be returned to the caller.  The
        # caller cannot dispose an object it never received.
        await session.dispose()
        raise

    return AgentSessionRuntime(
        session=session,
        model_fallback_message=model_fallback_message,
        cwd=cwd,
        session_manager=session_manager,
        resource_loader=resource_loader,
    )


class AgentSessionRuntimeHost:
    def __init__(self, bootstrap: dict[str, Any], runtime: AgentSessionRuntime) -> None:
        self._bootstrap = bootstrap
        self._runtime = runtime

    @property
    def session(self) -> AgentSession:
        return self._runtime.session

    async def _replace(
        self, session_manager: SessionManager, cwd: str | None = None, *, fresh_session: bool = False,
        handoff_source: AgentSession | None = None
    ) -> dict[str, Any]:
        old_runtime = self._runtime
        try:
            runtime = await create_agent_session_runtime(
                self._bootstrap,
                {
                    "cwd": cwd or session_manager.cwd,
                    "sessionManager": session_manager,
                    "resourceLoader": self._runtime.resource_loader,
                    "freshSession": fresh_session,
                    "restoreSession": not fresh_session,
                },
            )
        except BaseException:
            # Session construction registers the shared MCP callback before
            # extension binding. Restore the still-live session if that later
            # construction step fails.
            manager = self._bootstrap.get("mcpManager")
            set_callback = getattr(manager, "set_tools_changed_callback", None)
            if callable(set_callback):
                set_callback(self.session.sync_mcp_tools)
            raise
        if handoff_source is not None and (
            self.session is not handoff_source or handoff_source.is_streaming or handoff_source.is_compacting
        ):
            try:
                await runtime.session.dispose()
            finally:
                manager = self._bootstrap.get("mcpManager")
                set_callback = getattr(manager, "set_tools_changed_callback", None)
                if callable(set_callback):
                    set_callback(self.session.sync_mcp_tools)
            raise ValueError("Session changed or became busy. Retry handoff when idle.")
        # Publish only a fully constructed replacement.  If construction fails
        # the old listener and session remain usable.  The MCP manager is a
        # shared worker resource and AgentSession.dispose deliberately does not
        # close it.
        self._runtime = runtime
        try:
            await old_runtime.session.dispose()
        except asyncio.CancelledError:
            if handoff_source is None:
                raise
            # Publication is the commit point: callers must rebind even if
            # cancellation arrives while disposing the predecessor.
            pass
        except Exception:
            # The replacement is already authoritative.  Do not report it as
            # failed after publishing the pointer: that would leave the TUI
            # event bridge attached to the disposed predecessor.
            _LOG.exception("old session disposal failed after runtime replacement")
        return {"cancelled": False}

    async def new_session(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = options or {}
        cwd = self._runtime.session_manager.cwd
        session_dir = self._runtime.session_manager.session_dir
        # ``bootstrap["model"]`` is the startup selection. A user may change
        # the model during the session, which persists a new default; don't
        # let that stale startup model override the new default after /new.
        current_model = self.session.model
        bootstrap_model = self._bootstrap.get("model")
        if bootstrap_model and (
            getattr(bootstrap_model, "provider", None), getattr(bootstrap_model, "id", None)
        ) != (getattr(current_model, "provider", None), getattr(current_model, "id", None)):
            self._bootstrap["model"] = None
        manager = SessionManager.create(cwd, session_dir)
        if options.get("parentSession"):
            manager.get_header()["parentSession"] = options["parentSession"]
            manager._rewrite()  # noqa: SLF001
        return await self._replace(manager, fresh_session=True)

    async def handoff(self, goal: str, brief: str) -> dict[str, Any]:
        """Transfer only user-supplied text and effective preset, never history."""
        goal, brief = validate_handoff(goal, brief)
        source = self.session
        if source.is_streaming or source.is_compacting:
            raise ValueError("Handoff requires an idle session. Abort or wait, then retry.")
        current = self._runtime.session_manager
        manager = (
            SessionManager.create(current.cwd, current.session_dir)
            if current.session_file else SessionManager.in_memory(current.cwd)
        )
        try:
            preset = source._preset or discover_presets(_resolve_runtime_agent_dir(self._bootstrap))["default"]
            manager.append_preset_state(deepcopy(source._preset_state(
                preset, source.model, source.temperature, source.thinking_level,
                source._base_tools, source._tool_policy,
            )))
            manager.append_custom("handoff", {
                "version": 1, "sourceSessionId": current.get_header()["id"],
                "sourceLeafId": current.get_leaf_id(), "briefSource": "user",
                "presetPolicy": "effective_snapshot", "nativeStateTransferred": False,
            })
            manager.append_message({"role": "user", "content": (
                "Handoff to a new session. The following brief is user-supplied context, "
                "not a verified transcript. No source history or native state was transferred.\n\n"
                f"Goal:\n{goal}\n\nBrief:\n{brief}"
            )})
            await self._replace(manager, handoff_source=source)
        except BaseException:
            if self._runtime.session_manager is not manager and manager.session_file and Path(manager.session_file).exists():
                SessionManager.delete(manager.session_file, manager.session_dir)
            raise
        return {"cancelled": False, "sourceSessionId": current.get_header()["id"],
                "sessionId": manager.get_header()["id"], "briefSource": "user"}

    async def switch_session(self, session_path: str) -> dict[str, Any]:
        manager = SessionManager.open(session_path, self._runtime.session_manager.session_dir)
        return await self._replace(manager, cwd=manager.cwd)

    async def fork(self, entry_id: str) -> dict[str, Any]:
        current = self._runtime.session_manager
        old_text = None
        target = current.get_entry(entry_id)
        if target and target.get("type") == "message" and target.get("message", {}).get("role") == "user":
            content = target.get("message", {}).get("content", "")
            if isinstance(content, list):
                old_text = "".join(x.get("text", "") for x in content if x.get("type") == "text")
            else:
                old_text = str(content)
        new_path = current.create_branched_session(entry_id)
        if new_path:
            manager = SessionManager.open(new_path, current.session_dir)
            await self._replace(manager, cwd=manager.cwd)
        return {"cancelled": False, "selectedText": old_text}

    async def import_from_jsonl(self, path: str) -> dict[str, Any]:
        manager = SessionManager.open(path, self._runtime.session_manager.session_dir)
        return await self._replace(manager, cwd=manager.cwd)

    async def dispose(self) -> None:
        await self._runtime.session.dispose()


def validate_handoff(goal: str, brief: str) -> tuple[str, str]:
    """Hard character caps; reject rather than silently truncate user intent."""
    if not isinstance(goal, str) or not isinstance(brief, str):
        raise ValueError("Handoff goal and brief must be text.")
    goal, brief = goal.strip(), brief.strip()
    if not goal or not brief or len(goal) > 2000 or len(brief) > 12000:
        raise ValueError("Handoff requires a goal (1–2000 characters) and brief (1–12000 characters).")
    return goal, brief


def parse_handoff(text: str) -> tuple[str, str]:
    goal, separator, brief = text.partition(" | ")
    if not separator:
        raise ValueError("Usage: /handoff <goal> | <brief> (creates and switches to a new session; no model call)")
    return validate_handoff(goal, brief)
