# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

from one.config import APP_NAME, ENV_AGENT_DIR, VERSION, get_agent_dir, get_models_path
from one.core.agent_runtime_facade import AgentRuntimeFacade
from one.core.agent_session_runtime import AgentSessionRuntimeHost, create_agent_session_runtime
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.persistence import ensure_private_dir, load_json_text_safe
from one.core.session_manager import SessionManager, get_default_session_dir
from one.core.settings_manager import SettingsManager, parse_config_value_text
from one.core.temperature import temperature_for_mode
from one.core.threaded_agent_runtime import RuntimeBootstrapSpec
from one.core.tui_runtime_host import TUI_COMMANDS, TuiBootstrap, create_tui_runtime
from one.mcp import McpManager
from one.modes import InteractiveMode, TuiMode, run_print_mode, run_rpc_mode, run_run_mode
from one.resources.default_skill_installer import install_default_skills
from one.resources.resource_loader import DefaultResourceLoader
from one.tools.index import DEFAULT_TOOL_NAMES, all_tools

from .args import parse_args, print_help


def _apply_control_overrides(
    session: Any,
    approval: bool | None,
    autonomous: bool | None,
    approval_callback: Any = None,
    *,
    close_reason: str = "Tool approval disabled",
) -> None:
    """Apply per-run axis overrides without persisting them.

    ``None`` keeps configuration-derived state.  The approval transport is only
    bound when approval is on, and removing it never flips the autonomy axis.
    """
    if approval is not None:
        session.set_tool_approval_enabled(bool(approval), reason=close_reason)
    # Bind only when the effective gate is armed; ``None`` follows the
    # settings-derived axis already applied at construction.
    effective_approval = bool(getattr(session, "tool_approval_enabled", False))
    if effective_approval and approval_callback is not None:
        bind = getattr(session, "bind_approval_callback", None)
        if callable(bind):
            bind(approval_callback)
    elif not effective_approval:
        bind = getattr(session, "bind_approval_callback", None)
        if callable(bind):
            bind(None)
    if autonomous is not None:
        session.set_agent_autonomous(bool(autonomous))


def _parse_params(raw: list[str]) -> tuple[dict[str, str], list[str]]:
    """Parse --param name=value pairs into a dict; returns (params, errors)."""
    params: dict[str, str] = {}
    errors: list[str] = []
    for p in raw:
        if "=" not in p:
            errors.append(f"Invalid --param (expected name=value): {p}")
            continue
        name, value = p.split("=", 1)
        name = name.strip()
        if not name:
            errors.append(f"Invalid --param (empty name): {p}")
            continue
        params[name] = value
    return params, errors


def _expand_file_tokens(tokens: list[str], params: dict[str, str]) -> tuple[list[str], list[str]]:
    """Expand @file tokens: replace each with the file content, applying
    {{name}} parameter substitution. Returns (expanded, errors)."""
    out: list[str] = []
    errors: list[str] = []
    for tok in tokens:
        if not tok.startswith("@"):
            out.append(tok)
            continue
        path = Path(tok[1:]).expanduser()
        if not path.is_file():
            errors.append(f"File not found: {tok}")
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as e:
            errors.append(f"Cannot read {tok}: {e}")
            continue
        for name, value in params.items():
            content = content.replace("{{" + name + "}}", value)
        out.append(content)
    return out, errors


def _resolve_default_mode(cwd: str, agent_dir: str) -> tuple[str, list[tuple[str, Exception]]]:
    """Read only the setting needed for early TUI dispatch.

    This deliberately mirrors ``SettingsManager.merged()`` precedence without
    constructing a settings object on Textual's loop: project settings override
    global settings, and malformed/non-object files are ignored as the manager
    does.  The worker creates the authoritative SettingsManager later.
    """
    value: Any = "tui"
    errors: list[tuple[str, Exception]] = []
    for scope, path in (
        ("global", Path(agent_dir) / "settings.json"),
        ("project", Path(cwd) / ".one" / "settings.json"),
    ):
        if not path.exists():
            continue
        data, error = load_json_text_safe(path)
        if error is not None:
            errors.append((scope, error))
            continue
        if not isinstance(data, dict):
            errors.append((scope, ValueError(f"{scope} settings is not a JSON object")))
            continue
        if "defaultMode" in data:
            value = data["defaultMode"]
    mode = str(value or "tui").lower()
    return (mode if mode in {"tui", "cli"} else "tui"), errors


async def _run(argv: list[str]) -> int:
    parsed = parse_args(argv)
    if parsed.command == "doctor":
        from one.core.doctor.cli import run_doctor

        return run_doctor(parsed.command_args)

    if parsed.errors:
        for err in parsed.errors:
            print(err)
        return 2

    params, param_errors = _parse_params(parsed.params)
    if param_errors:
        for err in param_errors:
            print(err)
        return 2

    expanded_messages, file_errors = _expand_file_tokens(parsed.messages, params)
    if file_errors:
        for err in file_errors:
            print(err)
        return 2
    parsed.messages = expanded_messages

    if parsed.run_task and parsed.run_task.startswith("@"):
        expanded_task, task_errors = _expand_file_tokens([parsed.run_task], params)
        if task_errors:
            for err in task_errors:
                print(err)
            return 2
        parsed.run_task = expanded_task[0]

    if parsed.version:
        print(VERSION)
        return 0

    if parsed.help:
        print_help()
        return 0

    if parsed.offline:
        os.environ[f"{APP_NAME.upper()}_OFFLINE"] = "1"
    if parsed.llama_cpp_url:
        os.environ["LLAMA_CPP_BASE_URL"] = parsed.llama_cpp_url
    if parsed.ollama_url:
        os.environ["OLLAMA_BASE_URL"] = parsed.ollama_url
    if parsed.strata_url:
        os.environ["STRATA_BASE_URL"] = parsed.strata_url

    cwd = str(Path.cwd())
    fallback_agent_dir_path = Path(cwd) / ".one" / "agent"
    agent_dir_path = Path(get_agent_dir())
    try:
        ensure_private_dir(agent_dir_path)
        # Validate writability; existing read-only dirs can pass mkdir(exist_ok=True).
        probe = agent_dir_path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
    except OSError:
        # Fallback for read-only home or sandboxed environments.
        agent_dir_path = fallback_agent_dir_path
        ensure_private_dir(agent_dir_path)
    # Keep config path resolution consistent for this process.
    os.environ[ENV_AGENT_DIR] = str(agent_dir_path)
    agent_dir = str(agent_dir_path)

    # Fail command-line selection before creating providers, sessions, or a TUI
    # worker. Runtime callers still validate again for non-CLI entry points.
    if parsed.preset:
        from one.core.presets import PresetError, discover_presets

        try:
            preset = discover_presets(agent_dir).get(parsed.preset)
            if preset is None:
                raise PresetError(f"Unknown preset: {parsed.preset}")
            if preset.sandboxes:
                raise PresetError("Preset requests unsupported sandboxes")
        except PresetError as exc:
            print(f"Invalid preset: {exc}")
            return 2

    # TUI is a separate application boundary: do not create settings, auth,
    # registry, resources, MCP, a session, or a runtime on Textual's loop.
    # Commands which are inherently CLI-only (model listing/export/etc.) retain
    # their established legacy dispatch below.
    # Resolve an omitted mode before the legacy startup objects are created.
    # Explicit modes remain authoritative; bare invocation follows the same
    # global-then-project settings precedence as SettingsManager.
    effective_mode = parsed.mode
    mode_errors: list[tuple[str, Exception]] = []
    if effective_mode is None:
        effective_mode, mode_errors = _resolve_default_mode(cwd, agent_dir)

    if (
        effective_mode == "tui"
        and not parsed.command
        and not parsed.print_mode
        and parsed.list_models is None
        and not parsed.export
    ):
        import sys as _sys

        for scope, exc in mode_errors:
            print(f"[warn] {scope} config load error: {type(exc).__name__}: {exc}", file=_sys.stderr)
        if _sys.stdin.isatty() and _sys.stdout.isatty():
            from one.core.doctor.startup import startup_hints

            try:
                hints = await asyncio.to_thread(
                    startup_hints, cwd, agent_dir, explicit_selection=bool(parsed.provider or parsed.model)
                )
            except Exception:
                # Diagnostics must not prevent TUI startup or expose file data.
                hints = ("Startup readiness could not be checked; run `one doctor --check`.",)
            for hint in hints:
                print(f"[hint] {hint}", file=_sys.stderr)
        tui_bootstrap = TuiBootstrap(
            cwd=cwd,
            agent_dir=agent_dir,
            session_path=parsed.session,
            session_dir=parsed.session_dir,
            provider=parsed.provider,
            model=parsed.model,
            api_key=parsed.api_key,
            thinking=parsed.thinking,
            temperature=parsed.temperature,
            temperature_mode=parsed.temperature_mode,
            tools=tuple(parsed.tools or ()),
            no_tools=parsed.no_tools,
            no_session=parsed.no_session,
            no_mcp=parsed.no_mcp,
            no_subagents=parsed.no_subagents,
            no_bash_output=parsed.no_bash_output,
            cooperation=parsed.cooperation,
            tool_approval=parsed.confirm_tools,
            agent_autonomous=parsed.autonomous,
            continue_session=parsed.continue_session,
            resume=parsed.resume,
            fork=parsed.fork,
            scoped_models=tuple(parsed.models or ()),
            extensions=tuple(parsed.extensions),
            skills=tuple(parsed.skills),
            prompt_templates=tuple(parsed.prompt_templates),
            themes=tuple(parsed.themes),
            no_extensions=parsed.no_extensions,
            no_skills=parsed.no_skills,
            no_prompt_templates=parsed.no_prompt_templates,
            no_themes=parsed.no_themes,
            system_prompt=parsed.system_prompt,
            append_system_prompt=parsed.append_system_prompt,
            preset=parsed.preset,
            initial_image_paths=tuple(parsed.image_paths),
        )
        facade = AgentRuntimeFacade(
            RuntimeBootstrapSpec(cwd=cwd, agent_dir=agent_dir),
            lambda _spec: create_tui_runtime(tui_bootstrap),
            command_allowlist=TUI_COMMANDS,
        )
        tui = TuiMode(facade, {"verbose": parsed.verbose, "cooperation": parsed.cooperation})
        await tui.run()
        return 0

    # Best effort only: a failed default-skill copy must not block startup.
    import sys as _sys

    for diagnostic in install_default_skills(agent_dir_path, cwd):
        print(f"[warn] {diagnostic}", file=_sys.stderr)

    settings = SettingsManager.create(cwd, agent_dir)
    auth = AuthStorage.create()
    registry = ModelRegistry.create(auth, get_models_path())

    # Emit safe startup warnings for collected load errors to stderr.
    for source in (settings, auth, registry):
        for err in source.drain_errors():
            scope = err.get("scope", "unknown")
            exc = err.get("error")
            msg = str(exc) if exc else ""
            # Never leak file contents or credentials.
            print(f"[warn] {scope} config load error: {type(exc).__name__}: {msg}", file=_sys.stderr)

    if parsed.mode is None:
        # ``effective_mode`` was resolved without creating a live settings
        # object for the TUI path. Reuse it here so the two dispatches agree.
        parsed.mode = effective_mode
    if parsed.no_bash_output:
        settings.set_bash_show_output(False, persist=False)

    if parsed.command:
        cmd = parsed.command
        args = parsed.command_args
        if cmd == "list":
            print(json.dumps({"packages": settings.get_packages()}, ensure_ascii=False, indent=2))
            return 0
        if cmd == "install":
            if len(args) != 1:
                print("Usage: one install <path-to-extension>")
                return 2
            source = Path(args[0].strip()).expanduser()
            if not source.exists():
                print(f"Source not found: {source}")
                return 1
            extensions_dir = Path(agent_dir) / "extensions"
            extensions_dir.mkdir(parents=True, exist_ok=True)
            name = source.name
            target = extensions_dir / name
            if target.exists():
                print(f"Package already installed: {name}")
                return 0
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
            packages = settings.get_packages()
            if name not in packages:
                packages.append(name)
                settings.set_packages(packages)
            print(f"Installed package: {name} -> {target}")
            return 0
        if cmd == "remove":
            if len(args) != 1:
                print("Usage: one remove <package>")
                return 2
            package = args[0].strip()
            if not package:
                print("Package name cannot be empty")
                return 2
            current = settings.get_packages()
            if package not in current:
                print(f"Package not installed: {package}")
                return 1
            packages = [p for p in current if p != package]
            settings.set_packages(packages)
            ext = Path(agent_dir) / "extensions" / package
            if ext.is_dir():
                shutil.rmtree(ext)
                print(f"Removed package: {package}")
            elif ext.exists():
                ext.unlink()
                print(f"Removed package: {package}")
            else:
                print(f"Removed package reference: {package}")
            return 0
        if cmd == "update":
            if len(args) > 1:
                print("Usage: one update [package]")
                return 2
            extensions_dir = Path(agent_dir) / "extensions"
            on_disk = {p.name for p in extensions_dir.iterdir()} if extensions_dir.is_dir() else set()
            installed = set(settings.get_packages())
            if args:
                target = args[0].strip()
                if target not in installed:
                    print(f"Package not installed: {target}")
                    return 1
                if target not in on_disk:
                    print(f"Package files missing on disk: {target}")
                    return 1
                print(f"Package up to date: {target}")
                return 0
            # No argument: sync the manifest with what is actually on disk.
            pruned = sorted(installed - on_disk)
            added = sorted(on_disk - installed)
            settings.set_packages(sorted(on_disk))
            if added and pruned:
                print(f"Added package reference(s): {', '.join(added)}")
                print(f"Pruned missing package reference(s): {', '.join(pruned)}")
            elif added:
                print(f"Added package reference(s): {', '.join(added)}")
            elif pruned:
                print(f"Pruned missing package reference(s): {', '.join(pruned)}")
            else:
                print(f"Packages up to date: {len(on_disk)} installed")
            return 0
        if cmd == "run":
            # run_task already correctly set by parse_args (flags extracted).
            # fall through to the normal runtime setup below.
            pass

        if cmd == "config":
            if not args:
                print(json.dumps(settings.get_global_settings(), ensure_ascii=False, indent=2))
                return 0
            if len(args) == 1:
                cur: object = settings.merged()
                for part in args[0].split("."):
                    if isinstance(cur, dict):
                        cur = cur.get(part)  # type: ignore[assignment]
                    else:
                        cur = None
                if cur is None:
                    print(f"Config key not found: {args[0]}")
                    return 1
                print(json.dumps({"key": args[0], "value": cur}, ensure_ascii=False, indent=2))
                return 0
            # ``--`` survives in command_args (the shared parser consumed its own
            # end-of-options marker), so join the value tokens after it: a value
            # that starts with ``-`` reaches the validator as a number instead of
            # the string ``"-- -5"``.
            value_args = args[1:]
            if value_args and value_args[0] == "--":
                value_args = value_args[1:]
            if not value_args:
                print(f"Usage: one config <key> <jsonValue> (missing value for {args[0]})")
                return 2
            raw = " ".join(value_args)
            try:
                # One shared raw-value rule for CLI, TUI and interactive
                # (`settings_manager.parse_config_value_text`): JSON first, and
                # text that is not JSON only for a key whose default is a string.
                val: object = parse_config_value_text(settings, args[0], raw)
            except ValueError as e:
                print(str(e))
                return 2
            try:
                scope = settings.set_config_value(args[0], val)
            except ValueError as e:
                print(str(e))
                return 2
            print(f"Updated config: {args[0]} ({scope} settings)")
            return 0

    if parsed.api_key and parsed.model:
        provider = parsed.provider
        model_id = parsed.model
        if "/" in parsed.model and not provider:
            provider, model_id = parsed.model.split("/", 1)
        provider = provider or settings.get_default_provider() or "openai"
        auth.set_runtime_api_key(provider, parsed.api_key)

    if parsed.list_models is not None:
        needle = parsed.list_models if isinstance(parsed.list_models, str) else None
        models = registry.all()
        if needle:
            n = needle.lower()
            models = [m for m in models if n in f"{m.provider}/{m.id}".lower()]
        for m in models:
            print(f"{m.provider}/{m.id}")
        return 0

    if parsed.export:
        manager = SessionManager.open(parsed.export)
        from one.core.agent_session import AgentSession

        loader = DefaultResourceLoader(cwd=manager.cwd, agent_dir=agent_dir, settings_manager=settings)
        await loader.reload()
        model = registry.all()[0] if registry.all() else None
        session = AgentSession(manager, settings, registry, loader, model, settings.get_default_thinking_level())
        if parsed.export_format == "jsonl":
            path = session.export_to_jsonl(parsed.messages[0] if parsed.messages else None)
        else:
            path = await session.export_to_html(parsed.messages[0] if parsed.messages else None)
        print(f"Exported to: {path}")
        return 0

    loader = DefaultResourceLoader(
        cwd=cwd,
        agent_dir=agent_dir,
        settings_manager=settings,
        additional_extension_paths=parsed.extensions,
        additional_skill_paths=parsed.skills,
        additional_prompt_template_paths=parsed.prompt_templates,
        additional_theme_paths=parsed.themes,
        no_extensions=parsed.no_extensions or parsed.preset in {"readonly", "explore"},
        no_skills=parsed.no_skills,
        no_prompt_templates=parsed.no_prompt_templates,
        no_themes=parsed.no_themes,
        system_prompt=parsed.system_prompt,
        append_system_prompt=parsed.append_system_prompt,
    )
    await loader.reload()

    mcp_manager = None
    if not parsed.no_mcp:
        mcp_manager = McpManager.create(settings)
        await mcp_manager.start()
        for err in mcp_manager.errors():
            print(f"[mcp] {err}")

    configured_session_dir = parsed.session_dir or settings.get_session_dir()
    if configured_session_dir:
        try:
            sd_path = Path(configured_session_dir)
            ensure_private_dir(sd_path)
            probe = sd_path / ".write_probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink(missing_ok=True)
            session_dir = str(sd_path)
        except OSError:
            session_dir = get_default_session_dir(cwd, agent_dir)
    else:
        session_dir = get_default_session_dir(cwd, agent_dir)
    if parsed.no_session:
        session_manager = SessionManager.in_memory(cwd)
    elif parsed.session:
        session_manager = SessionManager.open(parsed.session, session_dir)
    elif parsed.continue_session or parsed.resume:
        try:
            session_manager = SessionManager.continue_recent(cwd, session_dir)
        except Exception:
            print("No session to continue/resume.")
            return 1
    elif parsed.fork:
        source = parsed.fork
        if "/" not in source and "\\" not in source and not source.endswith(".jsonl"):
            local = [s for s in SessionManager.list(cwd, session_dir) if s.id.startswith(source)]
            if local:
                source = local[0].path
            else:
                global_match = [s for s in SessionManager.list_all() if s.id.startswith(source)]
                if not global_match:
                    raise SystemExit(f"No session found matching '{parsed.fork}'")
                source = global_match[0].path
        session_manager = SessionManager.fork_from(source, cwd, session_dir)
    else:
        session_manager = SessionManager.create(cwd, session_dir)

    model = None
    if parsed.model:
        if "/" in parsed.model and not parsed.provider:
            p, m = parsed.model.split("/", 1)
            model = registry.resolve(p, m, allow_dynamic=True)
        else:
            provider = parsed.provider or settings.get_default_provider() or "openai"
            model = registry.resolve(provider, parsed.model, allow_dynamic=True)
    if not model:
        model = registry.select_default(
            settings.get_default_provider(),
            settings.get_default_model(),
        )

    tool_names = list(DEFAULT_TOOL_NAMES)
    if parsed.no_tools:
        tool_names = parsed.tools or []
    elif parsed.tools:
        tool_names = parsed.tools

    if parsed.no_subagents:
        tool_names = [t for t in tool_names if t != "spawn_subagent"]

    bad_tools = [t for t in tool_names if t not in all_tools]
    if bad_tools:
        print(f"Unknown tools: {', '.join(bad_tools)}")
        return 2

    scoped_models = []
    if parsed.models:
        for item in parsed.models:
            model_part, thinking_part = (item.split(":", 1) + [None])[:2] if ":" in item else (item, None)
            if "/" in model_part:
                provider, mid = model_part.split("/", 1)
                m = registry.find(provider, mid)
                if m:
                    scoped_models.append({"model": m, "thinkingLevel": thinking_part})
            else:
                candidates = [m for m in registry.all() if model_part.lower() in m.id.lower()]
                if candidates:
                    scoped_models.append({"model": candidates[0], "thinkingLevel": thinking_part})

    bootstrap = {
        "agentDir": agent_dir,
        "authStorage": auth,
        "modelRegistry": registry,
        "settingsManager": settings,
        "resourceLoader": loader,
        # Defaults must remain distinguishable from command-line overrides so a
        # selected preset can supply omitted settings.
        "model": model if parsed.model else None,
        "provider": parsed.provider,
        "thinkingLevel": parsed.thinking,
        "temperature": parsed.temperature if parsed.temperature is not None else (temperature_for_mode(parsed.temperature_mode) if parsed.temperature_mode else None),
        "explicitModel": bool(parsed.model or parsed.provider),
        "explicitThinking": parsed.thinking is not None,
        "explicitTemperature": parsed.temperature is not None or parsed.temperature_mode is not None,
        "scopedModels": scoped_models,
        "tools": [all_tools[t] for t in tool_names],
        "subagentsHardDisabled": parsed.no_subagents,
        "mcpManager": mcp_manager,
        "catalogRefresh": os.getenv("ONE_CATALOG_REFRESH", "1").lower() not in {"0", "false", "off"},
        "preset": parsed.preset,
    }

    try:
        runtime = await create_agent_session_runtime(
            bootstrap,
            {
                "cwd": session_manager.cwd,
                "sessionManager": session_manager,
                "resourceLoader": loader,
            },
        )
    except ValueError as exc:
        print(str(exc))
        if mcp_manager is not None:
            await mcp_manager.close()
        return 2
    host = AgentSessionRuntimeHost(bootstrap, runtime)

    # ── Import image paths into content-addressed blobs ──────────────────────
    # Uses the session's storage dir (blobs/ subdirectory).  Only runs when
    # image_paths are present.  Source paths are NOT persisted — only the
    # content-addressed blob hash and MIME survive in session events.
    image_refs: list[dict[str, Any]] | None = None
    if parsed.image_paths:
        try:
            from one.core.attachments import (
                AttachmentInput,
                AttachmentValidationError,
                count_attachments,
                import_image,
            )

            count_attachments([AttachmentInput(path=p) for p in parsed.image_paths])
            storage_dir = getattr(host.session, "_storage_dir", "") or session_manager.session_dir or ""
            image_refs = [
                import_image(storage_dir, p).__dict__
                for p in parsed.image_paths
            ]
        except AttachmentValidationError as e:
            print(f"Invalid image: {e}")
            await host.dispose()
            if mcp_manager is not None:
                await mcp_manager.close()
            return 2
        except Exception as e:  # noqa: BLE001
            print(f"Image import error: {e}")
            await host.dispose()
            if mcp_manager is not None:
                await mcp_manager.close()
            return 2

    try:
        # Startup banner (version shown once at launch).
        # Suppress when --json is used to keep stdout clean for JSON parsing.
        if not settings.get_quiet_startup() and not parsed.json_output and parsed.mode != "rpc":
            print(f"one v{VERSION}", flush=True)

        if parsed.command == "run":
            _apply_control_overrides(
                host.session, parsed.confirm_tools, parsed.autonomous, _headless_approval_prompt
            )
            return await run_run_mode(
                host,
                {
                    "task": parsed.run_task,
                    "resume": parsed.resume,
                    "json": parsed.json_output,
                    "answer_file": parsed.answer_file,
                    "steer_file": parsed.steer_file,
                    "agentDir": agent_dir,
                    "images": image_refs,
                    "autonomous": parsed.autonomous,
                },
            )

        if parsed.print_mode or parsed.mode in {"text", "json"}:
            # These modes have no interactive answer or approval channel.
            # Approval is fail-closed (see run_print_mode) and never silently
            # granted; per-run axes are applied here, but validation already
            # rejected --no-autonomous for this mode.
            _apply_control_overrides(host.session, parsed.confirm_tools, parsed.autonomous)
            code = await run_print_mode(
                host,
                {
                    "mode": parsed.mode or "text",
                    "messages": parsed.messages,
                    "initialMessage": None,
                    "images": image_refs,
                },
            )
            return code

        if parsed.mode == "rpc":
            _apply_control_overrides(
                host.session, parsed.confirm_tools, parsed.autonomous
            )
            await run_rpc_mode(host, initial_images=image_refs)
            return 0

        if parsed.mode == "tui":
            tui = TuiMode(
                host,
                {
                    "verbose": parsed.verbose,
                    "theme": settings.get_theme(),
                    "cooperation": parsed.cooperation,
                    "tool_approval": parsed.confirm_tools,
                    "agent_autonomous": parsed.autonomous,
                },
            )
            await tui.run()
            return 0

        _apply_control_overrides(
            host.session, parsed.confirm_tools, parsed.autonomous, None
        )
        interactive = InteractiveMode(
            host,
            {
                "verbose": parsed.verbose,
                "cooperation": parsed.cooperation,
                "tool_approval": parsed.confirm_tools,
                "agent_autonomous": parsed.autonomous,
            },
        )
        await interactive.run()
        return 0
    finally:
        # Abort the session first (cancels in-flight provider calls,
        # tool tasks, and bash subprocesses) before disposing host and
        # closing MCP — this prevents transports from outliving the loop.
        try:
            await host.session.abort()
        except Exception:
            pass
        # Dispose the session runtime and close MCP to free all resources
        # even when the mode path returns early.
        if mcp_manager is not None:
            await mcp_manager.close()
        await host.dispose()


async def _headless_approval_prompt(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
    """Cooperation gate for headless runs: ask on stdin, default deny on EOF."""
    import sys

    # The approval channel must never corrupt a machine-readable stdout
    # contract (`one run --json`, pipelines).  Prompts go to stderr.
    print(
        f"\n[approval] Approve {tool_name}? args={json.dumps(args, ensure_ascii=False)[:300]}",
        file=sys.stderr,
    )
    print(
        "[approval] y = approve, n = reject (optionally add a reason, e.g. 'n: reason')",
        file=sys.stderr,
    )
    sys.stderr.flush()
    try:
        line = (await asyncio.to_thread(sys.stdin.readline)).strip()
    except Exception:
        line = ""
    if not line:
        return (False, "No answer (EOF) - rejected")
    if line.lower().startswith("y"):
        return (True, "")
    reason = line[2:].strip() if line.lower().startswith("n") else line
    return (False, reason or "Rejected by user")


def run() -> None:
    import sys

    raise SystemExit(asyncio.run(_run(sys.argv[1:])))


if __name__ == "__main__":
    run()
