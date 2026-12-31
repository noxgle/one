"""TUI-specific, owner-loop command adapter.

This module intentionally keeps the Textual loop away from AgentSession and its
loop-bound collaborators.  The public surface consists solely of JSON DTO
commands; it never returns an AgentSession, manager, registry, or settings
object.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import inspect
import json
import os
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from one.core.agent_session import approval_callback_origin
from one.core.agent_session_runtime import AgentSessionRuntimeHost, create_agent_session_runtime
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.oauth import OAuthError
from one.core.persistence import ensure_private_dir
from one.core.provider_login import entry_id as fetched_entry_id
from one.core.provider_login import run_oauth_login, validate_and_fetch
from one.core.session_manager import SessionManager, get_default_session_dir
from one.core.settings_manager import SettingsManager, model_identity, split_model_identity
from one.core.subagent_monitor import SubagentMonitor
from one.core.temperature import temperature_for_mode
from one.core.transcript_journal import TranscriptJournal
from one.core.types import ModelInfo
from one.mcp import McpManager
from one.resources.resource_loader import DefaultResourceLoader
from one.tools.index import DEFAULT_TOOL_NAMES, all_tools

# Command replies pass through the facade's 64 KiB DTO limit.  Leave room for
# the command envelope and sidebar rather than allowing 500 individually valid
# 32 KiB messages to make a reload impossible.
# This is deliberately below the facade's 64 KiB command envelope.  The value
# is enforced against the *whole JSON document*, not a convenient sub-list.
_SNAPSHOT_MAX_BYTES = 60 * 1024
_SNAPSHOT_ENTRY_MAX_BYTES = 3 * 1024
_SNAPSHOT_MESSAGES_MAX_BYTES = 36 * 1024
_MODELS_PAGE_SIZE = 100
# Model pages are returned through the facade's 64 KiB command DTO envelope.
# Keep enough headroom for that envelope and page metadata.  This limit applies
# to the complete response, rather than assuming a fixed number of entries fits.
_MODELS_PAGE_MAX_BYTES = 48 * 1024
_SESSION_LIST_PAGE_MAX_BYTES = 48 * 1024
_EVIDENCE_PAGE_CHARS = 12 * 1024
_EVIDENCE_PAGE_BYTES = 12 * 1024
_ASSISTANT_PAGE_ROWS = 96
_SIDEBAR_FAVORITE_MAX = 12
_ASSISTANT_PAGE_CACHE_BYTES = 128 * 1024
_ASSISTANT_MEASUREMENTS = 8
_STATUS_SNAPSHOT_MAX_BYTES = 48 * 1024
_STATUS_MCP_MAX_SERVERS = 32
_MONITOR_MAX_CHILDREN = 20
_MONITOR_MAX_TIMELINE = 2


def _bounded_snapshot_text(value: Any) -> str:
    text = value if isinstance(value, str) else ""
    encoded = text.encode("utf-8")
    if len(encoded) <= _SNAPSHOT_ENTRY_MAX_BYTES:
        return text
    return encoded[:_SNAPSHOT_ENTRY_MAX_BYTES].decode("utf-8", "ignore") + "\n<truncated>"


def _snapshot_size(value: dict[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))


def _evidence_display(value: Any, key: str = "") -> Any:
    """Allow only sanitized result values; evidence metadata never enters the UI."""
    blocked = {"args", "status", "token", "secret", "password", "authorization", "apikey", "api_key"}
    if key.lower().replace("-", "_") in blocked:
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(name): _evidence_display(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_evidence_display(item) for item in value]
    return value if value is None or isinstance(value, (str, int, float, bool)) else str(value)


def _utf8_page(text: str, offset: int) -> tuple[str, int | None, int]:
    """Page sanitized text by UTF-8 bytes, never splitting a codepoint."""
    raw = text.encode("utf-8")
    if offset > len(raw):
        raise ValueError("invalid evidence offset")
    try:
        # An offset supplied by an external caller must also be a codepoint
        # boundary. Otherwise the old retry loop returned an empty page forever.
        raw[:offset].decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError("invalid evidence offset") from error
    end = min(offset + _EVIDENCE_PAGE_BYTES, len(raw))
    while end > offset:
        try:
            chunk = raw[offset:end].decode("utf-8")
            return chunk, (end if end < len(raw) else None), len(raw)
        except UnicodeDecodeError:
            end -= 1
    return "", (offset if offset < len(raw) else None), len(raw)


def _assistant_text(message: Any) -> str | None:
    """Return only canonical assistant prose; never stringify tool structures."""
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part["text"] for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return None


def _is_paged_assistant(message: Any) -> bool:
    text = _assistant_text(message)
    return bool(text is not None and (message.get("stopReason") == "completed" or len(text.encode("utf-8")) > 8 * 1024))


def _wrap_assistant_rows(text: str, width: int) -> list[str]:
    """Measure literal prose into terminal-cell rows without dropping spaces."""
    from rich.cells import cell_len

    rows: list[str] = []
    for logical in text.split("\n"):
        if not logical:
            rows.append("")
            continue
        row = ""
        cells = 0
        for character in logical:
            character_cells = max(0, cell_len(character))
            if row and cells + character_cells > width:
                rows.append(row)
                row, cells = "", 0
            row += character
            cells += character_cells
        rows.append(row)
    return rows or [""]


def _fit_assistant_rows(rows: list[str], envelope: dict[str, Any]) -> list[str]:
    """Keep an assistant-page JSON document below its 12 KiB transport budget."""
    selected: list[str] = []
    for row in rows:
        candidate = [*selected, row]
        if len(json.dumps({**envelope, "rows": candidate}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > _EVIDENCE_PAGE_BYTES:
            break
        selected = candidate
    return selected


def _safe_startup_projection(value: Any) -> dict[str, Any]:
    """Bound startup diagnostics without carrying loader/MCP implementation data."""
    if not isinstance(value, dict):
        return {"mcpErrors": [], "resourceDiagnostics": {}}
    errors = value.get("mcpErrors")
    diagnostics = value.get("resourceDiagnostics")
    return {
        "mcpErrors": [_bounded_snapshot_text(item)[:512] for item in errors[:8]] if isinstance(errors, list) else [],
        "resourceDiagnostics": {
            str(name)[:128]: [_bounded_snapshot_text(item)[:512] for item in entries[:8]]
            for name, entries in diagnostics.items() if isinstance(entries, list)
        } if isinstance(diagnostics, dict) else {},
    }


def _fit_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Hard-fit a complete snapshot while retaining state/identity and newest UI."""
    if _snapshot_size(snapshot) <= _SNAPSHOT_MAX_BYTES:
        return snapshot
    result = dict(snapshot)
    # Drop optional display projections before transcript entries.  A resync is
    # useful only if it still contains the newest conversation and controls.
    for field in ("startup", "mcp", "monitor"):
        if _snapshot_size(result) <= _SNAPSHOT_MAX_BYTES:
            break
        result[field] = [] if isinstance(result.get(field), list) else {"displayOmitted": True}
    if _snapshot_size(result) > _SNAPSHOT_MAX_BYTES and isinstance(result.get("sidebar"), dict):
        sidebar = result["sidebar"]
        result["sidebar"] = {key: sidebar[key] for key in ("sessionId", "model", "streaming", "compacting") if key in sidebar}
    messages = list(result.get("messages", []))
    # Drop oldest content first: a resync remains useful when it preserves the
    # current/latest transcript rather than an arbitrary front prefix.
    omitted = 0
    while messages and _snapshot_size({**result, "messages": messages}) > _SNAPSHOT_MAX_BYTES:
        messages.pop(0)
        omitted += 1
    if omitted:
        marker = {"role": "custom", "content": f"<{omitted} earlier transcript entries omitted by snapshot budget>"}
        while messages and _snapshot_size({**result, "messages": [marker, *messages]}) > _SNAPSHOT_MAX_BYTES:
            messages.pop(0)
            omitted += 1
            marker["content"] = f"<{omitted} earlier transcript entries omitted by snapshot budget>"
        messages.insert(0, marker)
    result["messages"] = messages
    # Bounded projections above should make this unnecessary, but an explicit
    # degradation path protects future additions and pathological escaped text.
    for field in ("startup", "mcp", "monitor", "sidebar"):
        if _snapshot_size(result) <= _SNAPSHOT_MAX_BYTES:
            break
        value = result.get(field)
        if field == "sidebar" and isinstance(value, dict):
            result[field] = {key: value[key] for key in ("sessionId", "model", "streaming", "compacting") if key in value}
        else:
            result[field] = {"displayOmitted": True} if isinstance(value, dict) else []
    # The envelope itself is always valid and stateful; never throw from a
    # presentation request.  The fallback is only reachable for hostile scalar
    # state introduced by a future field.
    if _snapshot_size(result) > _SNAPSHOT_MAX_BYTES:
        result = {
            "epoch": int(snapshot.get("epoch", 0)), "sidebar": {"displayOmitted": True},
            "messages": [{"role": "custom", "content": "<snapshot display content omitted by budget>"}],
            "models": {"count": 0, "paged": True}, "questions": snapshot.get("questions", [])[:16],
            "approval": snapshot.get("approval"), "snapshotOmitted": True,
        }
    return result


@dataclass(frozen=True, slots=True)
class TuiBootstrap:
    cwd: str
    agent_dir: str
    session_path: str | None
    session_dir: str | None
    provider: str | None
    model: str | None
    api_key: str | None
    thinking: str | None
    temperature: float | None
    temperature_mode: str | None
    tools: tuple[str, ...]
    # An empty ``tools`` tuple normally means the CLI did not constrain tool
    # selection.  Keep --no-tools distinct: it deliberately creates a session
    # with no built-in tools.
    no_tools: bool = False
    no_session: bool = False
    no_mcp: bool = False
    no_subagents: bool = False
    no_bash_output: bool = False
    # Legacy alias: True means approval on + autonomy off (historical cooperation).
    cooperation: bool = False
    # Independent per-run overrides; ``None`` follows stored configuration.
    tool_approval: bool | None = None
    agent_autonomous: bool | None = None
    continue_session: bool = False
    resume: bool = False
    fork: str | None = None
    scoped_models: tuple[str, ...] = ()
    extensions: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    prompt_templates: tuple[str, ...] = ()
    themes: tuple[str, ...] = ()
    no_extensions: bool = False
    no_skills: bool = False
    no_prompt_templates: bool = False
    no_themes: bool = False
    system_prompt: str | None = None
    append_system_prompt: str | None = None
    preset: str | None = None
    # CLI image paths are intentionally imported by the owner loop when the
    # first TUI prompt is sent.  They must not be imported on Textual's loop.
    initial_image_paths: tuple[str, ...] = ()


class TuiRuntimeHost:
    """Explicit command implementation living entirely on the runtime loop."""

    # The facade must not attach a second direct monitor listener: this host
    # forwards identity-only invalidations via session events and owns rebinding.
    owns_monitor_events = True

    def __init__(
        self,
        host: AgentSessionRuntimeHost,
        mcp: McpManager | None,
        startup: dict[str, Any] | None = None,
        *,
        run_tool_approval: bool | None = None,
        run_agent_autonomous: bool | None = None,
    ) -> None:
        self._host = host
        self._mcp = mcp
        self._startup = startup or {"mcpErrors": [], "resourceDiagnostics": {}}
        # Per-run CLI overrides.  ``None`` follows stored configuration and is
        # never persisted by the host.
        self._run_tool_approval = run_tool_approval
        self._run_agent_autonomous = run_agent_autonomous
        self._epoch = 0
        self._approvals: deque[dict[str, Any]] = deque()
        self._approval_active: dict[str, Any] | None = None
        self._approval_counter = 0
        self._initial_image_paths: tuple[str, ...] = ()
        self._disposed = False
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._off_session: Any = None
        self._off_monitor: Any = None
        self._sidebar_expensive: dict[str, Any] | None = None
        # T043: zeroed health defaults so the sidebar always carries the keys,
        # even before the first expensive refresh runs.
        self._context_health_default: dict[str, Any] = {
            "ledgerUsage": None, "ledgerCap": None, "ledgerPercent": None,
            "evidenceUsageBytes": 0, "evidencePercent": None, "sessionBytes": 0,
            "avgGrowthTokensPerTurn": None, "consecutiveFailures": 0,
            "lastFailure": None, "lastTier": None, "healthWarnings": [],
        }
        self._sidebar_refresh_task: asyncio.Task[None] | None = None
        self._sidebar_refresh_epoch = 0
        self._sidebar_refresh_dirty = False
        # Display-only transcript journal (never provider context).  The TUI
        # reads bounded pages from it; the session JSONL remains authoritative.
        self._transcript_journal: TranscriptJournal | None = None
        self._transcript_open_block: int | None = None
        self._transcript_thinking_block: int | None = None
        self._transcript_tool_blocks: dict[str, int] = {}
        self._journal_enabled_cache: tuple[Any, bool] | None = None
        self._transcript_had_delta = False
        self._transcript_last_assistant: tuple[int, str] | None = None
        self._transcript_replayed_assistant: int | None = None
        # These caches contain only already-safe assistant prose pages and
        # measurement metadata.  They are bounded; canonical text remains in
        # the session/persisted transcript, never in this presentation cache.
        self._assistant_page_cache: OrderedDict[tuple[str, int, int, int], tuple[list[str], int, int]] = OrderedDict()
        self._assistant_page_cache_bytes = 0
        self._assistant_measurements: OrderedDict[tuple[str, int], int] = OrderedDict()
        self._bind_session_events()
        self._bind_monitor()

    def subscribe(self, listener: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        """Subscribe to detached current-session events without exposing it."""
        self._listeners.append(listener)

        def off() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return off

    def _journal_user_message(self, text: str) -> None:
        if not self._journal_enabled() or not isinstance(text, str) or not text.strip():
            return
        try:
            self._journal().append_block("user", text)
        except Exception:
            pass

    def _journal_enabled(self) -> bool:
        """True only when the user opted into the journal transcript."""
        session = self._session()
        cached = self._journal_enabled_cache
        if cached is not None and cached[0] is session:
            return cached[1]
        settings = getattr(session, "settings_manager", None)
        getter = getattr(settings, "get_tui_transcript_journal", None)
        enabled = bool(getter()) if callable(getter) else False
        self._journal_enabled_cache = (session, enabled)
        return enabled

    def _journal(self) -> TranscriptJournal:
        if self._transcript_journal is None:
            session = self._session()
            session_file = getattr(session, "session_file", None) or getattr(session, "sessionFile", None)
            journal = TranscriptJournal(str(session_file) if session_file else None)
            self._transcript_journal = journal
            self._transcript_open_block = None
            self._transcript_thinking_block = None
            self._transcript_tool_blocks = {}
            self._transcript_had_delta = False
            self._transcript_last_assistant = None
            self._transcript_replayed_assistant = None
            self._seed_journal_from_messages(journal, session)
        return self._transcript_journal

    def _seed_journal_from_messages(self, journal: TranscriptJournal, session: Any) -> None:
        """Populate a brand-new sidecar from durable history for a resumed session."""
        try:
            if journal.block_count() > 0:
                return
            session_id = str(getattr(session, "session_id", "") or "")
            if session_id and journal.state_get("seededSession") == session_id:
                return
            messages = getattr(session, "messages", None)
            if not isinstance(messages, list) or not messages:
                return
            for message in messages[-400:]:
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                content = message.get("content", "")
                if isinstance(content, list):
                    content = "".join(
                        str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") == "text"
                    )
                if role in {"user", "assistant", "custom"}:
                    text = str(content or "")
                    if role == "assistant" and isinstance(message.get("_nativeToolCalls"), list) and not text.strip():
                        continue
                    if role == "assistant" and message.get("stopReason") == "abort" and text == "Request aborted.":
                        journal.append_block("status", "Previous request was aborted.")
                        continue
                    if text.strip():
                        kind = "user" if role == "user" else "assistant"
                        journal.append_block(kind, text)
                elif role == "toolResult":
                    display = str(content or "")
                    try:
                        payload = json.loads(display)
                    except (TypeError, ValueError):
                        payload = None
                    if isinstance(payload, dict):
                        value = payload.get("outputText", payload.get("error", payload.get("result", display)))
                        if isinstance(value, str):
                            display = value
                    journal.append_block("tool_result", display)
                elif role == "bashExecution":
                    journal.append_block("bash", f"/bash {message.get('command', '')}")
                    output = str(message.get("output", "") or "")
                    if output.strip():
                        journal.append_block("tool_result", output)
            if session_id:
                journal.state_set("seededSession", session_id)
        except Exception:
            # Seeding is best-effort presentation only.
            pass

    def _close_journal(self) -> None:
        journal = getattr(self, "_transcript_journal", None)
        if journal is not None:
            try:
                journal.close()
            except Exception:
                pass
            self._transcript_journal = None
        self._transcript_open_block = None
        self._transcript_thinking_block = None
        self._transcript_tool_blocks = {}

    def _reset_journal_session(self) -> None:
        """Close open stream blocks and start a fresh session journal."""
        self._journal_enabled_cache = None
        self._close_journal()

    def _journal_event(self, event: dict[str, Any]) -> None:
        """Mirror a display event into the transcript journal."""
        if not self._journal_enabled():
            return
        try:
            journal = self._journal()
        except Exception:
            return
        event_type = event.get("type")
        try:
            if event_type == "message_start":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role", event.get("role")) == "assistant":
                    self._transcript_thinking_block = None
                    if self._transcript_open_block is not None:
                        journal.close_block(self._transcript_open_block)
                        try:
                            if journal.block_text(self._transcript_open_block):
                                self._transcript_replayed_assistant = self._transcript_open_block
                        except Exception:
                            pass
                    self._transcript_open_block = None
                    self._transcript_had_delta = False
            elif event_type == "message_update":
                nested = event.get("assistantMessageEvent")
                if isinstance(nested, dict) and nested.get("type") == "text_delta":
                    delta = str(nested.get("delta", ""))
                    if delta:
                        if self._transcript_thinking_block is not None:
                            journal.close_block(self._transcript_thinking_block)
                            self._transcript_thinking_block = None
                        if self._transcript_open_block is None:
                            self._transcript_open_block = journal.open_block("assistant")
                        self._transcript_had_delta = True
                        journal.append_delta(self._transcript_open_block, delta)
            elif event_type == "thinking_delta":
                delta = str(event.get("delta", ""))
                if delta:
                    if self._transcript_thinking_block is None:
                        self._transcript_thinking_block = journal.open_block("thinking")
                    journal.append_delta(self._transcript_thinking_block, delta)
            elif event_type == "tool_call_start":
                if self._transcript_open_block is not None:
                    journal.close_block(self._transcript_open_block)
                    self._transcript_open_block = None
                if self._transcript_thinking_block is not None:
                    journal.close_block(self._transcript_thinking_block)
                    self._transcript_thinking_block = None
                tool = str(event.get("tool") or "tool")
                call_id = str(event.get("toolCallId") or "")
                args = str(event.get("displayArgs") or "")
                block = journal.open_block("tool", f"Tool: ○ {tool}\n{args}".rstrip(), {"tool": tool})
                self._transcript_tool_blocks[call_id] = block
            elif event_type == "tool_call_end":
                tool = str(event.get("tool") or "tool")
                call_id = str(event.get("toolCallId") or "")
                ok = bool(event.get("ok", False))
                result = event.get("result") if isinstance(event.get("result"), dict) else {}
                output = result.get("outputText" if ok else "error")
                if not isinstance(output, str):
                    output = event.get("outputText" if ok else "error")
                if not isinstance(output, str):
                    output = ""
                block = self._transcript_tool_blocks.pop(call_id, None)
                if block is None and self._transcript_tool_blocks:
                    # Native tool calls arrive in order; fall back to the oldest.
                    oldest_key = next(iter(self._transcript_tool_blocks))
                    block = self._transcript_tool_blocks.pop(oldest_key)
                if block is None:
                    block = journal.open_block("tool", f"Tool: ○ {tool}", {"tool": tool})
                meta: dict[str, Any] = {"tool": tool, "status": "ok" if ok else "error"}
                evidence_id = event.get("evidenceId") or result.get("evidenceId")
                if isinstance(evidence_id, str) and evidence_id:
                    meta["evidenceId"] = evidence_id
                    meta["links"] = [
                        {
                            "row": 0,
                            "token": f"ev-{evidence_id[:64]}",
                            "label": "[view]",
                            "action": "open_evidence_link",
                            "target": f"ev:{evidence_id}",
                        }
                    ]
                elif event.get("evidenceUnavailable"):
                    meta["links"] = [
                        {
                            "row": 0,
                            "token": "ev-unavailable",
                            "label": "[view]",
                            "action": "open_evidence_link",
                            "target": "ev:",
                        }
                    ]
                journal.set_body(
                    block,
                    f"Tool: {'✓' if ok else '×'} {tool}\n{output}".rstrip(),
                    meta,
                )
                journal.close_block(block)
            elif event_type == "message_end":
                message = event.get("message")
                if isinstance(message, dict) and message.get("role", event.get("role")) == "assistant":
                    ended_block = self._transcript_open_block
                    if ended_block is not None:
                        journal.close_block(ended_block)
                        self._transcript_open_block = None
                    if self._transcript_thinking_block is not None:
                        journal.close_block(self._transcript_thinking_block)
                        self._transcript_thinking_block = None
                    # AgentSession can replay an already streamed answer as a
                    # fresh message_start/update/end sequence. Keep one block
                    # with the complete text instead of showing it twice.
                    replayed = self._transcript_replayed_assistant
                    self._transcript_replayed_assistant = None
                    if ended_block is not None and replayed is not None and replayed != ended_block:
                        try:
                            old_text = journal.block_text(replayed)
                            new_text = journal.block_text(ended_block)
                            if old_text and new_text and (new_text.startswith(old_text) or old_text.startswith(new_text)):
                                journal.delete_block(replayed)
                        except Exception:
                            pass
                    if ended_block is not None:
                        try:
                            text_now = journal.block_text(ended_block)
                            if text_now:
                                self._transcript_last_assistant = (ended_block, text_now)
                        except Exception:
                            pass
                    if not self._transcript_had_delta and not event.get("suppressed", False):
                        content = message.get("content", "")
                        if isinstance(content, list):
                            content = "".join(
                                str(part.get("text", ""))
                                for part in content
                                if isinstance(part, dict) and part.get("type") == "text"
                            )
                        text = str(content or "").strip()
                        if text:
                            journal.append_block("assistant", text)
                    self._transcript_had_delta = False
            elif event_type in {"turn_end", "agent_end", "error"}:
                for block in (self._transcript_open_block, self._transcript_thinking_block):
                    if block is not None:
                        journal.close_block(block)
                self._transcript_open_block = None
                self._transcript_thinking_block = None
            elif event_type == "compaction_end":
                # Issue #130: no producer puts a human sentence in a
                # ``compaction_end`` ``message``; the outcome is carried by the
                # projected ``result``, which the UI renders as its own human
                # status line.  Falling back to ``reason`` here journaled a bare
                # machine label (``auto_preflight``) next to that line.  Journal
                # human prose only.
                text = str(event.get("message") or event.get("warning") or event.get("error") or "")
                if text:
                    journal.append_block("status", text)
            elif event_type == "subagent_start":
                child = str(event.get("sessionId") or "")
                link = {
                    "row": 0,
                    "token": f"agent-{child[:64]}",
                    "label": "[view]",
                    "action": "open_agent_link",
                    "target": f"agent:{child}",
                }
                if child and self._transcript_tool_blocks:
                    # Attach the link to the spawn_subagent block when it is
                    # still active; otherwise add a bounded status block.
                    block = next(iter(self._transcript_tool_blocks.values()))
                    journal.update_meta(block, {"links": [link]})
                else:
                    journal.append_block("status", f"Subagent: {child}", {"links": [link]})
            elif event_type == "plan_update":
                plan = event.get("plan")
                if isinstance(plan, str) and plan:
                    journal.append_block("status", f"Plan:\n{plan}")
            elif event_type == "ask_user_answered":
                journal.append_block("status", f"[AskUser] answer: {event.get('answer')}")
            elif event_type == "extension_ui_request":
                journal.append_block("status", f"[ExtUI] {event.get('extension', 'unknown')}")
        except Exception:
            # Journal failures must never break session event delivery.
            pass

    def transcript_page(
        self,
        direction: str,
        cursor: Any,
        limit: Any,
        width: Any,
        epoch: Any,
    ) -> dict[str, Any]:
        """Return one bounded page of journal display rows (read-only)."""
        if type(epoch) is not int or epoch != self._epoch:
            raise ValueError("stale or invalid transcript request")
        if not self._journal_enabled():
            raise ValueError("transcript journal is disabled")
        if direction not in {"tail", "before", "after"}:
            raise ValueError("invalid transcript page direction")
        if direction == "tail" and cursor is not None and type(cursor) is not str:
            raise ValueError("transcript tail cursor must be an opaque cursor string or None")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("invalid transcript page limit")
        if not isinstance(width, int) or isinstance(width, bool) or not 1 <= width <= 512:
            raise ValueError("invalid transcript page width")
        if direction == "tail":
            page = self._journal().tail_page(limit, width, cursor=cursor or None)
        elif direction == "before":
            if not isinstance(cursor, str):
                raise ValueError("invalid transcript page cursor")
            page = self._journal().page_before(cursor, limit, width)
        else:
            if not isinstance(cursor, str):
                raise ValueError("invalid transcript page cursor")
            page = self._journal().page_after(cursor, limit, width)
        return self._json(
            {
                "epoch": self._epoch,
                **page,
            },
            maximum=_SNAPSHOT_MESSAGES_MAX_BYTES + 64 * 1024,
        )

    def transcript_local(self, epoch: Any, kind: Any, text: Any, links: Any = None) -> dict[str, Any]:
        """Append one local (TUI-generated) display block to the journal."""
        if type(epoch) is not int or epoch != self._epoch:
            raise ValueError("stale or invalid transcript request")
        if not self._journal_enabled():
            raise ValueError("transcript journal is disabled")
        if kind not in {"status", "bash", "tool_result", "user", "custom"}:
            raise ValueError("invalid transcript block kind")
        if not isinstance(text, str):
            raise ValueError("invalid transcript block text")
        if len(text.encode("utf-8")) > 64 * 1024:
            text = text.encode("utf-8")[:64 * 1024].decode("utf-8", "ignore")
        meta: dict[str, Any] = {}
        if isinstance(links, list):
            meta["links"] = links
        block = self._journal().append_block(str(kind), text, meta)
        return {"epoch": self._epoch, "ok": True, "blockId": block}

    def transcript_clear(self, epoch: Any) -> dict[str, Any]:
        """Clear the display journal for the current session."""
        if type(epoch) is not int or epoch != self._epoch:
            raise ValueError("stale or invalid transcript request")
        if not self._journal_enabled():
            raise ValueError("transcript journal is disabled")
        journal = self._journal()
        journal.clear()
        journal.state_set("seededSession", str(getattr(self._session(), "session_id", "") or ""))
        return {"epoch": self._epoch, "ok": True}

    def _bind_session_events(self) -> None:
        """Bridge only the current session, rejecting callbacks in flight at a rebind."""
        if callable(self._off_session):
            self._off_session()
        self._off_session = None
        if self._disposed:
            return
        session = self._session()
        if session is None:
            return
        epoch = self._epoch
        subscribe = getattr(session, "subscribe", None)
        if not callable(subscribe):
            return
        source_session_id = str(getattr(session, "session_id", "") or "")
        # The session must be able to close transport waiters when the approval
        # axis is disabled; and the transport must exist before approval is on.
        session.pending_approval_closer = self._close_waits
        self._apply_control_state(session)
        self._apply_tool_batch_concurrency_capability(session)

        def forwarded(event: dict[str, Any]) -> None:
            if self._epoch != epoch or self._session() is not session:
                return
            stamped = dict(event)
            if (
                stamped.get("type") == "message_end"
                and not stamped.get("suppressed", False)
                and _is_paged_assistant(stamped.get("message"))
            ):
                ref = self._completed_ref(stamped["message"])
                if ref is not None:
                    stamped["completed"] = True
                    stamped["completedRef"] = ref
                    stamped["completedSource"] = source_session_id
            self._journal_event(stamped)
            if stamped.get("type") in {
                "agent_end", "turn_end", "error", "compaction_end", "compaction_failed", "temperature_change",
                "cooperation_changed", "tool_approval_changed", "agent_autonomy_changed",
                "provider_request_end", "tool_call_end",
                "parent_input_requested", "parent_input_resolved", "parent_input_cancelled",
                "subagent_policy_changed", "task_dispatch_paused", "task_dispatch_resumed",
                "task_resumed", "task_resolved", "task_dispatch_attempt_started",
            }:
                self._schedule_sidebar_refresh(epoch)
            elif stamped.get("type") == "model_change":
                # The token estimate is model-independent, but its percentage
                # is not. Refresh it now while retaining cached session stats.
                self._refresh_sidebar_context()
                for listener in tuple(self._listeners):
                    listener({"type": "status_invalidated", "epoch": epoch})
            # Keep event sessionId (for child/monitor identities) intact while
            # attaching the authoritative owner-session identity separately.
            stamped["epoch"] = epoch
            stamped["sourceSessionId"] = source_session_id
            for listener in tuple(self._listeners):
                listener(stamped)

        self._off_session = subscribe(forwarded)
        mcp = self._mcp
        set_availability = getattr(mcp, "set_availability_callback", None)
        if callable(set_availability):
            def mcp_availability(notice: dict[str, Any]) -> None:
                if self._session() is session and self._epoch == epoch:
                    session._emit({"type": "mcp_availability", **notice})
            set_availability(mcp_availability)

    def _apply_control_state(self, session: Any) -> None:
        """Apply stored settings and per-run overrides to a session's axes.

        The approval transport is bound (or removed) alongside the axis so the
        gate can never be active without a way to answer it.  Neither axis is
        derived from the other.
        """
        approval = self._run_tool_approval
        if approval is None:
            settings = getattr(session, "settings_manager", None)
            getter = getattr(settings, "get_tool_approval", None)
            approval = bool(getter()) if callable(getter) else False
        autonomous = self._run_agent_autonomous
        if autonomous is None:
            autonomous = bool(getattr(session, "agent_autonomous", True))

        bind = getattr(session, "bind_approval_callback", None)
        if callable(bind):
            if approval and getattr(session, "approval_callback", None) is None:
                bind(self._approval_callback)
            elif not approval and getattr(session, "approval_callback", None) is not None:
                bind(None)
        set_approval = getattr(session, "set_tool_approval_enabled", None)
        if callable(set_approval):
            set_approval(bool(approval), reason="Tool approval disabled")
        set_autonomy = getattr(session, "set_agent_autonomous", None)
        if callable(set_autonomy):
            set_autonomy(bool(autonomous))

    def _apply_tool_batch_concurrency_capability(self, session: Any) -> None:
        """Declare whether this renderer can show a concurrent tool batch.

        Bounded parallel dispatch (Issue #98) can emit every ``tool_call_start``
        of a batch before any completion.  The transcript journal keys its open
        tool blocks by ``toolCallId``, so it correlates that stream correctly.
        The direct transcript keeps one active tool block and would finalize the
        wrong one, so with the journal disabled the session must keep native
        batches sequential.
        """
        setter = getattr(session, "set_tool_batch_concurrency_supported", None)
        if not callable(setter):
            return
        setter(self._journal_enabled())

    def _schedule_sidebar_refresh(self, epoch: int) -> None:
        """Coalesce owner-loop context/stat refreshes during a busy turn.

        The UI only reads this projection.  Context estimation can inspect
        history, so it must neither run in paint nor once for every token/tool.
        """
        self._sidebar_refresh_epoch = epoch
        self._sidebar_refresh_dirty = True
        task = self._sidebar_refresh_task
        if task is not None and not task.done() and epoch != getattr(task, "_one_epoch", epoch):
            task.cancel()
            task = None
        if task is None or task.done():
            self._sidebar_refresh_task = asyncio.create_task(self._refresh_sidebar_later(epoch))
            setattr(self._sidebar_refresh_task, "_one_epoch", epoch)

    async def _refresh_sidebar_later(self, epoch: int) -> None:
        try:
            await asyncio.sleep(0.75)
            if self._disposed or epoch != self._epoch or epoch != self._sidebar_refresh_epoch:
                return
            # Keep the last known projection visible while the coalesced owner
            # refresh is pending; never replace it with an "unknown" gauge on
            # every tool/provider event.
            self._sidebar_refresh_dirty = False
            self._refresh_sidebar_expensive()
            if epoch == self._epoch and not self._disposed:
                for listener in tuple(self._listeners):
                    listener({"type": "status_invalidated", "epoch": epoch})
        finally:
            if self._sidebar_refresh_task is asyncio.current_task():
                self._sidebar_refresh_task = None
            if self._sidebar_refresh_dirty and not self._disposed and epoch == self._epoch:
                self._schedule_sidebar_refresh(epoch)

    def _bind_monitor(self) -> None:
        """Forward monitor invalidations from the current owner session."""
        if callable(self._off_monitor):
            self._off_monitor()
        self._off_monitor = None
        if self._disposed:
            return
        session = self._session()
        if session is None:
            return
        epoch = self._epoch
        monitor = getattr(session, "subagent_monitor", None)
        subscribe = getattr(monitor, "subscribe", None)
        if not callable(subscribe):
            return

        def invalidated(notice: dict[str, Any]) -> None:
            # An old monitor callback may already be in flight during a switch.
            # Never stamp it with the new epoch when the facade publishes it.
            if self._epoch != epoch or self._session() is not session:
                return
            session._emit({
                "type": "subagent_monitor_invalidated",
                "sessionId": notice.get("sessionId"),
                "revision": notice.get("revision"),
                "changeType": notice.get("type"),
            })

        self._off_monitor = subscribe(invalidated)

    @staticmethod
    def _json(value: Any, *, maximum: int = 48 * 1024) -> Any:
        """Return a detached, bounded JSON DTO for command replies."""
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > maximum:
            raise RuntimeError("TUI command reply exceeded its transport budget")
        return json.loads(encoded)

    def _session(self) -> Any:
        return self._host.session

    async def dispatch(self, command: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The complete TUI command grammar; no reflective dispatch exists here."""
        if command == "checkpoints":
            return self.checkpoints(payload)
        if command == "snapshot" and not payload:
            return await self.snapshot()
        if command == "status_snapshot" and not payload:
            return self.status_snapshot()
        if command == "run_history_page" and set(payload) == {"epoch", "run_id", "offset", "limit"}:
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            from one.core.sdk import run_history_page

            limit = payload["limit"]
            while True:
                page = run_history_page(self._session(), payload["run_id"], payload["offset"], limit)
                try:
                    return self._json({"epoch": self._epoch, **page})
                except RuntimeError:
                    if limit == 1:
                        raise
                    limit = max(1, limit // 2)
        if command == "run_tree_page" and set(payload) == {"epoch", "offset", "limit"}:
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            context = getattr(self._session(), "_run_context", None)
            if context is None:
                context = getattr(self._session(), "_last_run_context", None)
            if context is None:
                return {"epoch": self._epoch, "available": False}
            # Keep the page below both the host and threaded transport budgets,
            # even when individual fields contain multibyte characters.
            limit = payload["limit"]
            page = context.tree_snapshot(offset=payload["offset"], limit=limit)
            while True:
                try:
                    return self._json({"epoch": self._epoch, "available": True, **page})
                except RuntimeError:
                    if limit == 1:
                        raise
                    limit = max(1, limit // 2)
                    page = context.tree_snapshot(offset=payload["offset"], limit=limit)
        if command in {"cancel_run", "cancel_run_subtree"}:
            expected = {"epoch", "run_id"} | ({"node_id"} if command == "cancel_run_subtree" else set())
            if set(payload) != expected:
                raise ValueError("invalid TUI runtime command payload")
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                return {"epoch": self._epoch, "accepted": False}
            context = getattr(self._session(), "_run_context", None)
            if context is None or not isinstance(payload["run_id"], str) or payload["run_id"] != context.run_id:
                return {"epoch": self._epoch, "accepted": False}
            node_id = payload.get("node_id", context.root_id)
            if not isinstance(node_id, str):
                return {"epoch": self._epoch, "accepted": False}
            try:
                context.node(node_id)
            except KeyError:
                return {"epoch": self._epoch, "accepted": False}
            context.cancel_tasks_subtree(node_id, "user_cancelled")
            return {"epoch": self._epoch, "accepted": True}
        if command == "pending_parent_inputs" and set(payload) == {"epoch"}:
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            getter = getattr(self._session(), "get_pending_parent_inputs", None)
            requests = getter() if callable(getter) else []
            # Detached, bounded display DTO: no live session/runtime objects.
            bounded = []
            for item in (requests if isinstance(requests, list) else [])[:32]:
                if not isinstance(item, dict):
                    continue
                entry: dict[str, Any] = {}
                for key in (
                    "requestId", "taskId", "attemptId", "graphId", "question", "reason",
                    "blocking", "recommendation", "alternatives", "sourceSessionId",
                    "sourceRunNodeId", "parentSessionId", "status", "answer",
                    "cancelled", "resolution", "escalated",
                ):
                    value = item.get(key)
                    if key in {"alternatives", "escalated"}:
                        if isinstance(value, list):
                            entry[key] = [str(v)[:500] for v in value[:16] if isinstance(v, str)]
                    elif value is None or isinstance(value, (str, bool, int, float)):
                        entry[key] = value
                bounded.append(entry)
            return self._json({"epoch": self._epoch, "available": True, "requests": bounded})

        if command == "task_graph_snapshot" and set(payload) == {"epoch", "graph_id", "offset", "limit", "revision"}:
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            from one.core.task_graph_service import MAX_GRAPH_PAGE_SIZE, graph_page

            limit = payload["limit"]
            if type(limit) is not int or limit < 1:
                raise ValueError("invalid task graph page limit")
            limit = min(limit, MAX_GRAPH_PAGE_SIZE)
            page = graph_page(self._session(), payload["graph_id"], payload["offset"], limit,
                              revision=payload["revision"])
            while True:
                try:
                    return self._json({"epoch": self._epoch, **page})
                except RuntimeError:
                    if limit == 1:
                        raise
                    limit = max(1, limit // 2)
                    page = graph_page(self._session(), payload["graph_id"], payload["offset"], limit,
                                      revision=payload["revision"])
        if command == "agents_page" and set(payload) == {"offset", "epoch"}:
            if payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            return self._json({"epoch": self._epoch, **self._session().subagent_monitor.list_children(payload["offset"])}, maximum=192 * 1024)
        if command == "agent_link_page" and set(payload) == {"session_id", "epoch"}:
            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            if not isinstance(payload["session_id"], str):
                raise ValueError("Invalid agent ID")
            page = self._session().subagent_monitor.page_for_child(payload["session_id"])
            return self._json({"epoch": self._epoch, "page": page}, maximum=192 * 1024)
        if command == "agent_inspector_page" and set(payload) == {"session_id", "cursor", "part", "epoch"}:
            if payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            session = self._session()
            show = getattr(getattr(session, "settings_manager", None), "get_bash_show_output", lambda: True)()
            page = session.subagent_monitor.history.inspector_page(payload["session_id"], payload["cursor"], payload["part"], show_results=show)
            return self._json({"epoch": self._epoch, **page}, maximum=240 * 1024)
        if command == "agent_prompt_page" and set(payload) == {"session_id", "offset", "epoch"}:
            if payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            page = self._session().subagent_monitor.history.prompt_page(payload["session_id"], payload["offset"])
            return self._json({"epoch": self._epoch, **page}, maximum=192 * 1024)
        if command == "agent_history_page" and set(payload) == {"session_id", "cursor", "part", "epoch"}:
            if payload["epoch"] != self._epoch:
                raise ValueError("Session changed")
            session = self._session()
            show = getattr(getattr(session, "settings_manager", None), "get_bash_show_output", lambda: True)()
            page = session.subagent_monitor.history.page(payload["session_id"], payload["cursor"], payload["part"], show_results=show)
            return self._json({"epoch": self._epoch, **page}, maximum=192 * 1024)
        if command == "monitor_snapshot" and not payload:
            return self.monitor_snapshot()
        if command == "prompt" and set(payload) in ({"text"}, {"text", "images"}):
            return await self.prompt(payload["text"], images=payload.get("images"))
        if command == "abort" and not payload:
            return await self.abort()
        if command == "models_page" and set(payload) == {"offset", "limit"}:
            return self.models_page(payload["offset"], payload["limit"])
        if command == "models_entries" and set(payload) == {"offset", "limit"}:
            return await self.models_entries(payload["offset"], payload["limit"])
        if command == "evidence_page" and set(payload) == {"evidence_id", "offset", "epoch"}:
            return self.evidence_page(payload["evidence_id"], payload["offset"], payload["epoch"])
        if command == "assistant_page" and set(payload) == {"ref", "offset", "limit", "width", "epoch"}:
            return self.assistant_page(**payload)
        if command == "transcript_page" and set(payload) == {"direction", "cursor", "limit", "width", "epoch"}:
            return self.transcript_page(**payload)
        if command == "transcript_local" and set(payload) == {"epoch", "kind", "text"}:
            return self.transcript_local(payload["epoch"], payload["kind"], payload["text"])
        if command == "transcript_local" and set(payload) == {"epoch", "kind", "text", "links"}:
            return self.transcript_local(payload["epoch"], payload["kind"], payload["text"], payload["links"])
        if command == "transcript_clear" and set(payload) == {"epoch"}:
            return self.transcript_clear(payload["epoch"])
        if command == "history_page" and set(payload) == {"before", "limit", "epoch"}:
            return self.history_page(**payload)
        if command == "answer_question" and set(payload) == {"question_id", "answer", "epoch"}:
            return await self.answer_question(**payload)
        if command == "approval_resolve" and set(payload) == {"approval_id", "approved", "reason", "epoch"}:
            return await self.approval_resolve(**payload)
        if command == "switch_session" and set(payload) == {"path", "id"}:
            return await self.switch_session(payload["path"], payload["id"])
        if command == "handoff" and set(payload) == {"goal", "brief", "epoch"}:
            return await self.handoff(**payload)
        if command == "new_session" and not payload:
            return await self.new_session()
        if command == "session_list" and not payload:
            return await self.session_list()
        if command == "session_list_page" and set(payload) == {"offset", "limit"}:
            return await self.session_list_page(payload["offset"], payload["limit"])
        if command == "ui" and set(payload) == {"operation", "payload"} and isinstance(payload["operation"], str):
            return await self.ui_operation(payload["operation"], payload["payload"])
        raise ValueError(f"invalid TUI runtime command payload: {command}")

    def _mcp_snapshot(self) -> list[dict[str, Any]]:
        """Return the sole compact, schema-free MCP display DTO."""
        mcp = getattr(self, "_mcp", None)
        mcp_servers = []
        for item in (mcp.server_status() if mcp is not None else [])[:_STATUS_MCP_MAX_SERVERS]:
            if not isinstance(item, dict):
                continue
            runtime_state = str(item.get("runtimeState") or "configured").lower()
            enabled = bool(item.get("enabled"))
            running = bool(item.get("running"))
            error = item.get("error")
            projected = {
                "name": _bounded_snapshot_text(item.get("name"))[:256],
                "enabled": enabled,
                "running": running,
                "transport": _bounded_snapshot_text(item.get("transport"))[:64],
                "runtimeState": runtime_state,
                "available": enabled and running and not error and runtime_state not in {"failed", "retrying", "disabled"},
                "toolCount": len(item.get("tools") or []),
                "error": _bounded_snapshot_text(error)[:512] if isinstance(error, str) else "",
            }
            if isinstance(item.get("reasonCode"), str) and item["reasonCode"]:
                projected["reasonCode"] = _bounded_snapshot_text(item["reasonCode"])[:64]
            mcp_servers.append(projected)
        return mcp_servers

    def _refresh_sidebar_expensive(self) -> None:
        session = self._session()
        stats = session.get_session_stats() or {}
        self._sidebar_expensive = {
            "usage": session.get_context_usage() or {},
            "stats": stats,
            # Health walks compaction stats (and storage size); compute it only
            # on this refresh path so the 10 Hz sidebar paint never touches it.
            "health": self._context_health(session, stats),
        }

    def _refresh_sidebar_context(self) -> None:
        """Refresh only model-dependent context usage, retaining cached stats."""
        cache = self._sidebar_expensive or {}
        self._sidebar_expensive = {
            "usage": self._session().get_context_usage() or {},
            "stats": cache.get("stats", {}),
            "health": cache.get("health", {}),
        }

    @staticmethod
    def _subagent_policy_snapshot(session: Any) -> dict[str, Any]:
        snapshot = getattr(session, "subagent_policy_snapshot", None)
        if callable(snapshot):
            try:
                value = snapshot()
                if isinstance(value, dict):
                    return value
            except Exception:
                pass
        hard = bool(getattr(session, "subagents_hard_disabled", False))
        settings_enabled = bool(getattr(getattr(session, "settings_manager", None),
                                        "get_subagents_enabled", lambda: True)())
        enabled = not hard and settings_enabled
        source = "process_capability" if hard else ("settings" if not settings_enabled else "enabled")
        return {
            "enabled": enabled, "effectiveEnabled": enabled,
            "processCapabilityEnabled": not hard,
            "settingsEnabled": settings_enabled, "runEnabled": True,
            "hardDisabled": hard,
            "pausedReason": None if enabled else "subagents_disabled",
            "dispatchPaused": None if enabled else "subagents_disabled",
            "source": source,
        }

    @staticmethod
    def _pending_parent_inputs_count(session: Any) -> int:
        getter = getattr(session, "get_pending_parent_inputs", None)
        if not callable(getter):
            return 0
        try:
            value = getter()
        except Exception:
            return 0
        return len(value) if isinstance(value, list) else 0

    @staticmethod
    def _pending_parent_inputs_wait_seconds(session: Any) -> float | None:
        """Age in seconds of the oldest pending parent-input request."""
        getter = getattr(session, "get_pending_parent_inputs", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        if not isinstance(value, list) or not value:
            return None
        oldest: float | None = None
        for item in value:
            if not isinstance(item, dict):
                continue
            created = item.get("createdAt")
            if isinstance(created, (int, float)) and not isinstance(created, bool) and created > 0:
                oldest = created if oldest is None else min(oldest, float(created))
        if oldest is None:
            return None
        return round(max(0.0, time.time() - oldest), 1)

    def _favorite_model_rows(self, session: Any) -> tuple[list[dict[str, Any]], bool]:
        """Issue #99: project stored favorites against the pickable model catalog.

        Favorites come from the global settings layer and are joined against the
        registry's available models, so a favorite whose provider has no usable
        auth is still reported with ``available: false`` and the UI can render it
        disabled instead of hiding user intent.  Identity strings pass through the
        same bounded-text helper as every other snapshot field and the list is
        capped, so a hand-edited settings file cannot grow the sidebar DTO past
        the command envelope.
        """
        get_favorites = getattr(session.settings_manager, "get_favorite_models", None)
        favorites = get_favorites() if callable(get_favorites) else []
        if not isinstance(favorites, list) or not favorites:
            return [], False
        registry = getattr(session, "model_registry", None)
        available = registry.get_available() if registry is not None else []
        available_ids = {
            model_identity(getattr(item, "provider", None), getattr(item, "id", None)) for item in available
        }
        rows: list[dict[str, Any]] = []
        truncated = False
        for identity in favorites:
            if len(rows) >= _SIDEBAR_FAVORITE_MAX:
                truncated = True
                break
            parts = split_model_identity(identity)
            if parts is None:
                continue
            provider, model_id = parts
            rows.append(
                {
                    "provider": _bounded_snapshot_text(provider)[:128],
                    "id": _bounded_snapshot_text(model_id)[:256],
                    "available": identity in available_ids,
                }
            )
        return rows, truncated

    async def _model_favorite_result(self, error: str | None) -> dict[str, Any]:
        """Reply for a favorite mutation: the normal snapshot plus an ``error`` string.

        The snapshot is returned whole on purpose.  ``TuiSessionView.command()``
        replaces its detached projection only from a complete snapshot, and a
        partial ``{"sidebar": …}`` reply would drop the retained transcript.  The
        refreshed favorites arrive inside ``sidebar["favoriteModels"]``.
        """
        snapshot = await self.snapshot()
        if error is not None:
            snapshot["error"] = error
        return snapshot

    def _sidebar(self) -> dict[str, Any]:
        session = self._session()
        model = session.model
        favorite_models, favorite_models_truncated = self._favorite_model_rows(session)
        queues = session.get_pending_queues() or {}
        cache = getattr(self, "_sidebar_expensive", None)
        usage = cache.get("usage", {}) if isinstance(cache, dict) else {}
        stats = cache.get("stats", {}) if isinstance(cache, dict) else {}
        tokens = stats.get("tokens") or {}
        plan = getattr(session, "_plan", None)
        plan_items = plan if isinstance(plan, list) else []
        safe_plan_items = [
            {key: _bounded_snapshot_text(item.get(key))[:512] for key in ("title", "step", "status") if isinstance(item.get(key), str)}
            for item in plan_items if isinstance(item, dict)
        ]
        return {
            "sessionId": str(session.session_id),
            "cwd": str(session.session_manager.cwd),
            "model": f"{model.provider}/{model.id}" if model else "none",
            "thinking": str(session.thinking_level),
            "temperature": float(session.temperature),
            # ``none`` means no layer forced a temperature: nothing is sent to
            # the provider, so the UI must not claim a value is in force.
            "temperatureEffective": getattr(session, "effective_temperature", None),
            "temperatureSource": getattr(session, "temperature_source", "explicit"),
            "topP": getattr(session, "effective_top_p", None),
            "topK": getattr(session, "effective_top_k", None),
            "preset": str(getattr(session, "preset_id", "default")),
            "presetName": str(getattr(session, "preset_name", "Default")),
            "presetModified": bool(getattr(session, "preset_modified", False)),
            "presetEffective": getattr(session, "preset_effective_settings", {}),
            "presetSource": "builtin" if getattr(getattr(session, "_preset", None), "is_builtin", False) else "user",
            "extensionLifecycle": str(getattr(session, "extension_lifecycle", "not_loaded")),
            "extensionAvailability": str(getattr(session, "extension_availability", "not_loaded")),
            "presetTransition": getattr(session, "_preset_transition", None),
            "streaming": bool(session.is_streaming),
            "compacting": bool(getattr(session, "is_compacting", False)),
            "bashOutput": bool(session.settings_manager.get_bash_show_output()),
            "toolMaxSteps": getattr(session.settings_manager, "get_tool_max_steps", lambda: 100)(),
            "theme": str(session.settings_manager.get_theme()),
            "infoPanel": str(getattr(session.settings_manager, "get_tui_info_panel", lambda: "top")()),
            # ``cooperation``/``coop`` remain the compatibility view of the
            # approval axis; the two axes are exposed explicitly alongside.
            "cooperation": bool(getattr(session, "tool_approval_enabled", False)),
            "coop": "on" if getattr(session, "tool_approval_enabled", False) else "off",
            "toolApproval": bool(getattr(session, "tool_approval_enabled", False)),
            "agentAutonomous": bool(getattr(session, "agent_autonomous", True)),
            "temperatureMode": str(getattr(session, "temperature_mode", "balanced")),
            "retry": str(getattr(session.settings_manager, "get_retry_mode", lambda: "on")()),
            "subagentsHardDisabled": bool(getattr(session, "subagents_hard_disabled", False)),
            "subagents": bool(self._subagent_policy_snapshot(session).get("effectiveEnabled", False)),
            "subagentsPolicy": self._subagent_policy_snapshot(session),
            "pendingParentInputs": self._pending_parent_inputs_count(session),
            "pendingParentInputsWaitSeconds": self._pending_parent_inputs_wait_seconds(session),
            "contextPercent": float(usage.get("percent") or 0),
            "contextTotalPercent": usage.get("contextPercent"),
            "contextWindow": int(usage["contextWindow"])
            if isinstance(usage.get("contextWindow"), int)
            and not isinstance(usage.get("contextWindow"), bool)
            and usage["contextWindow"] > 0
            else None,
            "contextInputLimit": usage.get("inputLimit"),
            "contextOutputLimit": usage.get("outputLimit"),
            "contextMaxWindow": usage.get("maxContextWindow"),
            "effectiveContextBudget": usage.get("effectiveContextWindow"),
            "selectedContextWindow": usage.get("selectedContextWindow"),
            "contextPolicy": usage.get("contextPolicy"),
            "outputReserve": usage.get("outputReserve"),
            "selectedOutputLimit": usage.get("selectedOutputLimit"),
            "outputLimitSource": usage.get("outputLimitSource"),
            "outputLimitReason": usage.get("outputLimitReason"),
            "outgoingMaxTokens": usage.get("outgoingMaxTokens"),
            "lastRequest": usage.get("lastRequest"),
            "contextBudgetReason": usage.get("budgetReason"),
            "contextSource": usage.get("metadataSource"),
            "queueSteer": len(queues.get("steering") or []),
            "queueFollow": len(queues.get("followUp") or []),
            "tokenInput": int(tokens.get("input") or 0),
            "tokenOutput": int(tokens.get("output") or 0),
            "tokenTotal": int(tokens.get("total") or 0),
            "cost": float(stats.get("cost") or 0),
            "sessionDir": str(session.session_manager.session_dir or ""),
            "sessionFile": str(getattr(session, "session_file", "") or ""),
            "storageDir": str(getattr(session, "_storage_dir", "") or ""),
            "steeringMode": str(getattr(session, "steering_mode", "queue")),
            "followUpMode": str(getattr(session, "follow_up_mode", "queue")),
            "activeTools": list(getattr(session, "active_tools", []) or []),
            "pendingMessageCount": int(getattr(session, "pending_message_count", 0)),
            "contextKnown": isinstance(usage.get("percent"), (int, float)) and not isinstance(usage.get("percent"), bool),
            "deliveryMode": (
                "followUp" if getattr(session, "follow_up_mode", "queue") == "follow_up" else "steer"
            ) if session.is_streaming else "idle",
            "mcpEnabled": self._mcp is not None,
            "toolResultPreviewLines": session.settings_manager.get_tui_tool_result_preview_lines(),
            "transcriptBufferLines": getattr(
                session.settings_manager, "get_tui_transcript_buffer_lines", lambda: 500
            )(),
            "transcriptJournal": bool(
                getattr(session.settings_manager, "get_tui_transcript_journal", lambda: False)()
            ),
            "favoriteModels": favorite_models,
            # Only present when the stored list was longer than the sidebar cap.
            "favoriteModelsTruncated": favorite_models_truncated,
            "plan": safe_plan_items,
            "planText": _bounded_snapshot_text(plan) if isinstance(plan, str) else "",
            "planPresent": plan is not None,
            **(cache.get("health") if isinstance(cache, dict) and cache.get("health")
               else getattr(self, "_context_health_default", {})),
        }

    def _context_health(self, session: Any, stats: dict[str, Any] | None = None) -> dict[str, Any]:
        """T043: bounded, content-free context-health metrics for the sidebar.

        Values come from real session/compaction stats; never file contents or
        absolute paths beyond what the sidebar already exposes.
        """
        empty = {
            "ledgerUsage": None, "ledgerCap": None, "ledgerPercent": None,
            "evidenceUsageBytes": 0, "evidencePercent": None,
            "sessionBytes": 0, "avgGrowthTokensPerTurn": None,
            "consecutiveFailures": 0, "lastFailure": None, "lastTier": None,
            "healthWarnings": [],
        }
        if stats is None:
            try:
                stats = session.get_session_stats() or {}
            except (AttributeError, TypeError, ValueError):
                return empty
        try:
            # Compaction stats live on the SessionManager; AgentSession has no
            # ``get_compaction_stats`` of its own (calling it raised AttributeError
            # and silently blanked the whole health panel).
            compaction = session.session_manager.get_compaction_stats() or {}
        except (AttributeError, TypeError, ValueError):
            return empty
        try:
            constraints_cfg = session.settings_manager.get_compaction_constraints()
            ledger_cap = int(constraints_cfg.get("maxTokens") or 0) or None
        except Exception:
            ledger_cap = None
        # Ledger usage: prefer the live ledger tokens if the session exposes it,
        # else fall back to the last committed preserved-constraint count.
        ledger_usage = None
        try:
            token_fn = getattr(session, "_constraint_ledger_tokens", None)
            if callable(token_fn):
                measured = token_fn()
                if isinstance(measured, int) and not isinstance(measured, bool):
                    ledger_usage = measured
        except Exception:
            ledger_usage = None
        ledger_percent = (
            (ledger_usage / ledger_cap) * 100 if ledger_usage is not None and ledger_cap else None
        )
        # Evidence + session byte usage: computed lazily and bounded.
        evidence_bytes = 0
        session_bytes = 0
        try:
            usage = getattr(session.session_manager, "storage_usage", None)
            if callable(usage):
                measured = usage() or {}
                evidence_bytes = int(measured.get("evidenceBytes") or 0)
                session_bytes = int(measured.get("sessionBytes") or 0)
            else:
                session_file = getattr(session.session_manager, "session_file", "") or ""
                if session_file:
                    from pathlib import Path as _P
                    session_bytes = _P(session_file).stat().st_size if _P(session_file).exists() else 0
        except Exception:
            pass
        from one.core.session_manager import EVIDENCE_MAX_TOTAL_BYTES
        evidence_percent = (evidence_bytes / EVIDENCE_MAX_TOTAL_BYTES) * 100 if EVIDENCE_MAX_TOTAL_BYTES else None
        avg_growth = stats.get("avgGrowthTokensPerTurn")
        last_failure = compaction.get("lastFailure")
        last_tier = None
        if isinstance(last_failure, dict):
            last_tier = last_failure.get("tier")
        # Prefer the latest completed tier when there is no recent failure.
        if not last_tier:
            last_comp = compaction.get("last")
            if isinstance(last_comp, dict):
                last_tier = last_comp.get("tier")
        warnings: list[str] = []
        if ledger_percent is not None and ledger_percent >= 70:
            warnings.append(f"ledger {ledger_percent:.0f}%")
        if evidence_percent is not None and evidence_percent >= 70:
            warnings.append(f"evidence {evidence_percent:.0f}%")
        return {
            "ledgerUsage": ledger_usage,
            "ledgerCap": ledger_cap,
            "ledgerPercent": ledger_percent,
            "evidenceUsageBytes": evidence_bytes,
            "evidencePercent": evidence_percent,
            "sessionBytes": session_bytes,
            "avgGrowthTokensPerTurn": avg_growth if isinstance(avg_growth, (int, float)) and not isinstance(avg_growth, bool) else None,
            "consecutiveFailures": int(compaction.get("consecutiveFailures") or 0),
            "lastFailure": (
                {"failureReason": _bounded_snapshot_text(last_failure.get("failureReason"))[:48],
                 "tier": last_failure.get("tier")}
                if isinstance(last_failure, dict) else None
            ),
            "lastTier": last_tier if isinstance(last_tier, str) else None,
            "healthWarnings": warnings,
        }

    def _monitor_projection(self) -> dict[str, Any]:
        monitor = getattr(self._session(), "subagent_monitor", None)
        raw = monitor.snapshot() if monitor is not None else {"revision": 0, "children": []}
        children = raw.get("children", []) if isinstance(raw, dict) else []
        return {
            "revision": int(raw.get("revision", 0)) if isinstance(raw, dict) else 0,
            "children": [
                {
                    **{key: _bounded_snapshot_text(child.get(key))[:96] if isinstance(child.get(key), str) else child.get(key)
                       for key in ("sessionId", "task", "model", "presetId", "presetName", "status", "activity", "currentTool", "startedMonotonic", "completedAt", "revision") if key in child},
                    "outputTail": _bounded_snapshot_text(child.get("outputTail"))[:192],
                    "timeline": [
                        {key: _bounded_snapshot_text(item.get(key))[:96] if isinstance(item.get(key), str) else item.get(key)
                         for key in ("kind", "text", "tool", "status", "args", "error", "elapsedMs") if key in item}
                        for item in child.get("timeline", [])[-_MONITOR_MAX_TIMELINE:] if isinstance(item, dict)
                    ],
                } for child in children[:_MONITOR_MAX_CHILDREN] if isinstance(child, dict)
            ],
        }

    def status_snapshot(self) -> dict[str, Any]:
        """Small status-only DTO: never reads history, model catalog, or stats."""
        return self._json({"epoch": self._epoch, "sidebar": self._sidebar(), "mcp": self._mcp_snapshot()}, maximum=_STATUS_SNAPSHOT_MAX_BYTES)

    def monitor_snapshot(self) -> dict[str, Any]:
        """Small bounded monitor-only DTO."""
        return self._json({"epoch": self._epoch, "monitor": self._monitor_projection()}, maximum=_STATUS_SNAPSHOT_MAX_BYTES)

    def _snapshot(self) -> dict[str, Any]:
        messages: list[dict[str, Any]] = []
        omitted = 0
        # Keep the existing 500 logical-entry viewport while enforcing a total
        # transport budget.  This is an initial/resync projection only; normal
        # streaming must arrive as incremental events.
        all_messages = self._session().messages
        source_start = max(0, len(all_messages) - 500)
        source = all_messages[source_start:]
        # Durable index of the oldest message included in this snapshot.  The
        # TUI uses it as the exclusive upper bound for the first older-history
        # page so paging never re-sends messages already shown.
        oldest_index = source_start
        used = 0
        # Prefer the latest history when the bounded resync cannot include all
        # of the 500-entry viewport.
        for message in reversed(source):
            role = message.get("role")
            content = message.get("content", "")
            if role not in {"user", "assistant", "toolResult", "custom", "bashExecution"}:
                continue
            if isinstance(content, list):
                content = "".join(
                    str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
                )
            original_content = content
            # Extract durable identity before display clipping, otherwise a
            # large JSON tool result loses its [view] action after reload.
            tool_result: dict[str, Any] = {}
            if role == "toolResult":
                try:
                    tool_result = json.loads(str(original_content))
                except (TypeError, ValueError):
                    pass
            encoded = str(content).encode("utf-8")
            if len(encoded) > _SNAPSHOT_ENTRY_MAX_BYTES:
                content = encoded[:_SNAPSHOT_ENTRY_MAX_BYTES].decode("utf-8", "ignore") + "\n<truncated>"
            row: dict[str, Any] = {"role": str(role), "content": str(content)}
            if role == "assistant" and _is_paged_assistant(message):
                ref = self._completed_ref(message)
                if ref is not None:
                    row["completedRef"] = ref
            # Durable tool results carry a safe evidence identity.  Do not copy
            # raw result objects, args, schemas, or sidecar contents into a
            # snapshot just to make a transcript link.
            if role == "toolResult":
                if isinstance(tool_result, dict):
                    evidence_id = tool_result.get("evidenceId")
                    if isinstance(evidence_id, str) and evidence_id:
                        row["evidenceId"] = evidence_id[:256]
                    if tool_result.get("evidenceUnavailable"):
                        row["evidenceUnavailable"] = True
            # These fields are display-only and let a restored transcript render
            # local bash history without reading output files or running code.
            if role == "bashExecution":
                row.update({
                    "command": _bounded_snapshot_text(message.get("command")),
                    "output": _bounded_snapshot_text(message.get("output")),
                    "exitCode": message.get("exitCode") if isinstance(message.get("exitCode"), int) else None,
                    "timedOut": bool(message.get("timedOut")),
                    "cancelled": bool(message.get("cancelled")),
                    "truncated": bool(message.get("truncated")),
                })
            elif role == "assistant" and message.get("stopReason") == "abort":
                row["stopReason"] = "abort"
            row_size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if used + row_size > _SNAPSHOT_MESSAGES_MAX_BYTES:
                omitted += 1
                continue
            messages.append(row)
            used += row_size
        messages.reverse()
        if omitted:
            messages.append(
                {"role": "custom", "content": f"<{omitted} transcript entries omitted; live updates continue>"}
            )
        # The model catalogue can be enormous.  It has its own strict,
        # paginated command; a snapshot only says that a catalogue exists.
        registry = getattr(self._session(), "model_registry", None)
        model_count = len(registry.get_available()) if registry is not None else 0
        monitor_snapshot = self._monitor_projection()
        questions = []
        for item in getattr(self._session(), "get_pending_questions", lambda: [])()[:16]:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            row: dict[str, Any] = {
                "id": str(item.get("id"))[:256],
                "question": _bounded_snapshot_text(item.get("question"))[:1024],
                "epoch": self._epoch,
                "legacy": bool(item.get("legacy", True)),
                "schemaVersion": int(item.get("schemaVersion") or 1),
            }
            # Reconnecting clients must be able to rebuild the structured form,
            # including the model-authored option ids and recommendation.
            raw_questions = item.get("questions")
            if isinstance(raw_questions, list):
                row["questions"] = [
                    {
                        "id": str(question.get("id", ""))[:256],
                        "question": _bounded_snapshot_text(question.get("question"))[:1024],
                        "options": [
                            {
                                "id": str(option.get("id", ""))[:256],
                                "label": _bounded_snapshot_text(option.get("label"))[:512],
                            }
                            for option in (question.get("options") or [])[:3]
                            if isinstance(option, dict) and option.get("id")
                        ],
                        "recommended_option": str(question.get("recommended_option", ""))[:256],
                        "recommendation": str(question.get("recommendation", ""))[:8],
                        "recommendation_reason": _bounded_snapshot_text(
                            question.get("recommendation_reason")
                        )[:1024],
                    }
                    for question in raw_questions[:8]
                    if isinstance(question, dict) and question.get("id")
                ]
            questions.append(row)
        approval = {
            key: (_bounded_snapshot_text(value)[:_SNAPSHOT_ENTRY_MAX_BYTES] if isinstance(value, str) else value)
            for key, value in (getattr(self, "_approval_active", None) or {}).items()
            if key in {"id", "tool", "origin", "displayArgs"}
        } if getattr(self, "_approval_active", None) else None
        if approval is not None:
            approval["epoch"] = self._epoch
        # Tests and embedders may replace the display formatter; do not make a
        # full-snapshot formatter stub implement accounting internals.
        if getattr(self._sidebar, "__func__", None) is TuiRuntimeHost._sidebar:
            self._refresh_sidebar_expensive()
        sidebar = self._sidebar()
        mcp_status = self._mcp_snapshot()
        snapshot = {
            "epoch": self._epoch,
            "sidebar": sidebar,
            "messages": messages,
            "oldestIndex": oldest_index,
            "models": {"count": model_count, "paged": True},
            "monitor": monitor_snapshot,
            "mcp": mcp_status,
            "questions": questions,
            "approval": approval,
            "startup": _safe_startup_projection(getattr(self, "_startup", {})),
        }
        return _fit_snapshot(snapshot)

    def list_checkpoints(self, epoch: int) -> dict[str, Any]:
        return self.checkpoints({"action": "list", "epoch": epoch})

    def prepare_checkpoint_undo(self, checkpoint_id: str, epoch: int,
                                paths: list[str] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"action": "prepare", "id": checkpoint_id, "epoch": epoch}
        if paths is not None:
            payload["paths"] = paths
        return self.checkpoints(payload)

    def confirm_checkpoint_undo(self, token: str, epoch: int) -> dict[str, Any]:
        return self.checkpoints({"action": "confirm", "token": token, "epoch": epoch})

    def _checkpoint_idle(self) -> None:
        session = self._session()
        monitor = getattr(session, "subagent_monitor", None)
        children = monitor.snapshot().get("children", []) if monitor else []
        if (getattr(session, "is_streaming", False) or getattr(session, "_is_compacting", False)
                or getattr(session, "_active_tool_tasks", None) or getattr(session, "_active_bash_tasks", None)
                or getattr(session, "_pending_questions", None)
                or any(child.get("status") == "running" for child in children)):
            raise ValueError("Checkpoints require an idle session")

    def checkpoints(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Owner-loop metadata/undo API. Never return engine records or saved bytes."""
        action = payload.get("action")
        fields = {"list": set(), "enable": set(), "prepare": {"id", "paths"},
                  "confirm": {"token"}, "cancel": set(), "delete": {"id"}}
        if (not isinstance(action, str) or action not in fields or set(payload) - {"action", "epoch"} - fields[action]
                or payload.get("epoch") != self._epoch):
            raise ValueError("Invalid checkpoint request or stale session epoch")
        self._checkpoint_idle()
        session = self._session()
        manager = session.enable_checkpoints() if action == "enable" else session._get_checkpoint_manager()
        result = {"epoch": self._epoch, "enabled": manager is not None}
        if action in {"list", "enable"}:
            rows = manager.list_checkpoints() if manager else []
            # Keep the newest metadata within the detached DTO budget.
            result["checkpoints"] = []
            for row in reversed(rows):
                item = {"id": row["id"], "status": row["status"],
                        "paths": [entry["path"] for entry in row["paths"]]}
                candidate = {**result, "checkpoints": result["checkpoints"] + [item]}
                if _snapshot_size(candidate) > 40 * 1024:
                    result["truncated"] = True
                    break
                result = candidate
            return self._json(result)
        if manager is None:
            raise ValueError("Enable checkpoints first with /checkpoints enable")
        if action == "cancel":
            manager.tokens.clear()
            return result
        if action == "delete":
            task_id = payload.get("id")
            if not isinstance(task_id, str) or not task_id:
                raise ValueError("A checkpoint ID is required")
            manager.delete_checkpoint(task_id)
            return result
        from one.core.tool_policy import ToolPolicy

        policy = getattr(session, "_tool_policy", ToolPolicy())
        if policy.is_readonly or not policy.permits("write") or "write" not in session._active_tools:
            manager.tokens.clear()
            raise ValueError("Checkpoint undo requires file-write capability")
        if action == "prepare":
            task_id = payload.get("id")
            row = next((r for r in manager.list_checkpoints() if r["id"] == task_id), None)
            if row is None:
                raise ValueError("Unknown checkpoint")
            paths = payload.get("paths")
            if paths is None:
                paths = [p["path"] for p in row["paths"] if not p["undone"]]
            if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
                raise ValueError("Undo paths must be a list of relative paths")
            manager.tokens.clear()
            prepared = manager.prepare_undo(task_id, paths)
            # Bind the engine's one-use, expiring token to this owner and epoch.
            self._checkpoint_request = (manager, self._epoch, session, prepared["token"])
            record = next(r for r in manager.records if r["id"] == task_id)
            result.update(token=prepared["token"], expires_in=prepared["expires_in"],
                          paths=[{"path": p, "action": "restore" if record["paths"][p]["pre"]["exists"]
                                  else "delete"} for p in prepared["paths"]],
                          warning="Undo is irreversible. Only direct ONE file tools are covered. "
                          "Concurrent writers can cause partial multi-file restore; this is not atomic.")
            try:
                return self._json(result)
            except Exception:
                manager.tokens.clear()
                raise
        request = getattr(self, "_checkpoint_request", None)
        self._checkpoint_request = None
        token = payload.get("token")
        if request != (manager, self._epoch, session, token) or not isinstance(token, str):
            manager.tokens.clear()
            raise ValueError("Invalid or stale checkpoint confirmation")
        result["restored"] = manager.confirm_undo(token)
        return self._json(result)

    async def snapshot(self) -> dict[str, Any]:
        return self._snapshot()

    async def prompt(self, text: str, images: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        from one.core.attachments import AttachmentValidationError, read_blob_bytes, validate_image_count

        if images is not None and not isinstance(images, list):
            raise AttachmentValidationError("images must be a list of blob references")
        validate_image_count(0, api_count=len(images or []) + len(self._initial_image_paths))
        validated = []
        storage_dir = str(getattr(self._session(), "_storage_dir", "") or "")
        for image in images or []:
            if not isinstance(image, dict) or set(image) - {"blob_hash", "mime", "size", "width", "height"}:
                raise AttachmentValidationError("Invalid image reference")
            blob_hash = image.get("blob_hash")
            if (not isinstance(blob_hash, str) or len(blob_hash) != 64
                    or any(c not in "0123456789abcdef" for c in blob_hash)
                    or image.get("mime") not in {"image/png", "image/jpeg", "image/webp"}):
                raise AttachmentValidationError("Invalid image reference")
            if not storage_dir or read_blob_bytes(storage_dir, blob_hash) is None:
                raise AttachmentValidationError("Image blob is missing or corrupt")
            validated.append(dict(image))
        images = validated or None
        if not isinstance(text, str) or (not text.strip() and not images and not self._initial_image_paths):
            raise ValueError("prompt text or images are required")
        if self._initial_image_paths:
            from one.core.attachments import AttachmentInput, count_attachments, import_image

            paths = self._initial_image_paths
            # Consume only after successful import, so an invalid attachment is
            # reported rather than silently disappearing from the next prompt.
            count_attachments([AttachmentInput(path=path) for path in paths])
            storage_dir = str(getattr(self._session(), "_storage_dir", "") or "")
            images = (images or []) + [import_image(storage_dir, path).__dict__ for path in paths]
            self._initial_image_paths = ()
        self._journal_user_message(text)
        await self._session().prompt(text, images=images)
        return self._snapshot()

    async def abort(self) -> dict[str, Any]:
        await self._session().abort()
        # Abort acknowledgement is a control-plane response.  It must never
        # depend on transcript presentation succeeding.
        return {"epoch": self._epoch, "accepted": True, "aborted": True}

    def models_page(self, offset: Any, limit: Any) -> dict[str, Any]:
        if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or not 1 <= limit <= _MODELS_PAGE_SIZE:
            raise ValueError("invalid model page")
        registry = getattr(self._session(), "model_registry", None)
        available = registry.get_available() if registry is not None else []
        def dto(item: ModelInfo) -> dict[str, Any]:
            # The picker only renders and returns these identity/capability
            # fields.  Capacity provenance is not UI state and can make a full
            # provider catalogue exceed the cross-thread command limit.
            return {
                "provider": str(item.provider), "id": str(item.id), "reasoning": item.reasoning,
                "contextWindow": item.context_window, "inputImage": item.input_image,
                "metadata_source": item.metadata_source,
            }

        models: list[dict[str, Any]] = []
        upper = min(offset + limit, len(available))
        for index in range(offset, upper):
            candidate = dto(available[index])
            response = {"epoch": self._epoch, "offset": offset, "total": len(available), "models": models + [candidate],
                        "nextOffset": index + 1 if index + 1 < len(available) else None}
            if len(json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) > _MODELS_PAGE_MAX_BYTES:
                if not models:
                    raise ValueError(
                        f"model at catalog offset {index} is too large to display; shorten its provider or model ID and try again"
                    )
                break
            models.append(candidate)
        next_offset = offset + len(models) if offset + len(models) < len(available) else None
        return self._json({
            "epoch": self._epoch, "offset": offset, "total": len(available), "models": models, "nextOffset": next_offset,
        })

    async def models_entries(self, offset: Any, limit: Any) -> dict[str, Any]:
        """Paged Models-screen projection: no API keys, no runtime objects."""
        if not isinstance(offset, int) or offset < 0 or not isinstance(limit, int) or not 1 <= limit <= _MODELS_PAGE_SIZE:
            raise ValueError("invalid model entry page")
        from one.core.models_manager import models_registry_operation

        result = await models_registry_operation(self._session(), "models_entries", {})
        entries = result.get("entries") if isinstance(result.get("entries"), list) else []
        page: list[dict[str, Any]] = []
        upper = min(offset + limit, len(entries))
        for index in range(offset, upper):
            candidate = dict(entries[index])
            response = {
                "epoch": self._epoch, "offset": offset, "total": len(entries),
                "entries": [*page, candidate],
                "nextOffset": index + 1 if index + 1 < len(entries) else None,
            }
            encoded = len(json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
            if encoded > _MODELS_PAGE_MAX_BYTES:
                if not page:
                    raise ValueError("model entry is too large to display; shorten its provider or model ID")
                break
            page.append(candidate)
        next_offset = offset + len(page) if offset + len(page) < len(entries) else None
        return self._json({
            "epoch": self._epoch, "offset": offset, "total": len(entries),
            "entries": page, "nextOffset": next_offset,
        })

    def evidence_page(self, evidence_id: Any, offset: Any, epoch: Any) -> dict[str, Any]:
        if epoch != self._epoch or not isinstance(evidence_id, str) or not evidence_id or not isinstance(offset, int) or offset < 0:
            raise ValueError("stale or invalid evidence request")
        evidence = self._session().session_manager.read_evidence(evidence_id)
        if not isinstance(evidence, dict):
            return {"epoch": self._epoch, "available": False, "error": "Full result unavailable."}
        raw = _evidence_display(evidence.get("rawResult"))
        text = SubagentMonitor._safe_text(json.dumps(raw, ensure_ascii=False, separators=(",", ":")))
        chunk, next_offset, total = _utf8_page(text, offset)
        return self._json({"epoch": self._epoch, "available": True, "text": chunk, "offset": offset,
                           "nextOffset": next_offset, "totalChars": total})

    def history_page(self, before: Any, limit: Any, epoch: Any) -> dict[str, Any]:
        """Return a bounded page of older conversation messages for the TUI.

        ``before`` is an exclusive upper bound on the durable message index
        (``None`` means "the newest messages").  Pages are returned newest-first
        so the caller can prepend them above the active window.  Only display
        projections are returned; raw tool envelopes are reduced to their
        visible text plus a durable evidence identity.
        """
        if epoch != self._epoch:
            raise ValueError("stale or invalid history request")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("invalid history page limit")
        messages = self._session().messages
        total = len(messages)
        end = total if before is None else before
        if not isinstance(end, int) or isinstance(end, bool) or end < 0:
            raise ValueError("invalid history page offset")
        end = min(end, total)
        start = max(0, end - limit)
        rows: list[dict[str, Any]] = []
        used = 0
        index = end - 1
        while index >= start:
            message = messages[index]
            row = self._history_row(message)
            if row is not None:
                row_size = len(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if used + row_size > _SNAPSHOT_MESSAGES_MAX_BYTES:
                    break
                rows.append(row)
                used += row_size
            index -= 1
        next_before = index + 1 if index + 1 > 0 else None
        return self._json({
            "epoch": self._epoch,
            "rows": rows,
            "before": end,
            "nextBefore": next_before,
            "hasMore": next_before is not None,
            "total": total,
        }, maximum=_SNAPSHOT_MESSAGES_MAX_BYTES + 64 * 1024)

    def _history_row(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Project one durable message into the same shape as a snapshot row."""
        role = message.get("role")
        if role not in {"user", "assistant", "toolResult", "custom", "bashExecution"}:
            return None
        content = message.get("content", "")
        if isinstance(content, list):
            content = "".join(
                str(p.get("text", "")) for p in content if isinstance(p, dict) and p.get("type") == "text"
            )
        original_content = content
        tool_result: dict[str, Any] = {}
        if role == "toolResult":
            try:
                tool_result = json.loads(str(original_content))
            except (TypeError, ValueError):
                pass
        encoded = str(content).encode("utf-8")
        if len(encoded) > _SNAPSHOT_ENTRY_MAX_BYTES:
            content = encoded[:_SNAPSHOT_ENTRY_MAX_BYTES].decode("utf-8", "ignore") + "\n<truncated>"
        row: dict[str, Any] = {"role": str(role), "content": str(content)}
        if role == "assistant" and _is_paged_assistant(message):
            ref = self._completed_ref(message)
            if ref is not None:
                row["completedRef"] = ref
        if role == "toolResult":
            if isinstance(tool_result, dict):
                evidence_id = tool_result.get("evidenceId")
                if isinstance(evidence_id, str) and evidence_id:
                    row["evidenceId"] = evidence_id[:256]
                if tool_result.get("evidenceUnavailable"):
                    row["evidenceUnavailable"] = True
        if role == "bashExecution":
            row.update({
                "command": _bounded_snapshot_text(message.get("command")),
                "output": _bounded_snapshot_text(message.get("output")),
                "exitCode": message.get("exitCode") if isinstance(message.get("exitCode"), int) else None,
                "timedOut": bool(message.get("timedOut")),
                "cancelled": bool(message.get("cancelled")),
                "truncated": bool(message.get("truncated")),
            })
        elif role == "assistant" and message.get("stopReason") == "abort":
            row["stopReason"] = "abort"
        return row

    def _completed_ref(self, message: dict[str, Any]) -> str | None:
        """Make an opaque, session-bound reference for one persisted assistant message."""
        text = _assistant_text(message)
        if text is None:
            return None
        for index in range(len(self._session().messages) - 1, -1, -1):
            if self._session().messages[index] is message:
                return f"a:{str(getattr(self._session(), 'session_id', ''))}:{index}:{int(message.get('timestamp') or 0)}"
        # Rehydrated snapshots need equality rather than object identity.
        for index in range(len(self._session().messages) - 1, -1, -1):
            candidate = self._session().messages[index]
            if candidate == message and _assistant_text(candidate) is not None:
                return f"a:{str(getattr(self._session(), 'session_id', ''))}:{index}:{int(candidate.get('timestamp') or 0)}"
        return None

    def _completed_message(self, ref: Any) -> tuple[str, str] | None:
        if not isinstance(ref, str) or not ref.startswith("a:"):
            return None
        try:
            _prefix, session_id, index_text, stamp_text = ref.split(":", 3)
            index, stamp = int(index_text), int(stamp_text)
        except ValueError:
            return None
        if session_id != str(getattr(self._session(), "session_id", "")):
            return None
        messages = self._session().messages
        if not 0 <= index < len(messages) or int(messages[index].get("timestamp") or 0) != stamp:
            return None
        text = _assistant_text(messages[index])
        return (ref, text) if text is not None else None

    def assistant_page(self, ref: Any, offset: Any, limit: Any, width: Any, epoch: Any) -> dict[str, Any]:
        """Return a bounded page of a completed assistant message's physical rows."""
        if epoch != self._epoch or not isinstance(offset, int) or offset < 0:
            raise ValueError("stale or invalid completed assistant request")
        if not isinstance(limit, int) or not 1 <= limit <= _ASSISTANT_PAGE_ROWS:
            raise ValueError("invalid completed assistant page limit")
        if not isinstance(width, int) or not 1 <= width <= 512:
            raise ValueError("invalid completed assistant page width")
        resolved = self._completed_message(ref)
        if resolved is None:
            raise ValueError("stale or invalid completed assistant reference")
        ref, text = resolved
        measurement_key = (ref, width)
        key = (ref, width, offset, limit)
        cached = self._assistant_page_cache.get(key)
        if cached is not None:
            page, _page_bytes, total = cached
            self._assistant_page_cache.move_to_end(key)
            envelope = {"epoch": self._epoch, "ref": ref, "offset": offset, "totalRows": total, "width": width}
            fitted = _fit_assistant_rows(page[:limit], envelope)
            return self._json({**envelope, "rows": fitted,
                               "nextOffset": offset + len(fitted) if offset + len(fitted) < total else None}, maximum=_EVIDENCE_PAGE_BYTES)
        rows = _wrap_assistant_rows(SubagentMonitor._safe_text(text), width)
        total = len(rows)
        self._assistant_measurements[measurement_key] = total
        self._assistant_measurements.move_to_end(measurement_key)
        while len(self._assistant_measurements) > _ASSISTANT_MEASUREMENTS:
            self._assistant_measurements.popitem(last=False)
        if offset > total:
            raise ValueError("invalid completed assistant offset")
        page = _fit_assistant_rows(rows[offset : offset + limit], {"epoch": self._epoch, "ref": ref, "offset": offset, "totalRows": total, "width": width})
        page_bytes = sum(len(row.encode("utf-8")) for row in page)
        self._assistant_page_cache[key] = (page, page_bytes, total)
        self._assistant_page_cache_bytes += page_bytes
        while self._assistant_page_cache and self._assistant_page_cache_bytes > _ASSISTANT_PAGE_CACHE_BYTES:
            _old_key, (_old_page, old_bytes, _old_total) = self._assistant_page_cache.popitem(last=False)
            self._assistant_page_cache_bytes -= old_bytes
        return self._json({"epoch": self._epoch, "ref": ref, "offset": offset, "rows": page,
                           "nextOffset": offset + len(page) if offset + len(page) < total else None,
                           "totalRows": total, "width": width}, maximum=_EVIDENCE_PAGE_BYTES)

    async def answer_question(self, question_id: str, answer: Any, epoch: int) -> dict[str, Any]:
        # Structured form answers (``answers[]`` + ``additional_text``) and the
        # legacy free-text answer are both valid; only exotic types are stale.
        if epoch != self._epoch or not question_id or not isinstance(answer, (str, dict, list)):
            raise ValueError("stale or invalid question response")
        self._session().answer_question(question_id, answer)
        snapshot = self._snapshot()
        snapshot["accepted"] = True
        return snapshot

    async def approval_resolve(self, approval_id: str, approved: bool, reason: str, epoch: int) -> dict[str, Any]:
        if epoch != self._epoch or self._approval_active is None or approval_id != self._approval_active["id"]:
            raise ValueError("stale or invalid approval response")
        pending = self._approval_active
        self._approval_active = None
        pending["future"].set_result((bool(approved), "" if approved else (reason.strip() or "Rejected by user")))
        self._publish_next_approval()
        snapshot = self._snapshot()
        snapshot["accepted"] = True
        return snapshot

    async def switch_session(self, path: str, session_id: str) -> dict[str, Any]:
        if not isinstance(path, str) or not path or not isinstance(session_id, str) or not session_id:
            raise ValueError("session path is required")
        if bool(getattr(self._session(), "is_streaming", False)):
            raise ValueError("session changes are unavailable while a response is streaming")
        # Never present prior-session accounting while a switch is rejected or
        # in progress. The next full snapshot repopulates this authoritatively.
        self._sidebar_expensive = None
        manager = self._session().session_manager
        if not any(
            item.path == path and item.id == session_id
            for item in SessionManager.list(manager.cwd, manager.session_dir)
        ):
            raise ValueError("Session from the last /sessions list is no longer available. Run /sessions again.")
        self._close_waits("Session changed")
        await self._host.switch_session(path)
        self._reset_journal_session()
        self._epoch += 1
        self._bind_session_events()
        self._bind_monitor()
        return self._snapshot()

    async def handoff(self, goal: str, brief: str, epoch: int) -> dict[str, Any]:
        if type(epoch) is not int or epoch != self._epoch:
            raise ValueError("Session changed. Retry handoff in the current session.")
        await self._host.handoff(goal, brief)
        self._close_waits("Session changed")
        self._sidebar_expensive = None
        self._reset_journal_session()
        self._epoch += 1
        self._bind_session_events()
        self._bind_monitor()
        return self._snapshot()

    async def new_session(self) -> dict[str, Any]:
        self._sidebar_expensive = None
        self._close_waits("Session changed")
        await self._host.new_session({})
        self._reset_journal_session()
        self._epoch += 1
        self._bind_session_events()
        self._bind_monitor()
        return self._snapshot()

    async def session_list(self) -> dict[str, Any]:
        manager = self._session().session_manager
        return {
            "sessions": [
                {
                    "id": x.id,
                    "name": x.name,
                    "path": x.path,
                    "cwd": x.cwd,
                    "modified": x.modified.isoformat(),
                    "messageCount": x.message_count,
                }
                for x in SessionManager.list(manager.cwd, manager.session_dir)
            ]
        }

    async def session_list_page(self, offset: Any, limit: Any) -> dict[str, Any]:
        """Return a byte-bounded page of session identities for detached browsers."""
        if (
            not isinstance(offset, int) or isinstance(offset, bool) or offset < 0
            or not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        ):
            raise ValueError("invalid session list page")
        manager = self._session().session_manager
        available = SessionManager.list(manager.cwd, manager.session_dir)
        if offset > len(available):
            raise ValueError("invalid session list offset")

        sessions: list[dict[str, Any]] = []
        upper = min(offset + limit, len(available))
        for index in range(offset, upper):
            item = available[index]
            candidate = {
                "id": item.id,
                "name": item.name,
                "path": item.path,
                "cwd": item.cwd,
                "modified": item.modified.isoformat(),
                "messageCount": item.message_count,
            }
            response = {
                "sessions": [*sessions, candidate],
                "nextOffset": index + 1 if index + 1 < len(available) else None,
            }
            if len(json.dumps(response, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")) > _SESSION_LIST_PAGE_MAX_BYTES:
                if not sessions:
                    raise ValueError(f"session at list offset {index} is too large to display")
                break
            sessions.append(candidate)
        next_offset = offset + len(sessions) if offset + len(sessions) < len(available) else None
        return self._json({"sessions": sessions, "nextOffset": next_offset}, maximum=_SESSION_LIST_PAGE_MAX_BYTES)

    async def _models_ui_operation(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and run a Models-screen mutation on the owner loop."""
        from one.core.models_manager import models_registry_operation

        schemas: dict[str, set[str]] = {
            "models_save": {
                "provider", "model", "url", "contextWindow", "reasoning",
                "inputImage", "apiKey", "clearKey", "makeDefault", "epoch",
                "defaultTemperature", "defaultTopP", "defaultTopK", "supportedParameters",
            },
            "models_delete": {"provider", "model", "epoch"},
            "models_default": {"provider", "model", "epoch"},
            "models_discover": {"provider", "url", "epoch"},
        }
        if set(payload) != schemas[operation]:
            raise ValueError(f"invalid TUI operation payload: {operation}")
        if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
            return {"ok": False, "error": "Session changed; reopen Models."}
        for field in ("provider", "model", "url", "apiKey"):
            if field in payload and not isinstance(payload[field], str):
                raise ValueError(f"invalid TUI operation payload: {operation}")
        for field in ("reasoning", "inputImage", "clearKey", "makeDefault"):
            if field in payload and not isinstance(payload[field], bool):
                raise ValueError(f"invalid TUI operation payload: {operation}")
        context_window = payload.get("contextWindow")
        if context_window is not None and (isinstance(context_window, bool) or not isinstance(context_window, int)):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        top_p = payload.get("defaultTopP")
        if top_p is not None and (isinstance(top_p, bool) or not isinstance(top_p, (int, float))):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        temperature = payload.get("defaultTemperature")
        if temperature is not None and (isinstance(temperature, bool) or not isinstance(temperature, (int, float))):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        top_k = payload.get("defaultTopK")
        if top_k is not None and (isinstance(top_k, bool) or not isinstance(top_k, int)):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        supported = payload.get("supportedParameters")
        if supported is not None and (
            not isinstance(supported, list) or any(not isinstance(name, str) for name in supported)
        ):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        session = self._session()
        if session.is_streaming or getattr(session, "_is_compacting", False):
            return {"ok": False, "error": "Wait for the current response to finish before changing models."}
        epoch = self._epoch
        result = await models_registry_operation(
            session,
            operation,
            {key: value for key, value in payload.items() if key != "epoch"},
            is_current=lambda: epoch == self._epoch and session is self._session() and not self._disposed,
        )
        if epoch != self._epoch or session is not self._session():
            return {"ok": False, "error": "Session changed; reopen Models and review saved configuration."}
        return result

    async def ui_operation(self, operation: str, payload: Any) -> dict[str, Any]:
        """Explicit, UI-facing mutations.  Keep this list auditable; no reflection."""
        if not isinstance(payload, dict):
            raise ValueError("invalid TUI operation payload")
        if operation in {"models_save", "models_delete", "models_default", "models_discover"}:
            return await self._models_ui_operation(operation, payload)
        schemas: dict[str, set[str]] = {
            "set_theme": {"theme"},
            "set_thinking": {"level"},
            "cycle_thinking": set(),
            "set_temperature": {"value"},
            "adjust_temperature": {"delta"},
            "set_sampling": {"topP", "topK", "clear"},
            "set_retry": {"mode"},
            "set_subagents": {"enabled"},
            "set_bash_output": {"enabled"},
            "set_model": {"provider", "model"},
            "set_model_favorite": {"provider", "model", "favorite"},
            "local_provider_config": {"provider", "epoch"},
            "local_provider_models": {"provider", "url", "epoch"},
            "local_provider_save": {"provider", "url", "model", "epoch"},
            "set_cooperation": {"enabled"},
            "set_tool_approval": {"enabled"},
            "set_agent_autonomy": {"enabled"},
            "cycle_model": set(),
            "steer": {"text"},
            "follow": {"text"},
            "compact": {"instructions"},
            "reload": set(),
            "invoke_skill": {"name", "args"},
            "clear_queues": {"target"},
            "answer_extension": {"id", "payload", "cancelled"},
            "tree": set(),
            "navigate": {"entryId", "summarize", "customInstructions"},
            "fork": {"entryId"},
            "delete_session": {"path"},
            "rename_session": {"path", "name"},
            "status": set(),
            "stats": set(),
            "state": set(),
            "tools": set(),
            "queues": set(),
            "inspect_timeout": set(),
            "skills": set(),
            "execute_bash": {"command"},
            "extension_state": set(),
            "extension_clear": set(),
            "extension_request": {"extension", "uiType", "payload"},
            "auth_status": {"provider"},
            "login": {"provider", "apiKey", "model"},
            "login_refresh": {"provider"},
            "oauth_login": {"provider"},
            "logout": {"provider"},
            "mcp_list": set(),
            "mcp_browser_list": {"offset", "limit"},
            "mcp_browser_set": {"name", "enabled"},
            "mcp_enable": {"name"},
            "mcp_disable": {"name"},
            "config_get": {"key"},
            "config_set": {"key", "value"},
            "toggle_tool_limit": set(),
            "cooperation_status": set(),
            "tool_approval_status": set(),
            "agent_autonomy_status": set(),
            "preset_list": set(),
            "set_preset": {"id"},
        }
        if operation == "set_model" and set(payload) == {"provider", "model", "save_default"}:
            pass
        elif operation == "set_subagents" and set(payload) in ({"enabled"}, {"enabled", "scope"}):
            if "scope" in payload and payload["scope"] not in {"global", "run"}:
                raise ValueError("invalid TUI operation payload: set_subagents")
        elif operation not in schemas or set(payload) != schemas[operation]:
            raise ValueError(f"invalid TUI operation payload: {operation}")
        string_fields = {
            "set_theme": {"theme"},
            "set_thinking": {"level"},
            "set_retry": {"mode"},
            "steer": {"text"},
            "follow": {"text"},
            "invoke_skill": {"name", "args"},
            "fork": {"entryId"},
            "set_preset": {"id"},
            "delete_session": {"path"},
            "rename_session": {"path", "name"},
            "navigate": {"entryId"},
            # Issue #99: favorites are addressed by the same identity pair the
            # picker uses; a non-string provider/model is a payload bug, not a
            # value to coerce.
            "set_model_favorite": {"provider", "model"},
        }
        if operation in string_fields:
            if not all(isinstance(payload[field], str) for field in string_fields[operation]):
                raise ValueError(f"invalid TUI operation payload: {operation}")
        if operation in {
            "set_subagents", "set_bash_output", "set_cooperation", "set_tool_approval",
            "set_agent_autonomy", "set_model", "set_model_favorite", "navigate",
        } and any(
            not isinstance(payload[key], bool)
            for key in (
                {
                    "set_subagents": {"enabled"},
                    "set_bash_output": {"enabled"},
                    "set_cooperation": {"enabled"},
                    "set_tool_approval": {"enabled"},
                    "set_agent_autonomy": {"enabled"},
                    "set_model": {"save_default"} if "save_default" in payload else set(),
                    "set_model_favorite": {"favorite"},
                    "navigate": {"summarize"},
                }.get(operation, set())
            )
        ):
            raise ValueError(f"invalid TUI operation payload: {operation}")
        session = self._session()
        if operation in {"local_provider_config", "local_provider_models", "local_provider_save"}:
            from one.core.local_provider_setup import local_provider_operation

            if type(payload["epoch"]) is not int or payload["epoch"] != self._epoch:
                return {"ok": False, "error": "Session changed; reopen local provider setup."}
            epoch = self._epoch
            if session.is_streaming:
                return {"ok": False, "error": "Wait for the current response to finish before configuring a provider."}
            result = await local_provider_operation(
                session, operation, {k: v for k, v in payload.items() if k != "epoch"},
                is_current=lambda: epoch == self._epoch and session is self._session() and not self._disposed,
            )
            if epoch != self._epoch or session is not self._session():
                return {"ok": False, "error": "Session changed; reopen setup and review saved configuration."}
            return result
        if operation == "status":
            return self._json(self._snapshot()["sidebar"])
        if operation == "stats":
            return self._json(session.get_session_stats())
        if operation == "state":
            sidebar = self._sidebar()
            return self._json(
                {
                    key: sidebar[key]
                    for key in (
                        "model",
                        "thinking",
                        "streaming",
                        "pendingMessageCount",
                        "queueSteer",
                        "queueFollow",
                        "activeTools",
                        "sessionId",
                        "sessionFile",
                        "preset",
                        "presetName",
                        "presetModified",
                        "presetEffective",
                    )
                }
            )
        if operation == "tools":
            return {"tools": list(getattr(session, "model_visible_tools", []) or [])}
        if operation == "queues":
            return self._json(session.get_pending_queues() or {})
        if operation == "inspect_timeout":
            return self._json(getattr(session, "inspect_subagent_timeout", lambda: None)() or {})
        if operation == "skills":
            return self._json(session.resource_loader.get_skills())
        if operation == "preset_list":
            from one.core.presets import discover_presets, preset_diagnostics, preset_model_details
            presets = discover_presets(getattr(session.resource_loader, "agent_dir", None))
            return {"presets": [{"id": p.id, "name": p.name, "description": p.description or "",
                                 "source": "builtin" if p.is_builtin else "user",
                                 "current": p.id == session.preset_id,
                                 **preset_model_details(p, session.settings_manager)} for p in presets.values()],
                    "diagnostics": preset_diagnostics()}
        if operation == "set_preset":
            session.activate_preset(str(payload["id"]), getattr(session.resource_loader, "agent_dir", None))
            return self._snapshot()
        if operation == "execute_bash":
            return self._json(await session.execute_tui_command(str(payload["command"])))
        if operation == "extension_state":
            return self._json(session.get_extension_ui_state())
        if operation == "extension_clear":
            session.clear_extension_ui_history()
            return {"cleared": True}
        if operation == "extension_request":
            return self._json(
                session.request_extension_ui(
                    extension=str(payload["extension"]),
                    ui_type=str(payload["uiType"]),
                    payload=payload["payload"],
                )
            )
        if operation == "auth_status":
            provider = str(payload["provider"])
            registry = session.model_registry
            if provider:
                return self._json(registry.get_provider_auth_status(provider))
            return self._json({"providers": [registry.get_provider_auth_status(item) for item in registry.providers()]})
        if operation == "login_refresh":
            return await self._login_refresh(str(payload["provider"]))
        if operation == "login":
            return await self._login(str(payload["provider"]), str(payload["apiKey"]), str(payload["model"]))
        if operation == "oauth_login":
            return await self._oauth_login(str(payload["provider"]))
        if operation == "logout":
            session.model_registry.remove_provider_credentials(str(payload["provider"]))
            return {"removed": True}
        if operation == "mcp_browser_list":
            offset, limit = payload["offset"], payload["limit"]
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
                raise ValueError("Invalid MCP page")
            statuses = sorted(self._mcp.server_status() if self._mcp else [], key=lambda row: row["name"])
            rows = []
            for status in statuses[offset:offset + limit]:
                row = self._mcp_browser_row(status)
                if len(json.dumps(rows + [row], ensure_ascii=False).encode()) > 36 * 1024:
                    if not rows:
                        raise ValueError("MCP server metadata exceeds display limit")
                    break
                rows.append(row)
            reason = self._mcp_browser_blocked()
            return self._json({"servers": rows, "available": self._mcp is not None,
                               "mutable": not reason, "blockedReason": reason,
                               "nextOffset": offset + len(rows) if offset + len(rows) < len(statuses) else None})
        if operation == "mcp_browser_set":
            name, enabled = payload["name"], payload["enabled"]
            if not isinstance(name, str) or type(enabled) is not bool:
                raise ValueError("Invalid MCP selection")
            reason = self._mcp_browser_blocked()
            if reason:
                raise ValueError(reason)
            if getattr(self, "_mcp_browser_busy", False):
                raise ValueError("An MCP operation is already running")
            status = next((row for row in self._mcp.server_status() if row["name"] == name), None)
            if status is None:
                raise ValueError("MCP server no longer available")
            self._mcp_browser_busy = True
            try:
                if enabled != bool(status.get("enabled")):
                    if enabled:
                        await self._mcp_enable(name)
                    else:
                        await self._mcp_disable(name)
                return {"ok": True}
            finally:
                self._mcp_browser_busy = False
        if operation == "mcp_list":
            return self._json(
                {"available": self._mcp is not None, "servers": self._mcp.server_status() if self._mcp else []}
            )
        if operation == "mcp_enable":
            return await self._mcp_enable(str(payload["name"]))
        if operation == "mcp_disable":
            return await self._mcp_disable(str(payload["name"]))
        if operation == "toggle_tool_limit":
            session.settings_manager.toggle_tool_max_steps()
            return self._snapshot()
        if operation == "config_get":
            key = str(payload["key"])
            current: Any = session.settings_manager.merged()
            for part in key.split("."):
                current = current.get(part) if isinstance(current, dict) else None
            return self._json({"key": key, "value": current})
        if operation == "config_set":
            session.settings_manager.set_config_value(str(payload["key"]), payload["value"])
            # Return the authoritative detached sidebar so TUI-only settings
            # take effect immediately without holding a UI-side settings copy.
            result = self._snapshot()
            result["updated"] = str(payload["key"])
            return result
        if operation == "cooperation_status":
            return {
                "enabled": bool(getattr(session, "tool_approval_enabled", False)),
                "tools": sorted(getattr(session, "_approval_tools", [])),
                "agentAutonomous": bool(getattr(session, "agent_autonomous", True)),
            }
        if operation == "tool_approval_status":
            return {
                "enabled": bool(getattr(session, "tool_approval_enabled", False)),
                "tools": sorted(getattr(session, "_approval_tools", [])),
            }
        if operation == "agent_autonomy_status":
            return {"enabled": bool(getattr(session, "agent_autonomous", True))}
        if operation == "set_theme":
            session.settings_manager.set_theme(str(payload["theme"]))
        elif operation == "set_thinking":
            session.set_thinking_level(str(payload["level"]))
        elif operation == "cycle_thinking":
            session.cycle_thinking_level()
        elif operation == "set_temperature":
            session.set_temperature(float(payload["value"]))
        elif operation == "adjust_temperature":
            session.adjust_temperature(float(payload["delta"]))
        elif operation == "set_sampling":
            clear = payload.get("clear") or ()
            if not isinstance(clear, (list, tuple)):
                raise ValueError("clear must list top_p and/or top_k")
            normalized: list[str] = []
            for item in clear:
                if item in {"top_p", "topP"}:
                    normalized.append("top_p")
                elif item in {"top_k", "topK"}:
                    normalized.append("top_k")
                else:
                    raise ValueError("clear must list top_p and/or top_k")
            clear = normalized
            top_p = payload.get("topP")
            if isinstance(top_p, str):
                top_p = float(top_p)
            top_k = payload.get("topK")
            if isinstance(top_k, str):
                top_k = int(top_k)
            session.set_sampling(top_p=top_p, top_k=top_k, clear=tuple(clear))
        elif operation == "set_retry":
            mode = str(payload["mode"])
            session.settings_manager.set_retry_mode(mode)
            session.set_auto_retry_enabled(mode in ("on", "unlimited"))
        elif operation == "set_subagents":
            enabled = bool(payload["enabled"])
            scope = payload.get("scope", "global")
            if scope not in {"global", "run"}:
                raise ValueError("scope must be 'global' or 'run'")
            if getattr(session, "subagents_hard_disabled", False) and (scope == "run" or enabled):
                raise ValueError(
                    "Subagents are unavailable for this session because it was started with --no-subagents."
                )
            if scope == "run":
                set_run = getattr(session, "set_run_subagents_enabled", None)
                if not callable(set_run):
                    raise ValueError("run-scoped subagent policy is unavailable")
                set_run(enabled)
            else:
                session.settings_manager.set_subagents_enabled(enabled)
            notify = getattr(session, "notify_subagent_policy_changed", None)
            if callable(notify):
                notify()
            self._schedule_sidebar_refresh(self._epoch)
        elif operation == "set_tool_approval":
            enabled = bool(payload["enabled"])
            session.settings_manager.set_tool_approval(enabled)
            if enabled:
                session.bind_approval_callback(self._approval_callback)
            else:
                session.bind_approval_callback(None)
            session.set_tool_approval_enabled(enabled, reason="Tool approval disabled")
        elif operation == "set_agent_autonomy":
            enabled = bool(payload["enabled"])
            session.settings_manager.set_agent_autonomous(enabled)
            session.set_agent_autonomous(enabled)
        elif operation == "set_cooperation":
            # Legacy pair: approval follows ``enabled``, autonomy is the inverse.
            enabled = bool(payload["enabled"])
            session.settings_manager.set_tool_approval(enabled)
            session.settings_manager.set_agent_autonomous(not enabled)
            if enabled:
                session.bind_approval_callback(self._approval_callback)
            else:
                session.bind_approval_callback(None)
            session.set_tool_approval_enabled(enabled, reason="Cooperation disabled")
            session.set_agent_autonomous(not enabled)
        elif operation == "set_bash_output":
            session.settings_manager.set_bash_show_output(bool(payload["enabled"]))
        elif operation == "set_model":
            if bool(getattr(session, "is_streaming", False)):
                raise ValueError("model changes are unavailable while a response is streaming")
            model = session.model_registry.resolve(str(payload["provider"]), str(payload["model"]), allow_dynamic=True)
            if model is None:
                raise ValueError("model not found")
            await session.set_model(model)
            if bool(payload.get("save_default", True)):
                session.settings_manager.set_default_provider(model.provider)
                session.settings_manager.set_default_model(model.id)
        elif operation == "set_model_favorite":
            # Issue #99: marking a model favorite is a settings mutation, not a
            # model change, so it stays allowed while a response streams.  The
            # reply is the normal bounded snapshot: the refreshed favorites ride in
            # the sidebar DTO (``favoriteModels``) that the favorites panel and
            # picker already read, and a rejected request carries an actionable
            # ``error`` string instead of an exception.
            provider = str(payload["provider"])
            model_id = str(payload["model"])
            favorite = bool(payload["favorite"])
            epoch = self._epoch
            identity = model_identity(provider, model_id)
            if identity is None:
                return await self._model_favorite_result(
                    "Model favorites need both a provider and a model id. Choose the model in the picker."
                )
            if session is not self._session():
                return {"ok": False, "error": "Session changed; the favorite was not saved. Try again."}
            registry = getattr(session, "model_registry", None)
            resolved = registry.resolve(provider, model_id, allow_dynamic=True) if registry is not None else None
            if resolved is None:
                return await self._model_favorite_result(
                    f"Model not found: {provider}/{model_id}. Log in to that provider or add the model, then try again."
                )
            favorites = session.settings_manager.get_favorite_models()
            if (identity in favorites) != favorite:
                try:
                    session.settings_manager.toggle_favorite_model(provider, model_id)
                except ValueError as exc:
                    return await self._model_favorite_result(str(exc))
                if session is not self._session() or epoch != self._epoch:
                    return {"ok": False, "error": "Session changed while saving favorites; reopen the model picker."}
            return await self._model_favorite_result(None)
        elif operation == "cycle_model":
            model = await session.cycle_model()
            if model is None:
                return {"cycled": False, "snapshot": self._snapshot()}
            session.settings_manager.set_default_provider(model.model.provider)
            session.settings_manager.set_default_model(model.model.id)
        elif operation == "steer":
            self._journal_user_message(str(payload["text"]))
            await session.steer(str(payload["text"]))
        elif operation == "follow":
            self._journal_user_message(str(payload["text"]))
            await session.follow_up(str(payload["text"]))
        elif operation == "compact":
            return await session.compact(payload.get("instructions"))
        elif operation == "reload":
            return await session.reload()
        elif operation == "invoke_skill":
            return await session.invoke_skill(str(payload["name"]), str(payload.get("args", "")))
        elif operation == "clear_queues":
            return session.clear_pending_queues(str(payload.get("target", "all")))
        elif operation == "answer_extension":
            session.respond_extension_ui(
                request_id=str(payload["id"]), payload=payload.get("payload"), cancelled=bool(payload.get("cancelled"))
            )
        elif operation == "tree":
            return {"tree": session.session_manager.get_tree(), "leafId": session.session_manager.get_leaf_id()}
        elif operation == "navigate":
            self._sidebar_expensive = None
            result = await session.navigate_tree(
                str(payload["entryId"]),
                {"summarize": bool(payload["summarize"]), "customInstructions": payload["customInstructions"]},
            )
            if self._session() is not session:
                self._reset_journal_session()
                self._epoch += 1
                self._bind_session_events()
                self._bind_monitor()
            return result
        elif operation == "fork":
            self._sidebar_expensive = None
            previous_session = session
            result = await self._host.fork(str(payload["entryId"]))
            if self._session() is not previous_session:
                self._reset_journal_session()
                self._epoch += 1
                self._bind_session_events()
                self._bind_monitor()
            return self._snapshot() if result is not None else self._snapshot()
        elif operation == "delete_session":
            SessionManager.delete(str(payload["path"]), session.session_manager.session_dir)
        elif operation == "rename_session":
            target = str(payload["path"])
            name = str(payload["name"])
            (
                session.session_manager
                if target == session.session_manager.path
                else SessionManager.open(target, session.session_manager.session_dir)
            ).set_session_name(name)
        else:
            raise ValueError(f"unsupported TUI operation: {operation}")
        return await self.snapshot()

    async def _login_refresh(self, provider: str) -> dict[str, Any]:
        session = self._session()
        adapter = getattr(session, "providers", {}).get(provider)
        if adapter is None:
            raise ValueError(f"Provider adapter not found for {provider}.")
        key_info = session.model_registry.get_api_key_and_headers(ModelInfo(provider=provider, id=""))
        if not key_info.get("ok"):
            raise ValueError(str(key_info.get("error") or f"No API key for {provider}."))
        ok, error, fetched = await validate_and_fetch(
            adapter, key_info.get("apiKey", ""), provider, headers=key_info.get("headers") or None
        )
        fetched = fetched or []
        if not ok:
            raise ValueError(f"Authorization failed for {provider}: {error}")
        added = session.model_registry.register_models(provider, fetched) if fetched else 0
        if fetched:
            session.model_registry.persist_models(provider, fetched)
        return self._json(
            {
                "ok": True,
                "warning": error or "",
                "models": [fetched_entry_id(item) for item in fetched[:20]],
                "count": len(fetched),
                "added": added,
            }
        )

    async def _login(self, provider: str, api_key: str, model: str) -> dict[str, Any]:
        if not provider:
            raise ValueError("provider is required")
        session = self._session()
        registry = session.model_registry
        adapter = getattr(session, "providers", {}).get(provider)
        fetched: list[Any] = []
        warning = ""
        if adapter is not None and api_key:
            ok, warning, fetched_result = await validate_and_fetch(adapter, api_key, provider, model or None)
            fetched = list(fetched_result or [])
            if not ok:
                raise ValueError(f"Authorization failed for {provider}: {warning}")
        if api_key:
            registry.set_stored_api_key(provider, api_key)
        if fetched:
            registry.register_models(provider, fetched)
            registry.persist_models(provider, fetched)
        session.settings_manager.set_default_provider(provider)
        if model:
            selected = registry.resolve(provider, model, allow_dynamic=True)
            if selected is None:
                raise ValueError(f"Model not found for {provider}: {model}")
            session.settings_manager.set_default_model(selected.id)
            await session.set_model(selected)
        return self._json(
            {
                "ok": True,
                "warning": warning,
                "count": len(fetched),
                "models": [fetched_entry_id(item) for item in fetched[:20]],
            }
        )

    async def _oauth_login(self, provider: str) -> dict[str, Any]:
        session = self._session()
        adapter = getattr(session, "providers", {}).get(provider)
        if adapter is None:
            raise ValueError(f"Provider adapter not found for {provider}.")
        try:
            ok, error, fetched = await run_oauth_login(provider, adapter, session.model_registry)
        except OAuthError as exc:
            raise ValueError(f"Subscription login failed: {exc}") from exc
        if not ok:
            raise ValueError(f"Subscription login failed: {error}")
        fetched = fetched or []
        session.settings_manager.set_default_provider(provider)
        return self._json(
            {
                "ok": True,
                "warning": error or "",
                "count": len(fetched),
                "models": [fetched_entry_id(item) for item in fetched[:20]],
            }
        )

    def _mcp_browser_blocked(self) -> str:
        if self._mcp is None:
            return "MCP unavailable (started with --no-mcp)."
        if self._session().is_streaming:
            return "Stop or wait for the current response before changing MCP servers."
        if getattr(self._session(), "_is_readonly", False):
            return "MCP changes are unavailable under the Readonly capability policy."
        return ""

    @staticmethod
    def _mcp_browser_row(status: dict[str, Any]) -> dict[str, Any]:
        # Never send commands, arguments, environment, URLs, or raw exceptions.
        tools = status.get("tools") or []
        return {"name": str(status["name"]), "enabled": bool(status.get("enabled")),
                "running": bool(status.get("running")), "transport": str(status.get("transport", "unknown")),
                "runtimeState": str(status.get("runtimeState", "configured")),
                "toolCount": len(tools), "tools": [str(tool) for tool in tools[:100]],
                "toolsTruncated": len(tools) > 100,
                "restartAttempts": status.get("restartAttempts", 0),
                "maxRestartAttempts": status.get("maxRestartAttempts", 0),
                "hasError": bool(status.get("error"))}

    async def _mcp_enable(self, name: str) -> dict[str, Any]:
        if self._mcp is None:
            raise ValueError("MCP not available (started with --no-mcp).")
        session = self._session()
        config = session.settings_manager.get_mcp_servers().get(name)
        if not config or (not config.get("command") and not config.get("url")):
            raise ValueError(f"No MCP config for '{name}'.")
        added = await self._mcp.enable_server(
            name,
            str(config.get("command", "")),
            config.get("args") or [],
            config.get("env") or {},
            url=config.get("url"),
        )
        session.settings_manager.set_mcp_server_enabled(name, True)
        session.sync_mcp_tools()
        return self._json({"enabled": True, "name": name, "tools": list(added or [])})

    async def _mcp_disable(self, name: str) -> dict[str, Any]:
        if self._mcp is None:
            raise ValueError("MCP not available (started with --no-mcp).")
        session = self._session()
        known = any(item.get("name") == name for item in self._mcp.server_status())
        removed = await self._mcp.disable_server(name)
        if known:
            session.settings_manager.set_mcp_server_enabled(name, False)
            session.sync_mcp_tools()
        return self._json({"disabled": True, "known": known, "name": name, "tools": list(removed or [])})

    async def _approval_callback(self, tool_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        self._approval_counter += 1
        future: asyncio.Future[tuple[bool, str]] = asyncio.get_running_loop().create_future()
        origin = approval_callback_origin.get()
        origin_id = str(getattr(origin, "session_id", "") or "main")
        source: dict[str, Any] = {}
        getter = getattr(origin, "approval_source_fields", None)
        if callable(getter):
            source = dict(getter())
        pending = {
            "id": str(self._approval_counter),
            "future": future,
            "tool": tool_name,
            "origin": origin_id,
            "displayArgs": SubagentMonitor.display_tool_args(args),
            "source": source,
        }
        self._approvals.append(pending)
        if self._approval_active is None:
            self._publish_next_approval()
        return await future

    def _emit_approval_request(self, pending: dict[str, Any]) -> None:
        """Emit the neutral approval event while keeping TUI compatibility.

        ``tool_approval_request`` is the additive protocol event; the legacy
        ``tui_approval_request`` remains for existing TUI consumers.
        """
        source = pending.get("source") if isinstance(pending.get("source"), dict) else {}
        payload = {
            "approvalId": pending["id"],
            "tool": pending.get("tool", "tool"),
            "origin": pending.get("origin", "main"),
            "displayArgs": pending.get("displayArgs", ""),
            "epoch": self._epoch,
            **{key: source[key] for key in (
                "sessionId", "taskId", "attemptId", "graphId", "runNodeId", "subagent",
            ) if source.get(key) is not None},
        }
        self._session()._emit({"type": "tool_approval_request", **payload})

    def _publish_next_approval(self) -> None:
        if self._approval_active is not None or not self._approvals:
            return
        self._approval_active = self._approvals.popleft()
        pending = self._approval_active
        source = pending.get("source") if isinstance(pending.get("source"), dict) else {}
        # The neutral protocol event describes the request the human can answer
        # *now*; queued requests are announced when they become active.  This
        # keeps ``approval_resolve`` correlated with exactly one approvalId.
        self._emit_approval_request(pending)
        self._session()._emit(
            {
                "type": "tui_approval_request",
                "approvalId": pending["id"],
                "tool": pending.get("tool", "tool"),
                "origin": pending.get("origin", "main"),
                "displayArgs": pending.get("displayArgs", ""),
                **{key: source[key] for key in (
                    "sessionId", "taskId", "attemptId", "graphId", "runNodeId", "subagent",
                ) if source.get(key) is not None},
            }
        )

    def _close_waits(self, reason: str) -> None:
        pending = list(self._approvals)
        if self._approval_active:
            pending.append(self._approval_active)
        self._approvals.clear()
        self._approval_active = None
        for item in pending:
            if not item["future"].done():
                item["future"].set_result((False, reason))

    async def dispose(self) -> None:
        self._disposed = True
        self._close_journal()
        if self._sidebar_refresh_task is not None:
            self._sidebar_refresh_task.cancel()
            self._sidebar_refresh_task = None
        self._close_waits("TUI closed")
        try:
            self._session().pending_approval_closer = None
        except Exception:
            pass
        if callable(self._off_session):
            self._off_session()
            self._off_session = None
        self._listeners.clear()
        if callable(self._off_monitor):
            self._off_monitor()
            self._off_monitor = None
        failure: BaseException | None = None
        try:
            await self._host.dispose()
        except BaseException as exc:
            failure = exc
        if self._mcp is not None:
            try:
                await self._mcp.close()
            except BaseException:
                if failure is None:
                    raise
        if failure is not None:
            raise failure


def _session_dir_with_fallback(bootstrap: TuiBootstrap, settings: SettingsManager) -> str:
    """Mirror the CLI's writable configured-session-directory check."""
    configured = bootstrap.session_dir or settings.get_session_dir()
    if not configured:
        return get_default_session_dir(bootstrap.cwd, bootstrap.agent_dir)
    try:
        path = Path(configured)
        ensure_private_dir(path)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return str(path)
    except OSError:
        return get_default_session_dir(bootstrap.cwd, bootstrap.agent_dir)


def _safe_startup_data(mcp: McpManager | None, loader: DefaultResourceLoader) -> dict[str, Any]:
    """Copy bounded startup diagnostics for the UI; never print from its worker."""

    def strings(values: Any) -> list[str]:
        if not isinstance(values, list):
            return []
        return [str(value)[:4096] for value in values[:50]]

    diagnostics: dict[str, list[str]] = {}
    for name, getter_name in (
        ("skills", "get_skills"),
        ("extensions", "get_extensions"),
        ("prompts", "get_prompts"),
        ("themes", "get_themes"),
    ):
        getter = getattr(loader, getter_name, None)
        if callable(getter):
            result = getter()
            if isinstance(result, dict):
                values = strings(result.get("diagnostics"))
                if values:
                    diagnostics[name] = values
    return {
        "mcpErrors": strings(mcp.errors() if mcp is not None else []),
        "resourceDiagnostics": diagnostics,
    }


async def _close_if_possible(value: Any) -> None:
    """Best-effort construction rollback for objects owned by this worker."""
    for name in ("dispose", "close"):
        method = getattr(value, name, None)
        if callable(method):
            result = method()
            if inspect.isawaitable(result):
                await result
            return


async def create_tui_runtime(bootstrap: TuiBootstrap) -> TuiRuntimeHost:
    """Create all TUI resources on the worker loop, never on Textual's loop."""
    settings = SettingsManager.create(bootstrap.cwd, bootstrap.agent_dir)
    if bootstrap.no_bash_output:
        settings.set_bash_show_output(False, persist=False)
    auth = AuthStorage.create(str(Path(bootstrap.agent_dir) / "auth.json"))
    registry = ModelRegistry.create(auth, str(Path(bootstrap.agent_dir) / "models.json"))
    provider = bootstrap.provider or settings.get_default_provider() or "openai"
    if bootstrap.api_key:
        api_key_provider = provider
        if bootstrap.model and "/" in bootstrap.model and not bootstrap.provider:
            api_key_provider = bootstrap.model.split("/", 1)[0]
        auth.set_runtime_api_key(api_key_provider, bootstrap.api_key)
    loader = DefaultResourceLoader(
        cwd=bootstrap.cwd,
        agent_dir=bootstrap.agent_dir,
        settings_manager=settings,
        additional_extension_paths=list(bootstrap.extensions),
        additional_skill_paths=list(bootstrap.skills),
        additional_prompt_template_paths=list(bootstrap.prompt_templates),
        additional_theme_paths=list(bootstrap.themes),
        no_extensions=bootstrap.no_extensions or bootstrap.preset in {"readonly", "explore"},
        no_skills=bootstrap.no_skills,
        no_prompt_templates=bootstrap.no_prompt_templates,
        no_themes=bootstrap.no_themes,
        system_prompt=bootstrap.system_prompt,
        append_system_prompt=bootstrap.append_system_prompt,
    )
    mcp = None if bootstrap.no_mcp else McpManager.create(settings)
    runtime = None
    try:
        # This is deliberately before MCP/session construction, matching the
        # CLI startup ordering and keeping worker diagnostics available below.
        await loader.reload()
        if mcp is not None:
            await mcp.start()
        session_dir = _session_dir_with_fallback(bootstrap, settings)
        if bootstrap.no_session:
            manager = SessionManager.in_memory(bootstrap.cwd)
        elif bootstrap.session_path:
            manager = SessionManager.open(bootstrap.session_path, session_dir)
        elif bootstrap.continue_session or bootstrap.resume:
            manager = SessionManager.continue_recent(bootstrap.cwd, session_dir)
        elif bootstrap.fork:
            source = bootstrap.fork
            if "/" not in source and "\\" not in source and not source.endswith(".jsonl"):
                matches = [
                    item for item in SessionManager.list(bootstrap.cwd, session_dir) if item.id.startswith(source)
                ]
                if not matches:
                    matches = [item for item in SessionManager.list_all() if item.id.startswith(source)]
                if not matches:
                    raise ValueError(f"No session found matching '{bootstrap.fork}'")
                source = matches[0].path
            manager = SessionManager.fork_from(source, bootstrap.cwd, session_dir)
        else:
            manager = SessionManager.create(bootstrap.cwd, session_dir)
        model = None
        if bootstrap.model:
            selected_provider, selected_model = provider, bootstrap.model
            if "/" in selected_model and not bootstrap.provider:
                selected_provider, selected_model = selected_model.split("/", 1)
            model = registry.resolve(selected_provider, selected_model, allow_dynamic=True)
        if model is None:
            model = registry.select_default(settings.get_default_provider(), settings.get_default_model())
        scoped_models: list[dict[str, Any]] = []
        for raw in bootstrap.scoped_models:
            model_name, separator, thinking = raw.partition(":")
            if "/" in model_name:
                scoped_provider, scoped_id = model_name.split("/", 1)
                scoped = registry.find(scoped_provider, scoped_id)
            else:
                scoped = next((item for item in registry.all() if model_name.lower() in item.id.lower()), None)
            if scoped is not None:
                scoped_models.append({"model": scoped, "thinkingLevel": thinking if separator else None})
        tool_names = list(bootstrap.tools) if (bootstrap.no_tools or bootstrap.tools) else list(DEFAULT_TOOL_NAMES)
        if bootstrap.no_subagents:
            tool_names = [name for name in tool_names if name != "spawn_subagent"]
        bad_tools = [name for name in tool_names if name not in all_tools]
        if bad_tools:
            raise ValueError(f"Unknown tools: {', '.join(bad_tools)}")
        runtime_bootstrap = {
            "agentDir": bootstrap.agent_dir,
            "authStorage": auth,
            "modelRegistry": registry,
            "settingsManager": settings,
            "resourceLoader": loader,
            "resourceLoaderAlreadyLoaded": True,
            # Preserve the worker-resolved default model for the runtime; it is
            # not merely an explicit CLI selection.
            "model": model,
            "provider": bootstrap.provider,
            "thinkingLevel": bootstrap.thinking,
            "temperature": bootstrap.temperature if bootstrap.temperature is not None else (temperature_for_mode(bootstrap.temperature_mode) if bootstrap.temperature_mode else None),
            "explicitModel": bool(bootstrap.model or bootstrap.provider),
            "explicitThinking": bootstrap.thinking is not None,
            "explicitTemperature": bootstrap.temperature is not None or bootstrap.temperature_mode is not None,
            "tools": [all_tools[name] for name in tool_names],
            "mcpManager": mcp,
            "subagentsHardDisabled": bootstrap.no_subagents,
            "catalogRefresh": os.getenv("ONE_CATALOG_REFRESH", "1").lower() not in {"0", "false", "off"},
            "scopedModels": scoped_models,
            "preset": bootstrap.preset,
        }
        runtime_options = {
            "cwd": manager.cwd,
            "sessionManager": manager,
            "resourceLoader": loader,
        }
        runtime = await create_agent_session_runtime(runtime_bootstrap, runtime_options)
        # Keep the full worker bootstrap for every /new, /sessions switch and
        # fork.  Replacing it with {} silently dropped MCP, auth, tools and
        # extension configuration after the first session.
        tool_approval_override = bootstrap.tool_approval
        autonomy_override = bootstrap.agent_autonomous
        if bootstrap.cooperation:
            # Legacy --cooperation: approval on, questions allowed.
            if tool_approval_override is None:
                tool_approval_override = True
            if autonomy_override is None:
                autonomy_override = False
        host = TuiRuntimeHost(
            AgentSessionRuntimeHost(runtime_bootstrap, runtime),
            mcp,
            _safe_startup_data(mcp, loader),
            run_tool_approval=tool_approval_override,
            run_agent_autonomous=autonomy_override,
        )
        host._initial_image_paths = tuple(bootstrap.initial_image_paths)
        return host
    except BaseException:
        # Do not let a failed disposer mask construction failure or prevent later
        # owners from receiving their rollback attempt.
        for value in (runtime, mcp, loader):
            if value is None:
                continue
            try:
                await _close_if_possible(value)
            except BaseException:
                pass
        raise


TUI_COMMANDS = frozenset(
    {
        "snapshot",
        "status_snapshot",
        "checkpoints",
        "monitor_snapshot",
        "agent_history_page",
        "agent_prompt_page",
        "agent_inspector_page",
        "agents_page",
        "agent_link_page",
        "run_tree_page",
        "run_history_page",
        "task_graph_snapshot",
        "pending_parent_inputs",
        "cancel_run",
        "cancel_run_subtree",
        "prompt",
        "abort",
        "models_page",
        "models_entries",
        "evidence_page",
        "assistant_page",
        "history_page",
        "transcript_page",
        "transcript_local",
        "transcript_clear",
        "answer_question",
        "approval_resolve",
        "switch_session",
        "new_session",
        "handoff",
        "session_list",
        "session_list_page",
        "ui",
    }
)
