"""Deterministic, sanitised one-line summaries of tool results.

A checkpoint is durable and self-contained: it must describe *what a tool
returned* without copying the provider envelope (``args``, ``notice``,
``evidenceInstruction``, ``pruned``) or credentials. Full records stay in
evidence; the observation is only the digest that survives compaction.

Nothing here calls a model or executes a tool. Both the extractive checkpoint
fallback and the provider-context pruning marker use these helpers so they
cannot drift apart: the same text that is safe in a marker is safe in a
checkpoint.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
import re
from typing import Any

from one.core.provider_login import _redact_credentials
from one.tools.common import sanitize_display_text

MAX_GIST_CHARS = 240
MAX_DIGEST_CHARS = 160
MAX_TOOL_NAME_CHARS = 32
# Collapse serialized whitespace; a gist is a single display line.
_WHITESPACE = re.compile(r"\s+")
_RESULT_KEYS = ("result", "outputText", "output", "stdout", "text")
_ERROR_KEYS = ("error", "errorType")
# Quoted JSON keys would re-introduce provider/envelope syntax into a checkpoint,
# which the strict residue guard (correctly) treats as a tool-call artifact.
_QUOTED_ENVELOPE_KEYS = ('"tool"', '"tool_calls"', '"function_call"')
# An envelope slice starts with a JSON object and mentions its own args/tool.
_ENVELOPE_HINT = re.compile(r'^\s*\{.*"(?:tool|args|command|patchText)"', re.S)


def _looks_like_envelope(text: str) -> bool:
    """True when *text* is (a slice of) a serialized tool payload envelope."""
    return isinstance(text, str) and bool(_ENVELOPE_HINT.match(text))


def _shorten_home(text: str) -> str:
    """Replace the current home directory with ``~`` so it is not exported."""
    try:
        home = os.path.expanduser("~")
    except Exception:  # pragma: no cover - defensive, expanduser does not raise
        return text
    if not isinstance(home, str) or len(home) < 2 or home == os.sep:
        return text
    # A plain substring replace would rewrite a *sibling* directory such as
    # ``/home/picon2`` into ``~2``. Only a path component boundary counts.
    boundary = re.compile(re.escape(home) + r"(?=$|[/\\])")
    return boundary.sub("~", text)


def _neutralise_envelope_syntax(text: str) -> str:
    for quoted in _QUOTED_ENVELOPE_KEYS:
        if quoted in text:
            text = text.replace(quoted, quoted.strip('"'))
    return text


def redacted_text(value: Any, limit: int = MAX_GIST_CHARS) -> str:
    """Return one safe, bounded line: no ANSI, credentials, or home paths."""
    text = sanitize_display_text(str(value or ""))
    text = _redact_credentials(text)
    text = _shorten_home(text)
    text = _WHITESPACE.sub(" ", text).strip()
    text = _neutralise_envelope_syntax(text)
    if limit > 0 and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _json_object(content: Any) -> dict[str, Any] | None:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return None
    try:
        candidate = json.loads(content)
    except (TypeError, ValueError):
        return None
    return candidate if isinstance(candidate, dict) else None


def _first_meaningful_line(text: Any) -> str:
    if not isinstance(text, str):
        text = str(text or "")
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith(("{", "[", "```")):
            return stripped
    return text.strip()


def _outcome_text(payload: dict[str, Any]) -> str:
    """Extract the human-meaningful outcome, never the request arguments."""
    if payload.get("pruned") is True:
        size = payload.get("originalSizeChars")
        size_text = f" ({size} chars)" if isinstance(size, int) and not isinstance(size, bool) else ""
        # Markers written before the digest fix carry a slice of the JSON
        # envelope, which must never become a headline. Only a plain-text digest
        # (the outcome) is reusable; anything that looks like an envelope is
        # stale, including an *incomplete* JSON slice that does not parse.
        digest = payload.get("digest")
        if isinstance(digest, str) and digest.strip() and _json_object(digest) is None and not _looks_like_envelope(digest):
            return f"{_first_meaningful_line(digest)}{size_text}"
        # The caller supplies the ok/error label; do not repeat it here.
        return f"output elided{size_text}"
    if payload.get("ok") is False:
        for key in _ERROR_KEYS:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return _first_meaningful_line(value)
        return "failed without details"
    for key in _RESULT_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _first_meaningful_line(value)
        if isinstance(value, list) and value:
            return f"{len(value)} items"
    for key in _ERROR_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return _first_meaningful_line(value)
    return "completed"


def evidence_suffix(evidence_id: Any) -> str:
    """Return the full id verbatim: SessionManager matches ids exactly."""
    if isinstance(evidence_id, str) and evidence_id.strip():
        return f" ev:{evidence_id.strip()}"
    return ""


def observation_gist(content: Any, *, limit: int = MAX_GIST_CHARS) -> str:
    """One bounded line describing a tool result; never its JSON envelope.

    ``limit`` bounds the whole line, including the tool name and the evidence
    id, so a marker or a checkpoint section cannot be inflated by a long name.
    """
    payload = _json_object(content)
    if payload is None:
        body = redacted_text(_first_meaningful_line(content), limit)
        return body or "no output"

    tool = payload.get("tool")
    tool_name = (tool.strip()[:MAX_TOOL_NAME_CHARS] if isinstance(tool, str) and tool.strip() else "tool")
    suffix = evidence_suffix(payload.get("evidenceId"))
    reserved = len(tool_name) + len(suffix) + 2
    # The evidence id is the only route back to the full record, so it is never
    # truncated: shrink the body instead, and let the line exceed ``limit`` only
    # when the id alone already does.
    body = redacted_text(_outcome_text(payload), max(40, limit - reserved))
    line = f"{tool_name}: {body}{suffix}"
    if len(line) <= limit or not suffix:
        return line[:limit]
    head = line[: -len(suffix)]
    keep = max(0, limit - len(suffix))
    return (head[:keep].rstrip() + suffix) if keep else suffix.strip()


def observation_digest(content: Any, limit: int = MAX_DIGEST_CHARS) -> str:
    """Sanitised digest of a result, taken from its outcome rather than args."""
    # ``limit <= 0`` must not mean "unbounded": a digest is always bounded.
    limit = limit if limit > 0 else MAX_DIGEST_CHARS
    payload = _json_object(content)
    if payload is None:
        return redacted_text(content, limit)
    source = _outcome_text(payload)
    return redacted_text(source, limit) or redacted_text(content, limit)
