"""Pure provider-context pruning for stale tool-result messages."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from one.core.tool_observation import observation_digest


def prune_stale_tool_outputs(
    messages: list[dict[str, Any]],
    *,
    enabled: bool,
    recent_tokens: int,
    min_result_tokens: int,
    marker: str,
    estimate_tokens: Callable[[dict[str, Any]], int],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return a detached provider view and deterministic pruning statistics.

    The session message list is deliberately never modified. Untouched messages
    are safely shared; only messages whose top-level content is replaced are
    cloned. Tool results are
    represented as JSON text in a ``toolResult`` message; the replacement keeps
    its envelope (including any provider-specific call IDs) but contains only a
    bounded, safe JSON marker.
    """
    stats = {"count": 0, "tokensReclaimed": 0}
    if not enabled or min_result_tokens <= 0:
        return list(messages), stats

    protected = 0
    out = list(messages)
    for index in range(len(messages) - 1, -1, -1):
        original = messages[index]
        tokens = estimate_tokens(original)
        if protected < recent_tokens:
            protected += tokens
            continue
        if original.get("role") != "toolResult" or tokens < min_result_tokens:
            continue

        content = original.get("content", "")
        original_size = len(content) if isinstance(content, str) else len(str(content))
        payload: dict[str, Any] = {}
        if isinstance(content, str):
            try:
                candidate = json.loads(content)
                if isinstance(candidate, dict):
                    payload = candidate
            except (TypeError, ValueError):
                pass
        # A provider view passed back through this pure function remains stable.
        if payload.get("pruned") is True:
            continue

        tool = payload.get("tool")
        tool_name = tool[:128] if isinstance(tool, str) else "unknown"
        replacement: dict[str, Any] = {
            "tool": tool_name,
            "pruned": True,
            "originalSizeChars": original_size,
            "notice": marker[:512],
        }
        if isinstance(payload.get("ok"), bool):
            replacement["ok"] = payload["ok"]
        # Native/provider adapters may attach a call id in the JSON payload.
        for key in ("toolCallId", "tool_call_id"):
            value = payload.get(key)
            if isinstance(value, (str, int)):
                replacement[key] = str(value)[:128]

        pruned = dict(original)
        pruned["content"] = json.dumps(replacement, ensure_ascii=False, separators=(",", ":"))
        out[index] = pruned
        stats["count"] += 1
        stats["tokensReclaimed"] += max(0, tokens - estimate_tokens(pruned))
    return out, stats


def prune_tool_outputs_with_evidence(
    messages: list[dict[str, Any]],
    *,
    recent_tokens: int,
    min_result_tokens: int,
    marker: str,
    estimate_tokens: Callable[[dict[str, Any]], int],
    evidence_exists: Callable[[str], bool],
    digest_chars: int = 160,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """T009: evidence-gated, deterministic projection pruning (L1).

    Unlike ``prune_stale_tool_outputs`` this never prunes a result it cannot back
    with durable evidence.  A ``toolResult`` is elided only when its payload
    carries an ``evidenceId`` that ``evidence_exists`` confirms is readable for
    this session.  The replacement keeps the tool name, call id (if any), a short
    digest of the original text and the resolvable ``evidenceId`` so the model can
    re-read the full output.  Input is never mutated; only cloned messages are
    replaced.
    """
    stats = {"count": 0, "tokensReclaimed": 0}
    if min_result_tokens <= 0:
        return list(messages), stats
    protected = 0
    out = list(messages)
    for index in range(len(messages) - 1, -1, -1):
        original = messages[index]
        tokens = estimate_tokens(original)
        if protected < recent_tokens:
            protected += tokens
            continue
        if original.get("role") != "toolResult" or tokens < min_result_tokens:
            continue
        content = original.get("content", "")
        payload: dict[str, Any] = {}
        if isinstance(content, str):
            try:
                candidate = json.loads(content)
                if isinstance(candidate, dict):
                    payload = candidate
            except (TypeError, ValueError):
                payload = {}
        if payload.get("pruned") is True:
            continue
        evidence_id = payload.get("evidenceId")
        # No resolvable durable evidence -> no pruning.  This is the whole point
        # of L1: never drop information that cannot be recovered.
        if not isinstance(evidence_id, str) or not evidence_id or not evidence_exists(evidence_id):
            continue
        tool = payload.get("tool")
        tool_name = tool[:128] if isinstance(tool, str) else "unknown"
        original_text = content if isinstance(content, str) else str(content)
        # The digest describes the *outcome*, never the request envelope: the
        # arguments (commands, absolute paths, query strings) and provider
        # bookkeeping must not survive into context or a checkpoint. Redaction
        # (credentials, ANSI, home paths) is part of that description.
        digest = observation_digest(payload, max(0, digest_chars))
        replacement: dict[str, Any] = {
            "tool": tool_name,
            "pruned": True,
            "evidenceId": evidence_id,
            "digest": digest,
            "originalSizeChars": len(original_text),
            "notice": marker[:512],
            "evidenceInstruction": "Use evidence_read with this evidenceId to retrieve the complete output.",
        }
        if isinstance(payload.get("ok"), bool):
            replacement["ok"] = payload["ok"]
        for key in ("toolCallId", "tool_call_id"):
            value = payload.get(key)
            if isinstance(value, (str, int)):
                replacement[key] = str(value)[:128]

        pruned = dict(original)
        pruned["content"] = json.dumps(replacement, ensure_ascii=False, separators=(",", ":"))
        reclaimed = max(0, tokens - estimate_tokens(pruned))
        if reclaimed <= 0:
            # No real reduction: skip so the tier is ignored, not applied blindly.
            continue
        out[index] = pruned
        stats["count"] += 1
        stats["tokensReclaimed"] += reclaimed
    return out, stats
