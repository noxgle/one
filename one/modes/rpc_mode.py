# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from typing import Any

from one.config import VERSION
from one.core.agent_session import approval_callback_origin
from one.core.provider_login import _redact_credentials, validate_and_fetch
from one.core.sdk import cancel_run, run_history_page, run_tree_page

from .rpc_types import RpcResponse

# ---------------------------------------------------------------------------
# Protocol handshake (T043)
#
# `get_protocol_info` is the explicit, additive counterpart of the implicit
# JSON-lines framing that RPC clients already rely on.  It changes no existing
# command, no existing payload and no event contract, so a client that predates
# it keeps working unchanged: the cost of not knowing the command is exactly the
# cost it already pays for any unknown command (one `success: false` frame).
# ---------------------------------------------------------------------------

#: Version of the RPC framing itself (JSON-lines frames, `id`/`command`/
#: `success`/`data`/`error` responses, uncorrelated session events, stdin
#: commands, stdout-only protocol).  Independent of the application release:
#: `oneVersion` reports the application, `protocolVersion` reports the framing.
#: Bump only for a breaking change of the framing or of the command set.
PROTOCOL_VERSION = 1

#: Lowest protocol version this build still speaks.  Reserved for a future
#: transitional build that must keep serving older clients; today the framing
#: has a single version.
MIN_PROTOCOL_VERSION = 1

#: Highest protocol version this build speaks.
MAX_PROTOCOL_VERSION = 1

#: The command that carries the handshake.  It is part of the advertised
#: capability list, so a client can detect the handshake with the handshake.
RPC_COMMAND_CAPABILITY = "get_protocol_info"

#: Command names this build recognizes, exactly as advertised by
#: `get_protocol_info`.  This literal is the advertised capability set; the
#: catalog test in `tests/test_rpc_mode.py` derives the set the dispatch chain
#: actually recognizes and fails if the two drift apart, so the handshake cannot
#: quietly advertise a command that does not exist (or hide one that does).
RPC_COMMANDS: frozenset[str] = frozenset(
    {
        "abort",
        "abort_bash",
        "abort_retry",
        "answer_parent_input",
        "answer_question",
        "approval_resolve",
        "bash",
        "cancel_run",
        "cancel_run_subtree",
        "cancel_task",
        "clear_extension_ui",
        "compact",
        "cycle_model",
        "cycle_thinking_level",
        "export_html",
        "export_jsonl",
        "follow_up",
        "fork",
        "get_agent_autonomy",
        "get_subagent_policy",
        "get_agents_files",
        "get_available_models",
        "get_branch",
        "get_commands",
        "get_context_usage",
        "get_extension_ui",
        "get_extensions",
        "get_fork_messages",
        "get_last_assistant_text",
        "get_messages",
        "get_pending_approvals",
        "get_pending_parent_inputs",
        "get_pending_questions",
        "get_protocol_info",
        "get_prompts",
        "get_queue",
        "get_retry_settings",
        "get_session_stats",
        "get_settings",
        "get_skills",
        "get_state",
        "get_task_graph",
        "get_task_graph_page",
        "resolve_task",
        "get_theme",
        "get_themes",
        "get_tool_approval",
        "get_tools",
        "get_tree",
        "import_session",
        "inspect_subagent_timeout",
        "invoke_skill",
        "list_presets",
        "login",
        "logout",
        "navigate",
        "new_session",
        "prompt",
        "reload_resources",
        "request_extension_ui",
        "respond_extension_ui",
        "resume_task",
        "run_history_page",
        "run_tree_page",
        "set_agent_autonomy",
        "set_subagent_policy",
        "set_auto_compaction",
        "set_auto_retry",
        "set_config_value",
        "set_follow_up_mode",
        "set_model",
        "set_preset",
        "set_sampling",
        "set_session_name",
        "set_steering_mode",
        "set_temperature",
        "set_theme",
        "set_thinking_level",
        "set_tool_approval",
        "steer",
        "switch_session",
        "wait_for_idle",
    }
)


def protocol_info() -> dict[str, Any]:
    """Handshake payload for `get_protocol_info` (protocol version + capabilities).

    `protocolVersion` describes the framing (JSON-lines, correlated responses,
    uncorrelated session events), never the application release: `oneVersion`
    is `one/config.py:VERSION` and changes on every release.  A client that
    needs to know whether this build answers `get_protocol_info` at all can
    only learn it by asking: an older build replies `success: false` with
    `Unknown command`, which is the same frame it returns for any unknown
    command and is why the handshake is backward compatible.
    """
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "minProtocolVersion": MIN_PROTOCOL_VERSION,
        "maxProtocolVersion": MAX_PROTOCOL_VERSION,
        "oneVersion": VERSION,
        "capabilities": sorted(RPC_COMMANDS),
    }


async def run_rpc_mode(runtime_host: Any, initial_images: list[dict[str, Any]] | None = None) -> None:
    session = runtime_host.session
    # Store initial images on the session for the first prompt.
    if initial_images:
        session._images = initial_images  # noqa: SLF001
        session._tool_images = []  # noqa: SLF001

    def output(obj: dict[str, Any]) -> None:
        print(json.dumps(obj, ensure_ascii=False), flush=True)

    def success(req_id: str | None, command: str, data: Any = None) -> RpcResponse:
        out: RpcResponse = {"id": req_id, "type": "response", "command": command, "success": True}
        if data is not None:
            out["data"] = data
        return out

    def error(req_id: str | None, command: str, message: str) -> RpcResponse:
        return {"id": req_id, "type": "response", "command": command, "success": False, "error": message}

    async def rebind() -> None:
        nonlocal session
        session = runtime_host.session
        # A session switch invalidates every pending approval id/epoch.
        _rebind_approval_channel()

        def on_event(event: dict[str, Any]) -> None:
            output(event)

        session.subscribe(on_event)

    prompt_tasks: set[asyncio.Task[None]] = set()
    wait_tasks: set[asyncio.Task[None]] = set()
    # Approval channel state.  RPC has its own correlated request/response
    # protocol; it must not reuse ask_user or inject wakeup messages.  Requests
    # are queued FIFO: concurrent gated calls (main + children) each get one
    # correlated id and are answered one at a time.
    approval_counter = 0
    approval_queue: deque[dict[str, Any]] = deque()
    approval_active: dict[str, Any] | None = None
    rpc_epoch = 1

    def _install_approval_channel() -> None:
        """Attach the RPC transport/closer to the current session."""
        session.pending_approval_closer = _close_approvals
        _bind_approval_channel()

    def _bind_approval_channel() -> None:
        """Bind the RPC approval callback only while the approval axis is on."""
        bind = getattr(session, "bind_approval_callback", None)
        if not callable(bind):
            return
        enabled = bool(getattr(session, "tool_approval_enabled", False))
        bind(rpc_approval_callback if enabled else None)

    async def rpc_approval_callback(tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        nonlocal approval_counter
        approval_counter += 1
        approval_id = f"rpc-{approval_counter}"
        future: asyncio.Future[tuple[bool, str]] = asyncio.get_running_loop().create_future()
        try:
            from one.core.subagent_monitor import SubagentMonitor

            display_args = SubagentMonitor.display_tool_args(args)
        except Exception:
            display_args = ""
        # Approval always names its originating session/agent so a parent,
        # task or child identity is never collapsed into "main".
        origin = approval_callback_origin.get()
        origin_id = str(getattr(origin, "session_id", "") or "main")
        source: dict[str, Any] = {}
        getter = getattr(origin, "approval_source_fields", None)
        if callable(getter):
            try:
                source = dict(getter())
            except Exception:
                source = {}
        pending = {
            "id": approval_id, "tool": tool_name, "future": future,
            "displayArgs": display_args, "origin": origin_id, "source": source,
        }
        approval_queue.append(pending)
        _publish_next_approval()
        try:
            return await future
        finally:
            # A closer may resolve the future while the queue already moved on.
            try:
                approval_queue.remove(pending)
            except ValueError:
                pass

    def _publish_next_approval() -> None:
        nonlocal approval_active
        if approval_active is not None or not approval_queue:
            return
        approval_active = approval_queue.popleft()
        pending = approval_active
        source = pending.get("source") if isinstance(pending.get("source"), dict) else {}
        output(
            {
                "type": "tool_approval_request",
                "approvalId": pending["id"],
                "tool": pending["tool"],
                "origin": pending.get("origin", "main"),
                "displayArgs": pending.get("displayArgs", ""),
                "epoch": rpc_epoch,
                **{key: source[key] for key in (
                    "sessionId", "taskId", "attemptId", "graphId", "runNodeId", "subagent",
                ) if source.get(key) is not None},
            }
        )

    def _close_approvals(reason: str) -> None:
        """Reject active and queued approvals; used on disable/session change."""
        nonlocal approval_active
        pending = list(approval_queue)
        if approval_active is not None:
            pending.append(approval_active)
        approval_queue.clear()
        approval_active = None
        for item in pending:
            future = item.get("future")
            if future is not None and not future.done():
                future.set_result((False, reason))

    def _rebind_approval_channel() -> None:
        """Drop stale approvals and attach the transport to the new session."""
        nonlocal rpc_epoch
        _close_approvals("Session changed")
        rpc_epoch += 1
        _install_approval_channel()

    # Initial binding happens after the helpers exist; ``rebind`` is also used
    # by every session-switch command below.
    await rebind()

    async def resolve_approval(
        approval_id: str, approved: bool, reason: str, epoch: int
    ) -> dict[str, Any]:
        nonlocal approval_active
        if epoch != rpc_epoch or approval_active is None or approval_id != approval_active.get("id"):
            raise ValueError("stale or invalid approval response")
        future = approval_active.get("future")
        if future is None or future.done():
            raise ValueError("stale or invalid approval response")
        approval_active = None
        future.set_result((bool(approved), "" if approved else (reason.strip() or "Rejected by user")))
        _publish_next_approval()
        return {"accepted": True}

    async def run_prompt(request_id: str | None, message: str, options: dict[str, Any], images: list[dict[str, Any]] | None) -> None:
        """Run an accepted prompt and consume failures from its detached task."""
        try:
            await session.prompt(message, options, images=images)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface the asynchronous RPC failure
            output({"type": "prompt_error", "requestId": request_id, "error": str(exc) or exc.__class__.__name__})

    async def wait_until_idle(request_id: str | None) -> None:
        # Snapshot tasks that were accepted before this waiter.  A prompt task
        # is registered before its acceptance response is emitted, closing the
        # prompt/wait race while keeping stdin command intake responsive.
        pending = tuple(prompt_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        try:
            await session.wait_for_idle()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - report detached waiter failures to the RPC client
            output(error(request_id, "wait_for_idle", str(exc) or exc.__class__.__name__))
            return
        output(success(request_id, "wait_for_idle"))

    async def finish_wait_tasks() -> None:
        """Deliver accepted wait responses at EOF without hiding task failures."""
        results = await asyncio.gather(*tuple(wait_tasks), return_exceptions=True)
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                continue
            if isinstance(result, BaseException):
                output(error(None, "wait_for_idle", str(result) or result.__class__.__name__))

    while True:
        try:
            line = await asyncio.to_thread(input)
        except EOFError:
            # Pipe EOF must not drop already accepted wait responses.
            if wait_tasks:
                await finish_wait_tasks()
            break
        if not line:
            continue

        try:
            cmd = json.loads(line)
        except Exception as e:
            output(error(None, "parse", f"Failed to parse command: {e}"))
            continue

        ctype = cmd.get("type")
        cid = cmd.get("id")
        try:
            if ctype == "prompt":
                if session.is_streaming and not cmd.get("streamingBehavior"):
                    output(error(cid, ctype, "streamingBehavior is required while streaming"))
                    continue
                # Attachments: import image paths into content-addressed blobs.
                # Atomic: if any import fails, roll back previously imported blobs.
                image_refs: list[dict[str, Any]] | None = None
                attachment_paths: list[str] | None = cmd.get("attachments")
                if attachment_paths:
                    storage_dir = session._storage_dir if hasattr(session, "_storage_dir") else ""
                    # Track ONLY blobs we CREATED during this transaction so
                    # rollback never touches pre-existing deduplicated blobs.
                    newly_created: list[str] = []
                    try:
                        from one.core.attachments import (
                            AttachmentInput,
                            AttachmentValidationError,
                            count_attachments,
                            has_blob,
                            import_image,
                            validate_attachment_input,
                            validate_image_count,
                        )
                        # Count check before importing any.
                        count_attachments([AttachmentInput(path=p) for p in attachment_paths])
                        validate_image_count(len(attachment_paths))
                        image_refs = []
                        for p in attachment_paths:
                            # Check existence BEFORE import by computing the
                            # hash from validated bytes (double-read is
                            # intentional — correctness over performance).
                            validated = validate_attachment_input(AttachmentInput(path=str(p)))
                            blob_hash = validated[0]  # raw bytes
                            computed_hash = hashlib.sha256(blob_hash).hexdigest()
                            if not has_blob(storage_dir, computed_hash):
                                # Blob does not exist yet; import will create it.
                                ref = import_image(storage_dir, str(p))
                                newly_created.append(ref.blob_hash)
                            else:
                                # Blob already exists (dedup); import is safe
                                # and must NOT be removed on rollback.
                                ref = import_image(storage_dir, str(p))
                            image_refs.append(ref.__dict__)
                    except AttachmentValidationError as e:
                        # Rollback: remove only the blobs we created.
                        if storage_dir and newly_created:
                            try:
                                from one.core.attachments import remove_blob as _rb
                                for h in newly_created:
                                    _rb(storage_dir, h)
                            except Exception:
                                pass
                        output(error(cid, ctype, f"Invalid attachment: {e}"))
                        continue
                    except Exception as e:  # noqa: BLE001
                        # Rollback: remove only the blobs we created.
                        if storage_dir and newly_created:
                            try:
                                from one.core.attachments import remove_blob as _rb
                                for h in newly_created:
                                    _rb(storage_dir, h)
                            except Exception:
                                pass
                        output(error(cid, ctype, f"Attachment error: {e}"))
                        continue
                task = asyncio.create_task(run_prompt(cid, cmd.get("message", ""), {
                    "streamingBehavior": cmd.get("streamingBehavior"),
                    # The command id is an optional, additive correlation key.
                    "requestId": cid,
                }, image_refs))
                prompt_tasks.add(task)
                task.add_done_callback(prompt_tasks.discard)
                output(success(cid, ctype))
            elif ctype == "steer":
                steer_images = cmd.get("images")
                if steer_images:
                    output(error(cid, ctype, "steer does not support image attachments"))
                else:
                    await session.steer(cmd.get("message", ""))
                    output(success(cid, ctype))
            elif ctype == "follow_up":
                fu_images = cmd.get("images")
                if fu_images:
                    output(error(cid, ctype, "follow_up does not support image attachments"))
                else:
                    await session.follow_up(cmd.get("message", ""))
                    output(success(cid, ctype))
            elif ctype == "abort":
                await session.abort()
                output(success(cid, ctype))
            elif ctype == "run_tree_page":
                output(success(cid, ctype, run_tree_page(session, cmd.get("offset", 0), cmd.get("limit", 100))))
            elif ctype == "run_history_page":
                output(success(cid, ctype, run_history_page(
                    session, cmd.get("runId"), cmd.get("offset", 0), cmd.get("limit", 100),
                )))
            elif ctype == "get_subagent_policy":
                output(success(cid, ctype, session.subagent_policy_snapshot()))
            elif ctype == "set_subagent_policy":
                enabled = cmd.get("enabled")
                scope = cmd.get("scope", "global")
                if type(enabled) is not bool:
                    raise ValueError("enabled must be a boolean")
                if scope not in {"global", "run"}:
                    raise ValueError("scope must be 'global' or 'run'")
                if scope == "global":
                    if getattr(session, "subagents_hard_disabled", False) and not enabled:
                        raise ValueError(
                            "Subagents are unavailable for this session because it was started with --no-subagents."
                        )
                    session.settings_manager.set_subagents_enabled(enabled)
                else:
                    set_run = getattr(session, "set_run_subagents_enabled", None)
                    if not callable(set_run):
                        raise ValueError("run-scoped subagent policy is unavailable")
                    set_run(enabled)
                notify = getattr(session, "notify_subagent_policy_changed", None)
                if callable(notify):
                    notify()
                output(success(cid, ctype, session.subagent_policy_snapshot()))
            elif ctype == "get_pending_parent_inputs":
                output(success(cid, ctype, {
                    "requests": session.get_pending_parent_inputs(),
                }))
            elif ctype == "answer_parent_input":
                request_id = cmd.get("requestId")
                if not isinstance(request_id, str) or not request_id:
                    raise ValueError("requestId is required")
                has_answer = isinstance(cmd.get("answer"), str)
                cancelled = bool(cmd.get("cancelled", False))
                resolution = cmd.get("resolution", "answered")
                if not has_answer and not cancelled and resolution != "blocked":
                    raise ValueError("answer, cancelled or resolution='blocked' is required")
                if resolution not in {"answered", "recommended", "blocked"}:
                    raise ValueError("resolution must be answered, recommended or blocked")
                output(success(cid, ctype, session.answer_parent_input(
                    request_id,
                    answer=cmd.get("answer") if has_answer else "",
                    cancelled=cancelled,
                    resolution=str(resolution),
                    source="human",
                )))
            elif ctype == "get_task_graph":
                from one.core.task_graph_service import graph_summary

                output(success(cid, ctype, graph_summary(session, cmd.get("graphId"))))
            elif ctype == "get_task_graph_page":
                from one.core.task_graph_service import graph_page

                output(success(cid, ctype, graph_page(
                    session, cmd.get("graphId"), cmd.get("offset", 0), cmd.get("limit", 20),
                    revision=cmd.get("revision"),
                )))
            elif ctype == "resolve_task":
                from one.core.task_graph_service import resolve_task as resolve_task_service

                graph_id = cmd.get("graphId")
                task_id = cmd.get("taskId")
                attempt_id = cmd.get("attemptId")
                decision = cmd.get("decision")
                for name, value in (("graphId", graph_id), ("taskId", task_id),
                                    ("attemptId", attempt_id), ("decision", decision)):
                    if not isinstance(value, str) or not value:
                        raise ValueError(f"{name} is required")
                output(success(cid, ctype, await resolve_task_service(
                    session, graph_id, task_id, attempt_id, decision,
                    evidence=str(cmd.get("evidence") or ""),
                    resolution_id=cmd.get("resolutionId"),
                )))
            elif ctype == "cancel_task":
                from one.core.task_graph_service import cancel_task as cancel_task_service

                graph_id = cmd.get("graphId")
                task_id = cmd.get("taskId")
                if not isinstance(graph_id, str) or not graph_id:
                    raise ValueError("graphId is required")
                if not isinstance(task_id, str) or not task_id:
                    raise ValueError("taskId is required")
                output(success(cid, ctype, cancel_task_service(session, graph_id, task_id)))
            elif ctype == "resume_task":
                from one.core.task_graph_service import resume_task as resume_task_service

                graph_id = cmd.get("graphId")
                task_id = cmd.get("taskId")
                if not isinstance(graph_id, str) or not graph_id:
                    raise ValueError("graphId is required")
                if not isinstance(task_id, str) or not task_id:
                    raise ValueError("taskId is required")
                resume_id = cmd.get("resumeId")
                output(success(cid, ctype, await resume_task_service(
                    session, graph_id, task_id, resume_id=resume_id,
                )))
            elif ctype in {"cancel_run", "cancel_run_subtree"}:
                node_id = cmd.get("nodeId")
                if ctype == "cancel_run_subtree" and (not isinstance(node_id, str) or not node_id):
                    raise ValueError("nodeId is required")
                if ctype == "cancel_run" and "nodeId" in cmd:
                    raise ValueError("nodeId is only valid for cancel_run_subtree")
                output(success(cid, ctype, {"accepted": cancel_run(session, cmd.get("runId"), node_id)}))
            elif ctype == "new_session":
                result = await runtime_host.new_session({"parentSession": cmd.get("parentSession")})
                await rebind()
                output(success(cid, ctype, result))
            elif ctype == "inspect_subagent_timeout":
                # Read-only diagnostic: structured timeout info (not get_state).
                diag = session.inspect_subagent_timeout()
                if not diag:
                    output(success(cid, ctype, {"available": False, "diagnostic": {}}))
                else:
                    output(success(cid, ctype, {"available": True, "diagnostic": diag}))
            elif ctype == "get_protocol_info":
                # Protocol handshake (T043).  Read-only, session-independent and
                # answered before any session state is consulted, so it works at
                # startup, while a prompt is running, and on a resumed session.
                output(success(cid, ctype, protocol_info()))
            elif ctype == "get_state":
                output(
                    success(
                        cid,
                        ctype,
                        {
                            "model": {"provider": session.model.provider, "id": session.model.id} if session.model else None,
                            "thinkingLevel": session.thinking_level,
                            "temperature": session.temperature,
                            "temperatureMode": session.temperature_mode,
                            "temperatureEffective": getattr(session, "effective_temperature", None),
                            "temperatureSource": getattr(session, "temperature_source", "explicit"),
                            "topP": session.effective_top_p,
                            "topK": session.effective_top_k,
                            "topPExplicit": session.top_p is not None,
                            "topKExplicit": session.top_k is not None,
                            "isStreaming": session.is_streaming,
                            "isCompacting": session.is_compacting,
                            "steeringMode": session.steering_mode,
                            "followUpMode": session.follow_up_mode,
                            "sessionFile": session.session_file,
                            "sessionId": session.session_id,
                            "sessionName": session.session_name,
                            "autoCompactionEnabled": session.auto_compaction_enabled,
                            "messageCount": len(session.messages),
                            "pendingMessageCount": session.pending_message_count,
                            "pendingQueues": session.get_pending_queues(),
                            "activeTools": session.active_tools,
                            "subagentPolicy": session.subagent_policy_snapshot(),
                            "pendingParentInputs": len(session.get_pending_parent_inputs())
                                if hasattr(session, "get_pending_parent_inputs") else 0,
                            "autoRetryEnabled": session.auto_retry_enabled,
                            "lastSubagentTimeout": session.inspect_subagent_timeout(),
                            "run": run_tree_page(session, limit=1),
                            "preset": {"id": session.preset_id, "name": session.preset_name, "modified": session.preset_modified, "effective": session.preset_effective_settings},
                        },
                    )
                )
            elif ctype == "list_presets":
                from one.core.presets import discover_presets, preset_diagnostics, preset_model_details
                presets = discover_presets(getattr(session.resource_loader, "agent_dir", None))
                output(success(cid, ctype, {"presets": [{"id": p.id, "name": p.name, "description": p.description or "",
                                                         "source": "builtin" if p.is_builtin else "user",
                                                         "current": p.id == session.preset_id,
                                                       **preset_model_details(p, session.settings_manager)} for p in presets.values()],
                                            "diagnostics": preset_diagnostics()}))
            elif ctype == "set_preset":
                # ``id`` is the RPC correlation key.  Keep the selected preset
                # separate so numeric/string request ids cannot select it.
                ident = cmd.get("presetId", cmd.get("preset"))
                if not isinstance(ident, str) or not ident:
                    raise ValueError("presetId (or preset) is required")
                session.activate_preset(ident, getattr(session.resource_loader, "agent_dir", None))
                output(success(cid, ctype, {"id": session.preset_id, "name": session.preset_name,
                                            "modified": session.preset_modified,
                                            "effective": session.preset_effective_settings,
                                            "transition": getattr(session, "_preset_transition", None)}))
            elif ctype == "set_model":
                model = session.model_registry.find(cmd.get("provider"), cmd.get("modelId"))
                if not model:
                    output(error(cid, ctype, f"Model not found: {cmd.get('provider')}/{cmd.get('modelId')}"))
                else:
                    await session.set_model(model)
                    output(success(cid, ctype, {"provider": model.provider, "id": model.id}))
            elif ctype == "cycle_model":
                result = await session.cycle_model()
                output(success(cid, ctype, None if not result else {"model": {"provider": result.model.provider, "id": result.model.id}, "thinkingLevel": result.thinkingLevel, "isScoped": result.isScoped}))
            elif ctype == "get_available_models":
                models = [{"provider": m.provider, "id": m.id, "reasoning": m.reasoning, "contextWindow": m.context_window, "inputLimit": m.input_limit, "outputLimit": m.output_limit, "maxContextWindow": m.max_context_window, "effectiveInputBudget": m.effective_input_budget, "metadataSource": m.metadata_source} for m in session.model_registry.get_available()]
                output(success(cid, ctype, {"models": models}))
            elif ctype == "set_thinking_level":
                session.set_thinking_level(cmd.get("level", "medium"))
                output(success(cid, ctype))
            elif ctype == "cycle_thinking_level":
                level = session.cycle_thinking_level()
                output(success(cid, ctype, {"level": level}))
            elif ctype == "set_temperature":
                if cmd.get("temperature") is not None:
                    value = session.set_temperature(cmd["temperature"])
                elif cmd.get("mode") is not None:
                    from one.core.temperature import temperature_for_mode
                    value = session.set_temperature(temperature_for_mode(cmd["mode"]))
                else:
                    raise ValueError("temperature or mode is required")
                output(success(cid, ctype, {"temperature": value, "temperatureMode": session.temperature_mode}))
            elif ctype == "set_sampling":
                clear = cmd.get("clear") or []
                if not isinstance(clear, list):
                    raise ValueError("clear must be a list of top_p and/or top_k")
                # Accept both wire spellings (``topP``/``top_p``) and normalize.
                normalized: list[str] = []
                for item in clear:
                    if item in {"top_p", "topP"}:
                        normalized.append("top_p")
                    elif item in {"top_k", "topK"}:
                        normalized.append("top_k")
                    else:
                        raise ValueError("clear must list top_p and/or top_k")
                clear = normalized
                if cmd.get("topP") is None and cmd.get("topK") is None and not clear:
                    raise ValueError("topP, topK, or clear is required")
                # JSON callers commonly send numbers as strings; coerce here so
                # the core validator can stay strict about types.
                top_p = cmd.get("topP")
                if isinstance(top_p, str):
                    top_p = float(top_p)
                top_k = cmd.get("topK")
                if isinstance(top_k, str):
                    top_k = int(top_k)
                result = session.set_sampling(top_p=top_p, top_k=top_k, clear=tuple(clear))
                output(success(cid, ctype, {
                    "topP": result["topP"], "topK": result["topK"],
                    "topPExplicit": session.top_p is not None,
                    "topKExplicit": session.top_k is not None,
                }))
            elif ctype == "set_steering_mode":
                session.set_steering_mode(cmd.get("mode", "interrupt"))
                output(success(cid, ctype))
            elif ctype == "set_follow_up_mode":
                session.set_follow_up_mode(cmd.get("mode", "queue"))
                output(success(cid, ctype))
            elif ctype == "compact":
                result = await session.compact(cmd.get("customInstructions"))
                output(success(cid, ctype, result))
            elif ctype == "set_auto_compaction":
                session.set_auto_compaction_enabled(bool(cmd.get("enabled", True)))
                output(success(cid, ctype))
            elif ctype == "set_auto_retry":
                # Backward-compatible: if "enabled" is provided, use it.
                # Otherwise respect "mode" field (off/on/unlimited).
                if "enabled" in cmd:
                    session.set_auto_retry_enabled(bool(cmd["enabled"]))
                elif "mode" in cmd:
                    mode = str(cmd["mode"])
                    session.settings_manager.set_retry_mode(mode)
                    session.set_auto_retry_enabled(mode in ("on", "unlimited"))
                output(success(cid, ctype))
            elif ctype == "abort_retry":
                output(success(cid, ctype))
            elif ctype == "bash":
                result = await session.execute_bash(cmd.get("command", ""))
                output(success(cid, ctype, result))
            elif ctype == "abort_bash":
                session.abort_bash()
                output(success(cid, ctype))
            elif ctype == "get_session_stats":
                output(success(cid, ctype, session.get_session_stats()))
            elif ctype == "export_html":
                path = await session.export_to_html(cmd.get("outputPath"))
                output(success(cid, ctype, {"path": path}))
            elif ctype == "export_jsonl":
                path = session.export_to_jsonl(cmd.get("outputPath"))
                output(success(cid, ctype, {"path": path}))
            elif ctype == "import_session":
                result = await runtime_host.import_from_jsonl(cmd.get("sessionPath"))
                await rebind()
                output(success(cid, ctype, result))
            elif ctype == "switch_session":
                result = await runtime_host.switch_session(cmd.get("sessionPath"))
                await rebind()
                output(success(cid, ctype, result))
            elif ctype == "fork":
                result = await runtime_host.fork(cmd.get("entryId"))
                await rebind()
                output(success(cid, ctype, {"text": result.get("selectedText"), "cancelled": result.get("cancelled", False)}))
            elif ctype == "get_fork_messages":
                output(success(cid, ctype, {"messages": session.get_user_messages_for_forking()}))
            elif ctype == "get_last_assistant_text":
                output(success(cid, ctype, {"text": session.get_last_assistant_text()}))
            elif ctype == "set_session_name":
                session.set_session_name((cmd.get("name") or "").strip())
                output(success(cid, ctype))
            elif ctype == "get_tree":
                output(success(cid, ctype, {"tree": session.session_manager.get_tree()}))
            elif ctype == "get_branch":
                output(success(cid, ctype, {"branch": session.session_manager.get_branch()}))
            elif ctype == "navigate":
                result = await session.navigate_tree(
                    cmd.get("entryId", ""),
                    {
                        "summarize": bool(cmd.get("summarize", False)),
                        "customInstructions": cmd.get("customInstructions"),
                        "label": cmd.get("label"),
                    },
                )
                output(success(cid, ctype, result))
            elif ctype == "get_messages":
                output(success(cid, ctype, {"messages": session.messages}))
            elif ctype == "get_context_usage":
                output(success(cid, ctype, {"contextUsage": session.get_context_usage()}))
            elif ctype == "wait_for_idle":
                task = asyncio.create_task(wait_until_idle(cid))
                wait_tasks.add(task)
                task.add_done_callback(wait_tasks.discard)
            elif ctype == "reload_resources":
                info = await session.reload()
                output(success(cid, ctype, info))
            elif ctype == "get_queue":
                output(success(cid, ctype, session.get_pending_queues()))
            elif ctype == "get_tools":
                output(success(cid, ctype, {
                    "tools": session.active_tools,
                    "capabilities": {
                        "inputImage": bool(session.model and session.model.input_image),
                    },
                }))
            elif ctype == "get_commands":
                skills = session.resource_loader.get_skills().get("skills", [])
                prompts = session.resource_loader.get_prompts().get("prompts", [])
                commands = []
                for p in prompts:
                    commands.append({"name": p.get("name"), "description": p.get("description", ""), "source": "prompt", "sourceInfo": p.get("source")})
                for s in skills:
                    commands.append({"name": f"skill:{s.get('name')}", "description": s.get("description", ""), "source": "skill", "sourceInfo": s.get("filePath")})
                output(success(cid, ctype, {"commands": commands}))
            elif ctype == "get_extension_ui":
                output(success(cid, ctype, session.get_extension_ui_state()))
            elif ctype == "request_extension_ui":
                req = session.request_extension_ui(
                    extension=cmd.get("extension", "unknown"),
                    ui_type=cmd.get("uiType", "widget"),
                    payload=cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {},
                    title=cmd.get("title"),
                )
                output(success(cid, ctype, req))
            elif ctype == "respond_extension_ui":
                payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
                resp = session.respond_extension_ui(
                    request_id=cmd.get("requestId", ""),
                    payload=payload,
                    cancelled=bool(cmd.get("cancelled", False)),
                )
                output(success(cid, ctype, resp))
            elif ctype == "clear_extension_ui":
                session.clear_extension_ui_history()
                output(success(cid, ctype))
            elif ctype == "get_theme":
                output(success(cid, ctype, {"theme": session.settings_manager.get_theme()}))
            elif ctype == "set_theme":
                session.settings_manager.set_theme(cmd.get("theme", ""))
                output(success(cid, ctype, {"theme": session.settings_manager.get_theme()}))
            elif ctype == "get_settings":
                output(success(cid, ctype, session.settings_manager.get_global_settings()))
            elif ctype == "set_config_value":
                try:
                    session.settings_manager.set_config_value(cmd.get("key", ""), cmd.get("value"))
                except ValueError as e:
                    output(error(cid, ctype, str(e)))
                else:
                    output(success(cid, ctype))
            elif ctype == "get_retry_settings":
                output(success(cid, ctype, session.settings_manager.get_retry_settings()))
            elif ctype == "get_tool_approval":
                output(
                    success(
                        cid,
                        ctype,
                        {
                            # Report the effective axis, which may include a
                            # per-run CLI override that is not persisted.
                            "enabled": bool(
                                getattr(
                                    session,
                                    "tool_approval_enabled",
                                    session.settings_manager.get_tool_approval(),
                                )
                            ),
                            "tools": session.settings_manager.get_tool_approval_tools(),
                            "agentAutonomous": bool(
                                getattr(
                                    session,
                                    "agent_autonomous",
                                    getattr(session.settings_manager, "get_agent_autonomous", lambda: True)(),
                                )
                            ),
                        },
                    )
                )
            elif ctype in {"set_tool_approval", "set_agent_autonomy"}:
                enabled = cmd.get("enabled")
                if type(enabled) is not bool:
                    output(error(cid, ctype, "enabled must be true or false"))
                    continue
                try:
                    if ctype == "set_tool_approval":
                        session.settings_manager.set_tool_approval(enabled)
                        session.set_tool_approval_enabled(enabled)
                        _bind_approval_channel()
                    else:
                        session.settings_manager.set_agent_autonomous(enabled)
                        session.set_agent_autonomous(enabled)
                except Exception as e:  # noqa: BLE001 - surface actionable RPC errors
                    output(error(cid, ctype, str(e)))
                else:
                    output(success(cid, ctype, {"enabled": enabled}))
            elif ctype == "get_agent_autonomy":
                getter = getattr(session, "agent_autonomous", None)
                if getter is None:
                    settings_getter = getattr(session.settings_manager, "get_agent_autonomous", None)
                    getter = settings_getter() if callable(settings_getter) else True
                output(success(cid, ctype, {"enabled": bool(getter)}))
            elif ctype == "approval_resolve":
                approval_id = cmd.get("approvalId", cmd.get("approval_id", ""))
                approved = cmd.get("approved")
                reason = cmd.get("reason", "")
                epoch = cmd.get("epoch")
                if not isinstance(approval_id, str) or not approval_id or type(approved) is not bool:
                    output(error(cid, ctype, "approvalId and a boolean approved are required"))
                    continue
                if type(epoch) is not int or not isinstance(reason, str):
                    output(error(cid, ctype, "epoch (integer) and reason (string) are required"))
                    continue
                try:
                    result = await resolve_approval(approval_id, approved, reason, epoch)
                except ValueError as e:
                    output(error(cid, ctype, str(e)))
                else:
                    output(success(cid, ctype, {"accepted": bool(result.get("accepted", True))}))
            elif ctype == "get_pending_approvals":
                active = approval_active
                output(
                    success(
                        cid,
                        ctype,
                        {
                            "approvals": (
                                [{**{
                                    "approvalId": str(active.get("id", "")),
                                    "tool": str(active.get("tool", "")),
                                    "origin": str(active.get("origin", "main")),
                                    "epoch": rpc_epoch,
                                }, **{
                                    key: value for key, value in (
                                        active.get("source") if isinstance(active.get("source"), dict)
                                        else {}
                                    ).items()
                                    if key in {"sessionId", "taskId", "attemptId", "graphId",
                                               "runNodeId", "subagent"} and value is not None
                                }}]
                                if isinstance(active, dict)
                                else []
                            )
                        },
                    )
                )
            elif ctype == "answer_question":
                try:
                    # Structured form answers may be a dict; legacy clients
                    # still send a plain string and remain supported. A legacy
                    # client that sends text for a multi-question form is
                    # rejected with a clear error instead of losing answers.
                    question_id = cmd.get("questionId", cmd.get("id", ""))
                    answer = cmd.get("answer", "")
                    if cmd.get("answers") is not None or cmd.get("additional_text") is not None:
                        answer = {
                            "answers": cmd.get("answers") or [],
                            "additional_text": str(cmd.get("additional_text") or ""),
                            **({"cancelled": True, "reason": str(cmd.get("reason") or "cancelled")}
                               if cmd.get("cancelled") is True else {}),
                        }
                    else:
                        pending = next(
                            (item for item in session.get_pending_questions() if item.get("id") == question_id),
                            None,
                        )
                        if pending is not None and pending.get("questions"):
                            raise ValueError(
                                "this question is a multi-question form; send structured 'answers' "
                                f"(schemaVersion {pending.get('schemaVersion', 1)}) instead of plain text"
                            )
                    session.answer_question(question_id, answer)
                except ValueError as e:
                    output(error(cid, ctype, str(e)))
                else:
                    output(success(cid, ctype))
            elif ctype == "get_pending_questions":
                output(success(cid, ctype, {"questions": session.get_pending_questions()}))
            elif ctype == "login":
                provider = (cmd.get("provider") or "").strip()
                api_key = cmd.get("apiKey") or ""
                model_id = cmd.get("modelId") or cmd.get("model") or ""
                if not provider:
                    output(error(cid, ctype, "provider is required"))
                elif session.providers.get(provider) is None:
                    output(error(cid, ctype, f"unknown provider: {provider}"))
                elif session.model_registry.requires_api_key(provider) and not api_key:
                    output(error(cid, ctype, "apiKey is required"))
                else:
                    # Phase 30.5: validate BEFORE storing, then register/persist models.
                    adapter = session.providers[provider]
                    try:
                        ok, error_msg, fetched = await validate_and_fetch(
                            adapter, api_key, provider, model_id or None,
                        )
                    except Exception as exc:  # noqa: BLE001 - sanitize the raw exception
                        output(error(cid, ctype, _redact_credentials(str(exc), api_key)))
                        continue
                    if not ok:
                        # error_msg already classified by validate_and_fetch
                        # (e.g. "Authorization failed: …", "Validation failed: …");
                        # do NOT prepend another prefix — preserve the stable message.
                        output(error(cid, ctype, error_msg or "Authorization failed"))
                        continue
                    # Register + persist models on success (sanitize if persist raises).
                    if fetched:
                        try:
                            session.model_registry.register_models(provider, fetched)
                            session.model_registry.persist_models(provider, fetched)
                        except Exception as exc:  # noqa: BLE001
                            output(error(cid, ctype, _redact_credentials(str(exc), api_key)))
                            continue
                    # Store the key only after validation succeeds.
                    if api_key:
                        try:
                            session.model_registry.set_stored_api_key(provider, api_key)
                        except Exception as exc:  # noqa: BLE001
                            output(error(cid, ctype, _redact_credentials(str(exc), api_key)))
                            continue
                    # Success response: never echo keys/tokens.
                    resp_data: dict[str, Any] = {
                        "provider": provider,
                        "status": session.model_registry.get_provider_auth_status(provider),
                    }
                    if error_msg:
                        resp_data["warning"] = error_msg
                    output(success(cid, ctype, resp_data))
            elif ctype == "logout":
                provider = (cmd.get("provider") or "").strip()
                if not provider:
                    output(error(cid, ctype, "provider is required"))
                else:
                    session.model_registry.remove_provider_credentials(provider)
                    output(
                        success(
                            cid,
                            ctype,
                            {"provider": provider, "status": session.model_registry.get_provider_auth_status(provider)},
                        )
                    )
            elif ctype == "get_extensions":
                output(success(cid, ctype, session.resource_loader.get_extensions()))
            elif ctype == "get_skills":
                output(success(cid, ctype, session.resource_loader.get_skills()))
            elif ctype == "get_prompts":
                output(success(cid, ctype, session.resource_loader.get_prompts()))
            elif ctype == "get_themes":
                output(success(cid, ctype, session.resource_loader.get_themes()))
            elif ctype == "get_agents_files":
                output(success(cid, ctype, session.resource_loader.get_agents_files()))
            elif ctype == "invoke_skill":
                name = cmd.get("name", "")
                args_text = cmd.get("arguments", "") if isinstance(cmd.get("arguments"), str) else ""
                if not name:
                    output(error(cid, ctype, "name is required"))
                else:
                    result = await session.invoke_skill(name, args_text)
                    if result.get("ok"):
                        resp: dict[str, Any] = {
                            "name": result["name"],
                            "bodyLength": result["bodyLength"],
                            "baseDir": result["baseDir"],
                            "trustWarning": (
                                "Skill instructions are loaded as user input. "
                                "Review the skill before granting tool approval for file operations."
                            ),
                        }
                        # Forward skill metadata when available.
                        if "allowedTools" in result:
                            resp["allowedTools"] = result["allowedTools"]
                        if "disableModelInvocation" in result:
                            resp["disableModelInvocation"] = result["disableModelInvocation"]
                        output(success(cid, ctype, resp))
                    else:
                        err_msg = result.get("error", "unknown error")
                        err_type = result.get("errorType", "SkillError")
                        output(error(cid, ctype, f"{err_type}: {err_msg}"))
            else:
                output(error(cid, ctype or "unknown", f"Unknown command: {ctype}"))
        except EOFError:
            break
        except Exception as e:
            output(error(cid, ctype or "unknown", str(e)))
