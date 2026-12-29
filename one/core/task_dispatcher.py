"""Shared subagent creation and Task DAG attempt dispatch.

This module is the single place that resolves a ``spawn_subagent`` request
(preset/model/tools/MCP policy, depth/concurrency limits) and constructs a
child ``AgentSession``.  Both the public ``spawn_subagent`` tool and the Task
DAG executor go through it, so there is no second subagent implementation.

Task DAG attempts additionally:
- register the execution node in the existing ``RunContext`` and record the
  ``run_node_id`` + ``session_id`` on ``TaskAttempt`` (no task-to-task edges
  ever enter ``RunContext``);
- enforce the existing runtime concurrency/deadline/budget limits;
- emit additive ``task_*`` events and return a bounded ``TaskResult``.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from one.core.presets import PresetDefinition, PresetError, apply_preset_overrides, discover_presets
from one.core.run_context import NodeState
from one.core.session_manager import SessionManager
from one.core.subagent_policy import SubagentPolicy, SubagentPolicyError
from one.core.task_graph import (
    MAX_TOOLS_PER_TASK,
    TaskNode,
    TaskResult,
    bounded_redacted,
)
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.temperature import normalize_temperature, temperature_for_mode
from one.core.tool_policy import RESERVED_READONLY_POLICIES, ToolPolicy
from one.tools.index import all_tools

#: Maximum characters of a task prompt passed to a child session.
MAX_TASK_PROMPT_CHARS = 8000
#: How long a cancelled attempt waits for its child lifecycle to abort and join.
_CANCEL_JOIN_TIMEOUT_SEC = 5.0


@dataclass(slots=True)
class SpawnSpec:
    """Validated, resolved inputs for creating one or more child sessions."""

    tasks: list[str] | None
    task: str
    model: Any
    tools: list[str]
    depth: int
    temperature: float | None
    temperature_source: str | None
    thinking_level: str | None
    timeout_sec: int | None
    preset: PresetDefinition | None
    mcp_server_ceiling: frozenset[str] | None
    unavailable_error: str | None = None
    # T120/D-009: model provenance (never a requirement to set model explicitly)
    requested_model: str | None = None
    effective_model: str | None = None
    model_source: str = "session_default"


def _delegated_servers(parent: Any, requested: frozenset[str] | None) -> frozenset[str] | None:
    return parent._delegated_mcp_servers(requested)  # noqa: SLF001


def resolve_spawn(parent: Any, args: dict[str, Any], timeout_sec: int | None = None) -> SpawnSpec:
    """Validate and resolve a spawn_subagent request (shared by tool + DAG).

    Admission goes through the same central ``SubagentPolicy`` as the DAG
    scheduler, so ``--no-subagents``, the global setting and a run override
    have identical meaning for both paths.
    """
    SubagentPolicy.from_session(parent).require()
    if timeout_sec is None and args.get("timeout") is not None:
        # T108: task_spawn_args() carries node.timeoutSec as args["timeout"].
        # Without this the per-task timeout was silently dropped and an attempt
        # could outlive its timeoutSec indefinitely.
        raw_timeout = args.get("timeout")
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            raise RuntimeError("'timeout' must be a non-negative integer number of seconds")
        if raw_timeout < 0 or raw_timeout > 86400:
            raise RuntimeError("'timeout' must be between 0 and 86400 seconds")
        timeout_sec = int(raw_timeout)
    task = str(args.get("task") or "").strip()
    tasks = args.get("tasks")
    if tasks is not None:
        if not isinstance(tasks, list):
            raise RuntimeError("'tasks' must be a list of task strings")
        validated: list[str] = []
        for idx, item in enumerate(tasks):
            if not isinstance(item, str):
                raise RuntimeError(f"tasks[{idx}] must be a string, got {item.__class__.__name__}")
            stripped = item.strip()
            if stripped:
                validated.append(stripped)
        tasks = validated
    if task and tasks:
        raise RuntimeError("Provide either 'task' or 'tasks', not both")
    if not task and not tasks:
        raise RuntimeError("spawn_subagent requires 'task' or 'tasks'")

    requested_servers = None
    if "mcp_servers" in args:
        servers = args["mcp_servers"]
        if not isinstance(servers, list) or not all(isinstance(x, str) and x.strip() for x in servers):
            raise RuntimeError("'mcp_servers' must be a list of non-empty server names")
        known_servers: set[str] = set()
        manager = parent._mcp_manager  # noqa: SLF001
        if manager is not None:
            status = getattr(manager, "server_status", None)
            if callable(status):
                known_servers.update(row["name"] for row in status())
            known_servers.update(t.server for t in manager.tools())
        unknown = set(servers) - known_servers
        if unknown:
            raise RuntimeError("Unknown MCP servers: " + ", ".join(sorted(unknown)))
        requested_servers = frozenset(servers)
    child_servers = _delegated_servers(parent, requested_servers)

    model_spec = str(args.get("model") or "").strip() or None
    preset: PresetDefinition | None = None
    preset_tools: list[str] | None = None
    preset_id = args.get("preset")
    if preset_id is not None:
        if not isinstance(preset_id, str) or not preset_id:
            raise RuntimeError("'preset' must be a non-empty preset id")
        try:
            preset = apply_preset_overrides(
                discover_presets(getattr(parent.resource_loader, "agent_dir", None))[preset_id],
                parent.settings_manager,
            )
        except (KeyError, PresetError) as exc:
            raise RuntimeError(f"Invalid preset {preset_id}: {exc}") from exc
        if preset.sandboxes:
            raise RuntimeError("Preset requests unsupported sandboxes")
        preset_tools, child_policy = parent._resolve_preset_tools(  # noqa: SLF001
            preset, list(parent._active_tools), parent._tool_policy  # noqa: SLF001
        )
        if preset.mcp_servers is not None or preset.tools == ("*",):
            preset_tools += [name for name in parent._active_tools if name not in all_tools  # noqa: SLF001
                             and child_policy.permits(name)
                             and parent._mcp_server_permits(name, preset=preset)]  # noqa: SLF001
    if args.get("temperature") is not None:
        child_temperature = normalize_temperature(args["temperature"])
        child_temperature_source = "explicit"
    elif args.get("temperatureMode") is not None:
        child_temperature = temperature_for_mode(args["temperatureMode"])
        child_temperature_source = "explicit"
    else:
        child_temperature = parent.effective_temperature
        child_temperature_source = parent.temperature_source
    tool_names = args.get("tools")
    if tool_names is not None:
        if not isinstance(tool_names, list) or not all(isinstance(t, str) for t in tool_names):
            raise RuntimeError("'tools' must be a list of tool names")
        active_mcp_tools = {
            name for name in parent._active_tools  # noqa: SLF001
            if parent._mcp_manager is not None and parent._mcp_manager.has_tool(name)  # noqa: SLF001
        }
        bad = [t for t in tool_names if t not in all_tools and t not in active_mcp_tools]
        if bad:
            raise RuntimeError(f"Unknown tools: {', '.join(bad)}")

    max_concurrent = parent.settings_manager.get_subagents_max_concurrent()
    max_depth = parent.settings_manager.get_subagents_max_depth()
    depth = parent._subagent_depth()  # noqa: SLF001
    if depth >= max_depth:
        raise RuntimeError(f"Subagent depth limit reached ({max_depth})")
    if tasks and len(tasks) > max_concurrent:
        raise RuntimeError(f"Too many parallel subagents: {len(tasks)} > maxConcurrent {max_concurrent}")

    sub_model = parent.model
    requested_model = model_spec or (preset.model if preset else None)
    model_source = "task" if model_spec else ("preset" if preset and preset.model else "session_default")
    if requested_model:
        try:
            if model_spec and "/" not in model_spec:
                if parent.model is None:
                    raise ValueError("no parent model is selected")
                provider_name, model_id = parent.model.provider, model_spec
            else:
                provider_name, model_id = parent._parse_subagent_model(requested_model)  # noqa: SLF001
            sub_model = parent.model_registry.resolve(provider_name, model_id, allow_dynamic=True)
        except (KeyError, TypeError, ValueError):
            label = "Preset model" if preset and not model_spec else "Model"
            return SpawnSpec(tasks, task, None, [], depth, child_temperature, child_temperature_source,
                             None, timeout_sec, preset, child_servers,
                             unavailable_error=f"{label} is invalid: {requested_model}")
        if sub_model is None:
            return SpawnSpec(tasks, task, None, [], depth, child_temperature, child_temperature_source,
                             None, timeout_sec, preset, child_servers,
                             unavailable_error=f"Model is unavailable: {requested_model}")
    if sub_model is None:
        return SpawnSpec(tasks, task, None, [], depth, child_temperature, child_temperature_source,
                         None, timeout_sec, preset, child_servers,
                         unavailable_error="No model is selected for the subagent")
    if sub_model.provider not in parent.providers:
        return SpawnSpec(tasks, task, None, [], depth, child_temperature, child_temperature_source,
                         None, timeout_sec, preset, child_servers,
                         unavailable_error=(
                             f"Provider '{sub_model.provider}' is not available for model '{sub_model.id}'"
                         ))
    if preset and preset.temperature is not None and args.get("temperature") is None and args.get("temperatureMode") is None:
        child_temperature = preset.temperature
        child_temperature_source = "preset"
    child_thinking = preset.thinking if preset and preset.thinking is not None else parent.thinking_level

    inherited_tools = parent._active_tools  # noqa: SLF001
    if tool_names is None and preset_tools is not None:
        inherited_tools = preset_tools
    parent_tools = set(parent._model_visible_tools())  # noqa: SLF001
    child_policy = parent._tool_policy.intersect(  # noqa: SLF001
        RESERVED_READONLY_POLICIES.get(preset.id) if preset else None
    )
    sub_tools = [name for name in dict.fromkeys(tool_names if tool_names is not None else inherited_tools)
                 if name in parent_tools and child_policy.permits(name)
                 and parent._mcp_server_permits(name, child_servers, preset=preset)]  # noqa: SLF001
    if tool_names is not None:
        if len(tool_names) == 0:
            raise RuntimeError(
                "The 'tools' parameter must not be an empty list — "
                "omit it to inherit the parent's tools, or include at "
                "least 'finish' to allow the subagent to complete."
            )
    if "finish" not in sub_tools:
        if not child_policy.permits("finish"):
            raise RuntimeError("Parent tool policy does not permit finish for a subagent")
        sub_tools.append("finish")
    if tool_names is not None and (preset is not None or parent._preset is not None):  # noqa: SLF001
        from dataclasses import replace

        preset = replace(preset or parent._preset, tools=tuple(sub_tools))  # noqa: SLF001
    return SpawnSpec(
        tasks, task, sub_model, sub_tools, depth, child_temperature,
        child_temperature_source, child_thinking, timeout_sec, preset, child_servers,
        requested_model=requested_model,
        effective_model=(f"{sub_model.provider}/{sub_model.id}" if sub_model is not None else None),
        model_source=model_source,
    )


def create_child_session(
    parent: Any,
    *,
    manager: SessionManager,
    sub_model: Any,
    sub_tools: list[str],
    depth: int,
    temperature: float | None = None,
    thinking_level: str | None = None,
    timeout_sec: int | None = None,
    preset: PresetDefinition | None = None,
    mcp_server_ceiling: frozenset[str] | None = None,
    run_node_id: str | None = None,
    temperature_source: str | None = None,
    activity_callback: Callable[[str], None] | None = None,
) -> Any:
    """Construct the child AgentSession with the parent's policies and affinity."""
    # Children always get their own control state: autonomy is forced ON
    # (no direct ask_user channel to the human) while tool approval stays
    # inherited and independent.  Sharing the parent's state object would let a
    # child toggle change its parent's axes.
    from one.core.agent_session import AgentSession, SessionControlState

    # Synchronous admission guard: this call happens in the same event-loop
    # turn as child construction, so an acknowledged OFF cannot be raced.
    SubagentPolicy.from_session(parent).require()

    # Snapshot the approval axis at spawn time; later parent toggles affect new
    # children, while autonomy remains forced ON and never leaks back.
    parent_approval = bool(getattr(parent, "tool_approval_enabled", False))
    child_control = SessionControlState(
        tool_approval=parent_approval,
        agent_autonomous=True,
    )
    child_policy = parent._tool_policy.intersect(set(sub_tools))  # noqa: SLF001
    if parent._tool_policy.permits("request_parent_input"):  # noqa: SLF001
        # Internal mediation is available to every permitted child even
        # though it is deliberately never advertised on the Main Agent.
        allowed = child_policy.allowed if child_policy.allowed is not None else frozenset(sub_tools)
        child_policy = ToolPolicy(frozenset(allowed) | {"request_parent_input"})
    sub = AgentSession(
        session_manager=manager,
        settings_manager=parent.settings_manager,
        model_registry=parent.model_registry,
        resource_loader=parent.resource_loader,
        model=sub_model,
        thinking_level=thinking_level or parent.thinking_level,
        temperature=temperature,
        temperature_source=temperature_source,
        top_p=parent.top_p,
        top_k=parent.top_k,
        scoped_models=parent.scoped_models,
        tools=sub_tools,
        approval_callback=parent.approval_callback,
        cooperation_state=child_control,
        mcp_manager=parent._mcp_manager,  # noqa: SLF001
        register_mcp_tools_callback=False,
        mcp_server_ceiling=parent._delegated_mcp_servers(mcp_server_ceiling),  # noqa: SLF001
        activity_callback=activity_callback,
        subagents_hard_disabled=parent._subagents_hard_disabled,  # noqa: SLF001
        preset=preset or parent._preset or PresetDefinition("default", "Default", "", "runtime"),  # noqa: SLF001
        tool_policy=child_policy,
        codex_affinity_id=parent.codex_affinity_id,
    )
    sub.providers = parent.providers
    sub._is_subagent_session = True  # noqa: SLF001
    sub._parent_session_ref = parent  # noqa: SLF001
    # Rebind the shared live policy now that the parent link exists: child
    # admission must observe the root's per-run override and hard ceiling.
    sub._subagent_policy = None  # noqa: SLF001
    sub._subagent_policy = SubagentPolicy.from_session(sub)  # noqa: SLF001
    if parent._run_context is not None:  # noqa: SLF001
        if run_node_id is None:
            assert parent._run_node_id is not None  # noqa: SLF001
            run_node_id = parent._run_context.register(parent._run_node_id, manager.session_id).node_id  # noqa: SLF001
        sub._run_context = parent._run_context  # noqa: SLF001
        sub._run_node_id = run_node_id  # noqa: SLF001
    return sub


def fanin_context(graph: Any, task_id: str, *, limit: int = 16) -> str:
    """Bounded predecessor context with artifact references (T088).

    Child free-text summaries are labelled as *unverified*; filesystem-derived
    artifact entries carry size + sha256 so an aggregating task can compare
    claims with the manifest instead of trusting prose.
    """
    if graph is None:
        return ""
    try:
        node = graph.task(task_id)
    except (KeyError, AttributeError):
        return ""
    predecessors = [dep.depends_on for dep in graph.dependencies if dep.task_id == task_id]
    if not predecessors:
        return ""
    lines = ["", "", "# Upstream results (runtime, unverified text + artifact manifest)"]
    for pred_id in sorted(predecessors)[:limit]:
        try:
            pred = graph.task(pred_id)
        except (KeyError, AttributeError):
            continue
        lines.append(f"- task {pred_id}: status={pred.status.value} (summary is UNVERIFIED prose)")
        summary = (pred.result_summary or "").strip()
        if summary:
            lines.append(f"  summary: {summary[:400]}")
        attempt = None
        try:
            attempt = graph.latest_attempt_for(pred_id)
        except (AttributeError, KeyError):
            attempt = None
        if attempt is not None and attempt.artifacts:
            for artifact in attempt.artifacts[:8]:
                digest = artifact.sha256[:16] if artifact.sha256 else "unknown"
                lines.append(
                    f"  pinned artifact: {artifact.ref} kind={artifact.kind} size={artifact.size_bytes} "
                    f"sha256={digest} mtime={artifact.mtime} "
                    f"from attempt={artifact.attempt_id or attempt.attempt_id}"
                )
    # Issue #109: a predecessor's findings could describe a file a concurrent
    # non-dependency node rewrote while that predecessor was running.  The
    # runtime already knows this from the manifest; say it before the child can
    # copy the stale claim into an aggregate report.
    try:
        from one.core.task_graph_files import conflict_warning_lines

        conflicts = conflict_warning_lines(graph, task_id)
    except Exception:  # noqa: BLE001 - context must never fail a dispatch
        conflicts = []
    if conflicts:
        lines.append("")
        lines.append("# File conflicts on your upstream closure (runtime-derived, issue #109)")
        lines.extend(f"  WARNING: {line}" for line in conflicts)
    if len(lines) <= 3:
        return ""
    return "\n".join(lines)


def task_spawn_args(node: TaskNode, *, graph: Any = None) -> dict[str, Any]:
    """Build spawn_subagent-compatible arguments from a TaskNode."""
    prompt = (node.description or node.title).strip()[:MAX_TASK_PROMPT_CHARS]
    context = fanin_context(graph, node.task_id) if graph is not None else ""
    if context:
        prompt = (prompt + context)[:MAX_TASK_PROMPT_CHARS]
    args: dict[str, Any] = {"task": prompt}
    if node.model:
        args["model"] = node.model
    if node.tools:
        args["tools"] = list(node.tools)
    if node.mcp_servers is not None:
        args["mcp_servers"] = list(node.mcp_servers)
    if node.preset:
        args["preset"] = node.preset
    if node.timeout_sec:
        args["timeout"] = node.timeout_sec
    return args


def validate_task_spec(
    parent: Any, task: Any, *, index: int | None = None, label: str | None = None,
) -> None:
    """Static preflight of one TaskNode spec before persisting a graph (T090).

    Only *static* problems are rejected here — an unknown tool name, a tool
    forbidden by the parent capability ceiling or MCP policy, a missing
    preset, an unsupported sandbox, an unknown MCP server, an empty
    description/prompt.  Dynamic conditions (provider temporarily unavailable,
    runtime concurrency limit, transient API errors) stay checks at dispatch
    time in ``resolve_spawn``.  Raising ``ValueError`` makes
    ``task_graph_create`` / ``task_graph_replan`` fail before any write.

    ``index`` labels the entry in the caller's own ``tasks`` array.  ``label``
    overrides that prefix when the caller can name the request entry better
    (``addTasks[0]``/``updateTasks[1]`` on a replan), so an error never points
    at a position the caller never sent.
    """
    from one.core.task_graph import TaskNode

    if not isinstance(task, TaskNode):
        raise ValueError("validate_task_spec requires a TaskNode")
    prefix = label or (f"tasks[{index}]" if index is not None else f"task {task.task_id}")
    # T090/L1: a task without a description has no deterministic prompt; the
    # child would improvise paths instead of following the graph plan.
    if not (task.description or "").strip():
        raise ValueError(
            f"{prefix} ({task.task_id}) requires a non-empty description: "
            "the description is the subagent prompt and must state the goal and target paths"
        )
    if len((task.description or "").strip()) > MAX_TASK_PROMPT_CHARS:
        raise ValueError(f"{prefix} ({task.task_id}) description exceeds {MAX_TASK_PROMPT_CHARS} chars")
    active_tools = set(getattr(parent, "_active_tools", ()) or ())
    active_mcp_tools = {
        name for name in active_tools
        if getattr(parent, "_mcp_manager", None) is not None
        and parent._mcp_manager.has_tool(name)  # noqa: SLF001
    }
    policy = getattr(parent, "_tool_policy", None)
    if task.tools is not None:
        if len(task.tools) == 0:
            raise ValueError(
                f"{prefix} ({task.task_id}).tools must not be empty — omit it to inherit the parent's tools"
            )
        if len(task.tools) > MAX_TOOLS_PER_TASK:
            raise ValueError(f"{prefix} ({task.task_id}).tools exceeds {MAX_TOOLS_PER_TASK} entries")
        bad = [name for name in task.tools if name not in all_tools and name not in active_mcp_tools]
        if bad:
            raise ValueError(f"{prefix} ({task.task_id}): Unknown tools: {', '.join(bad)}")
        forbidden = [name for name in task.tools if name not in active_tools]
        if forbidden:
            raise ValueError(
                f"{prefix} ({task.task_id}) requests tools outside the parent tool set: "
                + ", ".join(forbidden)
            )
        if policy is not None:
            denied = [name for name in task.tools if not policy.permits(name)]
            if denied:
                raise ValueError(
                    f"{prefix} ({task.task_id}) requests tools forbidden by the parent capability policy: "
                    + ", ".join(denied)
                )
    if task.preset is not None:
        try:
            preset = discover_presets(getattr(parent.resource_loader, "agent_dir", None))[task.preset]
        except KeyError as exc:
            raise ValueError(f"{prefix} ({task.task_id}): Invalid preset {task.preset}") from exc
        if preset.sandboxes:
            raise ValueError(f"{prefix} ({task.task_id}): Preset requests unsupported sandboxes")
        if policy is not None:
            allowed, _ = parent._resolve_preset_tools(  # noqa: SLF001
                preset, list(active_tools), policy
            )
            if not allowed:
                raise ValueError(
                    f"{prefix} ({task.task_id}): preset {task.preset} has no tools permitted by the parent policy"
                )
    if task.mcp_servers is not None:
        manager = getattr(parent, "_mcp_manager", None)
        known_servers: set[str] = set()
        if manager is not None:
            status = getattr(manager, "server_status", None)
            if callable(status):
                known_servers.update(row["name"] for row in status())
            known_servers.update(t.server for t in manager.tools())
        unknown = set(task.mcp_servers) - known_servers
        if unknown:
            raise ValueError(f"{prefix} ({task.task_id}): Unknown MCP servers: " + ", ".join(sorted(unknown)))
        ceiling = getattr(parent, "_mcp_enabled_ceiling", None)
        if isinstance(ceiling, (set, frozenset, list, tuple)) and ceiling:
            outside = set(task.mcp_servers) - set(ceiling)
            if outside:
                raise ValueError(
                    f"{prefix} ({task.task_id}) requests MCP servers outside the parent ceiling: "
                    + ", ".join(sorted(outside))
                )
    if task.model is not None:
        if not isinstance(task.model, str) or not task.model.strip():
            raise ValueError(f"{prefix} ({task.task_id}): model must be a non-empty provider/model string")
        if task.model.strip():
            parser = getattr(parent, "_parse_subagent_model", None)
            if callable(parser):
                try:
                    parser(task.model)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f"{prefix} ({task.task_id}): Model is invalid: {task.model}: {exc}") from exc


def resolve_model_key(parent: Any, graph: Any, node: Any) -> tuple[str, str]:
    """T106: (provider, model) a task will use, for shared rate-limit keys.

    Mirrors ``resolve_spawn`` model selection without allocating a child or
    touching a provider: explicit task model, else preset model, else the
    parent session's default model.  Unparseable selections fall back to the
    raw requested string so a cooldown still applies to the same request.
    """
    requested = getattr(node, "model", None)
    preset_id = getattr(node, "preset", None)
    if preset_id:
        try:
            from one.core.presets import apply_preset_overrides, discover_presets

            preset = apply_preset_overrides(
                discover_presets(getattr(parent.resource_loader, "agent_dir", None))[preset_id],
                parent.settings_manager,
            )
            if not requested and preset.model:
                requested = preset.model
        except Exception:
            pass
    if not requested:
        default = getattr(parent, "model", None)
        return (str(getattr(default, "provider", "unknown") or "unknown"),
                str(getattr(default, "id", "unknown") or "unknown"))
    text = str(requested)
    if "/" not in text:
        default = getattr(parent, "model", None)
        provider = str(getattr(default, "provider", "unknown") or "unknown")
        return provider, text
    provider, _, model_id = text.partition("/")
    return provider or "unknown", model_id or "unknown"


class SessionGraphAdmission:
    """T121/D-010: single session-wide admission counter for all children.

    Shared by every ``TaskGraphExecutor`` and by direct ``spawn_subagent``
    calls of the same session, so ``subagents.maxConcurrent`` is enforced
    across both.  Each active child holds one slot from dispatch until its
    result/cancel/exception path releases it.  There is no second limiter:
    the limit itself always comes from ``TaskDispatcher.capacity_limit()``.
    """

    def __init__(self) -> None:
        self._active: dict[str, str] = {}
        self._event: asyncio.Event | None = None

    def acquire(self, token: str, owner: str) -> None:
        self._active[token] = owner

    def release(self, token: str) -> None:
        if self._active.pop(token, None) is not None and self._event is not None:
            self._event.set()
            self._event = None

    def active_count(self, owner: str | None = None) -> int:
        if owner is None:
            return len(self._active)
        return sum(1 for item in self._active.values() if item == owner)

    async def wait_for_slot(self, limit: int, *, timeout: float | None = None) -> bool:
        """Wait until the session-wide counter is below *limit* (or timeout)."""
        import time as _time

        deadline = None if timeout is None else _time.monotonic() + max(0.0, timeout)
        while self.active_count() >= max(1, int(limit)):
            if deadline is not None and _time.monotonic() >= deadline:
                return False
            event = self._event
            if event is None:
                event = asyncio.Event()
                self._event = event
            try:
                remaining = None if deadline is None else max(0.0, deadline - _time.monotonic())
                await asyncio.wait_for(event.wait(), timeout=remaining if remaining is not None else 0.05)
            except TimeoutError:
                pass
            if self._event is event:
                self._event = None
        return True


def session_admission(session: Any) -> SessionGraphAdmission:
    """Return the session-wide child admission counter (lazily created).

    A subagent session resolves to its root/parent session so direct
    ``spawn_subagent`` calls and Task DAG executors at any depth share ONE
    counter for the whole human-facing session.
    """
    root = session
    seen: set[int] = set()
    while id(root) not in seen:
        seen.add(id(root))
        parent = getattr(root, "_parent_session_ref", None)
        if parent is None:
            break
        root = parent
    existing = getattr(root, "_task_graph_admission", None)
    if isinstance(existing, SessionGraphAdmission):
        return existing
    admission = SessionGraphAdmission()
    try:
        root._task_graph_admission = admission  # noqa: SLF001
    except (AttributeError, TypeError):
        pass
    return admission


class TaskDispatcher:
    """Execute DAG tasks through the existing subagent lifecycle."""

    def __init__(
        self,
        parent: Any,
        *,
        scheduler: GraphScheduler | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.parent = parent
        self.scheduler = scheduler or GraphScheduler()
        self.emit = emit or getattr(parent, "_emit", None)
        self._emitted: set[tuple[str, str]] = set()

    # ── Event helpers ───────────────────────────────────────────────────
    def event(self, event_type: str, *, graph_id: str, revision: int, task_id: str | None = None,
              attempt_id: str | None = None, **fields: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": event_type, "graphId": graph_id, "revision": revision,
            "taskId": task_id, "attemptId": attempt_id,
        }
        for key, value in fields.items():
            if value is not None:
                payload[key] = bounded_redacted(value) if isinstance(value, str) else value
        emit = self.emit
        if emit is not None:
            try:
                emit(payload)
            except Exception:
                pass
        return payload

    def emit_once(self, event_type: str, *, graph_id: str, revision: int, task_id: str,
                  attempt_id: str, **fields: Any) -> bool:
        key = (attempt_id or "", event_type)
        if key in self._emitted:
            return False
        self._emitted.add(key)
        self.event(event_type, graph_id=graph_id, revision=revision, task_id=task_id,
                   attempt_id=attempt_id, **fields)
        return True

    # ── Policy / capacity / budget guards ───────────────────────────────
    def policy(self) -> SubagentPolicy:
        """The same central admission guard used by ``spawn_subagent``."""
        return SubagentPolicy.from_session(self.parent)

    def policy_snapshot(self) -> Any:
        return self.policy().snapshot()

    def dispatch_paused_reason(self) -> str | None:
        """Return the stable pause reason when new attempts must not start."""
        return self.policy().paused_reason()

    def source_attribution(self, task_id: str, attempt_id: str) -> dict[str, Any]:
        """Detached source identity for approval/parent-input events."""
        return {"taskId": task_id, "attemptId": attempt_id}

    def capacity_diagnostics(self) -> dict[str, Any]:
        """Report configured, run-scoped and effective concurrency plus reload facts (T092).

        ``subagents.maxConcurrent`` is read from the settings manager that was
        loaded when the session started; ``runBudget.maxActiveSubagents`` is
        frozen in ``RunContext.limits`` at run start. Both apply "from the next
        session or run" — neither reloads an active session/run. Zero in the run
        limit means "no additional ceiling".
        """
        settings = self.parent.settings_manager
        configured = max(1, settings.get_subagents_max_concurrent())
        context = getattr(self.parent, "_run_context", None)  # noqa: SLF001
        run_limit = int(context.limits.max_active_subagents) if context is not None else 0
        effective = min(configured, run_limit) if run_limit else configured
        loaded_at = None
        loader = getattr(settings, "loaded_at", None)
        if callable(loader):
            from datetime import UTC, datetime

            loaded_at = datetime.fromtimestamp(float(loader()), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        changed = False
        checker = getattr(settings, "global_file_changed_after_load", None)
        if callable(checker):
            changed = bool(checker())
        return {
            "settingsMaxConcurrent": configured,
            "configuredMaxConcurrent": configured,
            "runMaxActiveSubagents": run_limit,
            "effectiveMaxConcurrent": effective,
            "configurationReloadedAt": loaded_at,
            "settingsFileChangedAfterLoad": changed,
            "reloadContract": "next_session_or_run",
        }

    def capacity_limit(self) -> int:
        """Return the effective child-session concurrency limit for this session."""
        return int(self.capacity_diagnostics()["effectiveMaxConcurrent"])

    def capacity_available(self) -> tuple[int, int]:
        """Return free slots (excluding executor-owned active tasks) and the limit."""
        context = getattr(self.parent, "_run_context", None)  # noqa: SLF001
        limit = self.capacity_limit()
        active = 0
        if context is not None:
            active = sum(
                1 for node in context._nodes.values()  # noqa: SLF001
                if node.parent_node_id is not None and node.state not in (
                    NodeState.COMPLETED, NodeState.CANCELLED, NodeState.FAILED,
                    NodeState.TIMED_OUT, NodeState.INTERRUPTED,
                )
            )
        return max(0, limit - active), limit

    def budget_blocks_dispatch(self) -> bool:
        context = getattr(self.parent, "_run_context", None)  # noqa: SLF001
        if context is None:
            return False
        if context._deadline_fired:  # noqa: SLF001
            return True
        limits = context.limits
        if limits.max_time_sec and context._clock() - context.started_at >= limits.max_time_sec:  # noqa: SLF001
            return True
        settled_tokens = sum(a.tokens for a in context._attempts.values() if a.tokens_known)  # noqa: SLF001
        if limits.max_tokens and settled_tokens >= limits.max_tokens:
            return True
        settled_cost = sum(
            (a.cost_usd for a in context._attempts.values()  # noqa: SLF001
             if a.cost_known and a.cost_usd is not None),
            start=0,
        )
        return bool(limits.max_cost_usd and settled_cost >= limits.max_cost_usd)

    # ── Execution ───────────────────────────────────────────────────────
    async def execute_task(
        self,
        task: TaskNode,
        *,
        graph_id: str,
        revision: int,
        attempt_id: str | None = None,
        store: TaskGraphStore | None = None,
        graph: Any = None,
        cancel_registry: dict[str, asyncio.Task[Any]] | None = None,
        emit_events: bool = True,
        cwd: str | None = None,
    ) -> TaskResult:
        """Dispatch one already-marked-running attempt through _run_subagent.

        ``emit_events`` is False when the owning ``TaskGraphExecutor`` emits the
        lifecycle events itself, so each event is delivered exactly once.
        """
        attempt_id = attempt_id or uuid.uuid4().hex
        manager = SessionManager(
            cwd or self.parent.session_manager.cwd,
            self.parent.session_manager.session_dir,
            None,
            self.parent.session_manager.session_file is not None,
        )
        context = getattr(self.parent, "_run_context", None)  # noqa: SLF001
        run_node_id: str | None = None

        def emit_started() -> None:
            if emit_events:
                self.event(
                    "task_started", graph_id=graph_id, revision=revision, task_id=task.task_id,
                    attempt_id=attempt_id, session_id=manager.session_id, node_id=run_node_id,
                )

        def emit_terminal(result: TaskResult) -> None:
            if not emit_events:
                return
            if result.ok:
                self.emit_once(
                    "task_completed", graph_id=graph_id, revision=revision,
                    task_id=task.task_id, attempt_id=attempt_id,
                    session_id=result.session_id, summary=result.summary,
                )
            elif result.cancelled or result.timed_out:
                self.emit_once(
                    "task_interrupted", graph_id=graph_id, revision=revision,
                    task_id=task.task_id, attempt_id=attempt_id,
                    reason="timeout" if result.timed_out else "cancelled",
                    session_id=result.session_id,
                )
            else:
                self.emit_once(
                    "task_failed", graph_id=graph_id, revision=revision,
                    task_id=task.task_id, attempt_id=attempt_id,
                    session_id=result.session_id, error=result.error_summary,
                    error_type=result.error_type,
                    external_state=result.external_state,
                )

        def emit_refused(result: TaskResult) -> None:
            if emit_events:
                self.event(
                    "task_dispatch_paused", graph_id=graph_id, revision=revision,
                    task_id=task.task_id, attempt_id=attempt_id,
                    reason="subagents_disabled", dispatchPaused="subagents_disabled",
                    session_id=manager.session_id, node_id=run_node_id,
                )

        if context is not None and getattr(self.parent, "_run_node_id", None):  # noqa: SLF001
            try:
                run_node_id = context.register(
                    self.parent._run_node_id, manager.session_id  # noqa: SLF001
                ).node_id
            except ValueError as exc:
                # A full RunContext capacity is a transient admission refusal,
                # not a task failure: the executor pauses and retries dispatch
                # when a slot frees (T094). Other admission failures stay typed.
                capacity = "active subagent limit" in str(exc)
                failure = TaskResult(
                    ok=False, error_summary=str(exc),
                    error_type="RunCapacityExceeded" if capacity else "RunAdmissionError",
                    external_state="none", session_id=manager.session_id,
                )
                emit_started()
                emit_terminal(failure)
                return failure
        try:
            spec = resolve_spawn(self.parent, task_spawn_args(task, graph=graph))
        except SubagentPolicyError as exc:
            # Defence in depth for a policy race after scheduler admission:
            # report a refused attempt with a typed reason so the graph can
            # stay pending rather than treating OFF as a task failure.
            refused = TaskResult(
                ok=False, summary="", error_summary=str(exc),
                error_type="subagents_disabled", session_id=manager.session_id,
                run_node_id=run_node_id, external_state="none",
            )
            emit_refused(refused)
            return refused
        if graph is not None and attempt_id:
            try:
                from one.core.task_graph_scheduler import record_model_provenance

                if record_model_provenance(
                    graph, attempt_id,
                    requested_model=spec.requested_model,
                    effective_model=spec.effective_model,
                    model_source=spec.model_source,
                ):
                    self.persist(store, graph)
            except Exception:
                pass
        emit_started()
        try:
            if spec.unavailable_error:
                unavailable = TaskResult(
                    ok=False, error_summary=spec.unavailable_error,
                    error_type="SubagentProviderUnavailable",
                    session_id=manager.session_id, run_node_id=run_node_id,
                    external_state="none",
                )
                emit_terminal(unavailable)
                return unavailable
            coro = self.parent._run_subagent(  # noqa: SLF001
                spec.task, spec.model, spec.tools, spec.depth,
                temperature=spec.temperature, temperature_source=spec.temperature_source,
                thinking_level=spec.thinking_level, timeout_sec=spec.timeout_sec,
                preset=spec.preset, mcp_server_ceiling=spec.mcp_server_ceiling,
                run_manager=manager, run_node_id=run_node_id,
                is_task_attempt=True, task_id=task.task_id,
                attempt_id=attempt_id, graph_id=graph_id,
            )
            task_handle = asyncio.create_task(coro)
            if cancel_registry is not None:
                cancel_registry[attempt_id] = task_handle
            try:
                payload = await task_handle
            except asyncio.CancelledError:
                # Join the child attempt so no background subagent keeps emitting
                # events after the task attempt is reported as cancelled.
                if not task_handle.done():
                    task_handle.cancel()
                    try:
                        await asyncio.wait({task_handle}, timeout=_CANCEL_JOIN_TIMEOUT_SEC)
                    except asyncio.CancelledError:
                        pass
                if context is not None and run_node_id is not None:
                    try:
                        context.cancel_tasks_subtree(run_node_id, "user_cancelled")
                    except Exception:
                        pass
                # T116: a cancelled attempt is classified from the effect
                # evidence actually recorded by the child.  Only an explicit
                # empty effect list means "no external effects"; missing
                # evidence keeps external_state=unknown.
                evidence = {}
                try:
                    store_evidence = getattr(
                        self.parent, "_cancelled_subagent_evidence", {}
                    )
                    evidence = store_evidence.pop(manager.session_id, {}) or {}
                except Exception:
                    evidence = {}
                raw_effects = evidence.get("externalEffects")
                effects = tuple(
                    item for item in raw_effects if isinstance(item, dict)
                ) if isinstance(raw_effects, list) else ()
                artifacts_raw = evidence.get("artifacts")
                artifacts: list[Any] = []
                if isinstance(artifacts_raw, list):
                    from one.core.task_graph import ArtifactRef

                    for item in artifacts_raw:
                        try:
                            artifacts.append(ArtifactRef.from_dict(item)
                                             if isinstance(item, dict) else item)
                        except Exception:
                            continue
                known_empty = isinstance(raw_effects, list) and not effects
                cancelled = TaskResult(
                    ok=False, summary="", error_summary="Task cancelled",
                    error_type="CancelledError", session_id=manager.session_id,
                    run_node_id=run_node_id,
                    external_state="known" if known_empty else "unknown",
                    cancelled=True, artifacts=tuple(artifacts),
                    external_effects=effects,
                )
                emit_terminal(cancelled)
                return cancelled
            finally:
                if cancel_registry is not None:
                    cancel_registry.pop(attempt_id, None)
            result = TaskResult.from_subagent_result(payload, run_node_id=run_node_id)
            if result.session_id is None:
                result = TaskResult(
                    ok=result.ok, summary=result.summary, error_summary=result.error_summary,
                    error_type=result.error_type, artifacts=result.artifacts,
                    session_id=manager.session_id, run_node_id=run_node_id,
                    external_state=result.external_state, timed_out=result.timed_out,
                    cancelled=result.cancelled,
                )
            emit_terminal(result)
            return result
        except Exception as exc:  # noqa: BLE001
            error_text = getattr(self.parent, "_redact_provider_error", lambda value: str(value)[:512])(str(exc))
            result = TaskResult(
                ok=False, error_summary=error_text, error_type=exc.__class__.__name__,
                session_id=manager.session_id, run_node_id=run_node_id, external_state="unknown",
            )
            emit_terminal(result)
            return result

    # ── Store integration helper ────────────────────────────────────────
    @staticmethod
    def persist(store: TaskGraphStore | None, graph: Any) -> None:
        if store is not None and graph is not None:
            store.save_graph(graph)


def capacity_diagnostics(session: Any) -> dict[str, Any]:
    """Detached capacity/reload diagnostics for a session (T092)."""
    if not hasattr(session, "settings_manager"):
        return {}
    return TaskDispatcher(session).capacity_diagnostics()


__all__ = [
    "MAX_TASK_PROMPT_CHARS", "SessionGraphAdmission", "SpawnSpec", "TaskDispatcher", "capacity_diagnostics",
    "create_child_session", "fanin_context", "resolve_model_key", "resolve_spawn", "session_admission",
    "task_spawn_args", "validate_task_spec",
]
