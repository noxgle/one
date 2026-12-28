"""ChatGPT/Codex subscription backend.

Talks to the Codex Responses API used by ChatGPT Plus/Pro subscriptions.
This endpoint is not part of the public OpenAI API — it is externally controlled
by OpenAI and may change without notice.  Third-party use of subscription
credentials against this backend is at the user's own risk and may violate the
ChatGPT Terms of Service.

The API speaks the **Responses API** (not chat/completions) with several
mandatory quirks:

- replayed user items use ``input_text`` and assistant items use
  ``output_text`` (plain ``text`` is rejected)
- ``store: false`` is mandatory
- ``instructions`` (system prompt) is required; stateless — full history
  every request
- images are sent as ``input_image`` content parts on the user message
- headers: Bearer access token + ``ChatGPT-Account-Id`` (injected by the
  model registry from the stored OAuth record), ``originator``, and the
  legacy random ``session_id``. When stable affinity is enabled, the official
  hyphenated ``session-id`` and ``thread-id`` headers carry one stable,
  non-secret lineage id so provider-side prompt caching can key on it.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from one.core.attachments import AttachmentStorageError

from .base import ChatResult, NativeToolCall, ProviderAdapter, native_tool_replay_pairs
from .native_compaction import (
    NativeCompactionHTTPError,
    NativeCompactionProtocolError,
    sanitize_native_raw,
    validate_native_items,
)


class MissingBlobError(AttachmentStorageError):
    """Raised when a required image blob is missing or corrupt before HTTP."""


class PromptCacheUnsupportedError(RuntimeError):
    """Raised when the backend rejects prompt-cache fields (400/422).

    Carries the HTTP status so the session can retry once without the cache
    fields and remember the fallback for the rest of the session.
    """

    def __init__(self, status_code: int) -> None:
        super().__init__(f"chatgpt prompt cache unsupported (HTTP {status_code})")
        self.status_code = status_code

BASE_URL = "https://chatgpt.com/backend-api/codex"
# The /models endpoint gates on client_version: a stale/too-low value returns
# an empty {"models": []} with no error. Keep this at a current CLI version.
CLIENT_VERSION = "1.0.0"
ORIGINATOR = "codex_cli_rs"

# Responses does not expose minimal/xhigh; use its nearest supported bounds.
_EFFORT_BY_LEVEL = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "high"}
# GPT-6.2+ exposes xhigh natively; older models still clamp it to high.
_EFFORT_BY_LEVEL_62 = {"minimal": "low", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh"}


def _effort_for(model: str, thinking_level: str) -> str | None:
    """Resolve the Responses reasoning effort for a model/level pair."""
    table = _EFFORT_BY_LEVEL_62 if _is_gpt_62(model) else _EFFORT_BY_LEVEL
    return table.get(thinking_level)


def _is_gpt_62(model: str) -> bool:
    """True for GPT-6.2 family slugs (e.g. gpt-6.2-sol, gpt-6.2-astra)."""
    return isinstance(model, str) and model.startswith("gpt-6.2")


# Backend rejects requests with empty `instructions`; sessions that carry no
# system message fall back to this short, constant base prompt. It is kept
# model-agnostic (no "GPT-5") so it stays byte-identical across requests and
# does not break the stable cache prefix.
_BASE_INSTRUCTIONS = (
    "You are a coding agent running inside the `one` terminal agent. Help the "
    "user with software engineering tasks: read and edit code, run commands, "
    "and explain your work concisely."
)

# 120 s is the direct-call/default finite transport watchdog. AgentSession
# overrides it with a longer value for managed streams so its meaningful-token
# idle timeout remains authoritative.
_IDLE_SSE_TIMEOUT = 120


def _error_with_body(status_code: int, body: str) -> RuntimeError:
    """Build an error carrying the server's response body (diagnosability)."""
    snippet = (body or "").strip()
    if len(snippet) > 800:
        snippet = snippet[:800] + "…"
    return RuntimeError(f"chatgpt API error {status_code}: {snippet}")


_AFFINITY_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
)


def _safe_affinity_id(value: str | None) -> str | None:
    """Return a header-safe affinity id, or None when it is not trustworthy."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 128:
        return None
    if any(char not in _AFFINITY_ID_CHARS for char in candidate):
        return None
    return candidate


class CodexResponsesAdapter(ProviderAdapter):
    summary_position = "suffix"
    # ChatGPT backend support for tool_choice=none is not verified.
    supports_cache_aware_compaction = False
    name = "chatgpt"
    supports_native_tools = True

    def _headers(
        self,
        api_key: str,
        extra: dict[str, str] | None = None,
        affinity_id: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "content-type": "application/json",
            "originator": ORIGINATOR,
            "User-Agent": f"codex_cli_rs/{CLIENT_VERSION}",
            # Legacy underscore header kept for compatibility with earlier
            # behavior. Official clients use the stable hyphenated headers
            # below so provider-side prompt caching can key on the session.
            "session_id": str(uuid.uuid4()),
        }
        stable_id = _safe_affinity_id(affinity_id)
        if stable_id:
            headers["session-id"] = stable_id
            headers["thread-id"] = stable_id
        if extra:
            for k, v in extra.items():
                if v:
                    headers[k] = v
        return headers

    # ------------------------------------------------------------------
    # Image helpers (Responses API: input_image content parts)
    # ------------------------------------------------------------------

    def _read_blob(self, storage_dir: str, blob_hash: str) -> bytes | None:
        """Read a blob from the local store (inline import to avoid circular deps)."""
        try:
            from one.core.attachments import read_blob_bytes
            return read_blob_bytes(storage_dir, blob_hash)
        except Exception:
            return None

    def _build_image_part(self, image_ref: dict[str, Any], storage_dir: str) -> dict[str, Any]:
        """Build an ``input_image`` part from an image reference.

        The Responses API uses ``input_image`` content parts with an
        ``image_url`` field holding a data-URI (``data:<mime>;base64,<b64>``).

        Raises ``MissingBlobError`` when the blob is missing, corrupt, or
        unreadable — the provider never silently drops an image.
        """
        blob_hash = image_ref.get("blobHash") or image_ref.get("blob_hash")
        mime = image_ref.get("mime", "image/png")
        if not blob_hash or not storage_dir:
            raise MissingBlobError(
                f"image reference missing blob_hash/storage_dir: {image_ref}"
            )
        raw = self._read_blob(storage_dir, blob_hash)
        if raw is None:
            raise MissingBlobError(
                f"required image blob missing or corrupt: {blob_hash}"
            )
        b64 = base64.b64encode(raw).decode("ascii")
        return {"type": "input_image", "image_url": f"data:{mime};base64,{b64}"}

    # ------------------------------------------------------------------

    def _build_payload(
        self,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        stream: bool,
        max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None,
        storage_dir: str = "",
        tools: list[dict[str, Any]] | None = None,
        *,
        disable_tool_calls: bool = False,
        native_compaction_threshold: int | None = None,
        native_input_items: list[dict[str, Any]] | None = None,
        prompt_cache: dict[str, Any] | None = None,
        api_key: str = "",
        runtime_context: str | None = None,
    ) -> dict[str, Any]:
        native_enabled = self.supports_native_compaction_for(model, f"{BASE_URL}/responses")
        if not native_enabled and native_input_items is not None:
            raise NativeCompactionProtocolError("Native compaction is unsupported")
        if native_enabled and native_compaction_threshold is not None and (
            isinstance(native_compaction_threshold, bool)
            or not isinstance(native_compaction_threshold, int)
            or native_compaction_threshold <= 0
        ):
            raise NativeCompactionProtocolError("Invalid native compaction threshold")
        # Top-level Responses `instructions` are appended after `input` for
        # GPT-6.2+, so they are suitable for volatile per-request context that
        # must retain developer authority without changing the cached prefix.
        instructions = _BASE_INSTRUCTIONS
        if runtime_context and runtime_context.strip():
            instructions = f"{instructions}\n\n{runtime_context.strip()}"
        input_items: list[dict[str, Any]] = []
        paired_calls, paired_outputs = native_tool_replay_pairs(messages)
        # An explicit breakpoint is only meaningful on the block that ends the
        # reusable prefix: everything after it may change without invalidating
        # the cached prefix.  AgentSession keeps the system message stable and
        # sends volatile state (plan, date) as a trailing message, so the first
        # developer block is the stable prefix (issue #93).
        stable_breakpoint = bool(
            prompt_cache and prompt_cache.get("enabled") and prompt_cache.get("stableBreakpoint")
        )
        stable_breakpoint_used = False

        # Validate all image blobs BEFORE building the payload (no HTTP).
        if images:
            for img in images:
                blob_hash = img.get("blobHash") or img.get("blob_hash")
                if not blob_hash:
                    raise MissingBlobError(
                        f"image reference missing blob_hash: {img}"
                    )
                raw = self._read_blob(storage_dir, blob_hash)
                if raw is None:
                    raise MissingBlobError(
                        f"required image blob missing or corrupt before HTTP: {blob_hash}"
                    )

        # Track which user turn gets the images (last user turn = current turn).
        last_user_idx = -1
        for i, m in enumerate(messages):
            if m.get("role") == "user":
                last_user_idx = i

        for idx, m in enumerate(messages):
            role = m.get("role")
            content = m.get("content", "")
            # Stateless Responses replay requires the original function_call
            # item followed by its function_call_output, not a textual summary.
            if role == "assistant" and isinstance(m.get("_nativeToolCalls"), list):
                for call_index, call in enumerate(m["_nativeToolCalls"]):
                    # Do not send malformed calls back to Responses.  They are
                    # retained in the normalized result so AgentSession can
                    # issue its bounded diagnostic/repair, but Responses
                    # rejects an empty function name with HTTP 400 before that
                    # repair can run.
                    if (
                        (idx, call_index) in paired_calls
                        and isinstance(call, dict)
                        and isinstance(call.get("id"), str)
                        and call["id"].strip()
                        and isinstance(call.get("name"), str)
                        and call["name"].strip()
                    ):
                        arguments = call.get("arguments")
                        input_items.append(
                            {
                                "type": "function_call",
                                "call_id": call["id"],
                                "name": call["name"],
                                "arguments": (
                                    json.dumps(arguments, ensure_ascii=False)
                                    if isinstance(arguments, dict)
                                    else str(arguments or "")
                                ),
                            }
                        )
                if not content:
                    continue
            if idx in paired_outputs:
                # Retain the untrusted-output boundary added by flattening.
                # Exact call-id matching has already established that this is
                # a valid Responses item rather than an orphaned user message.
                input_items.append(
                    {
                        "type": "function_call_output",
                        "call_id": m["_nativeToolCallId"],
                        "output": str(content),
                    }
                )
                continue
            if role == "system":
                # GPT-6.2+ never caches top-level `instructions`; the stable
                # system prompt must live as the first `developer` message in
                # `input` so it participates in prompt caching. `instructions`
                # is left as a short, constant text (the backend rejects an
                # empty value).
                if str(content).strip():
                    text_block: dict[str, Any] = {"type": "input_text", "text": str(content)}
                    if stable_breakpoint and not stable_breakpoint_used:
                        # Marked on the content block itself: this block and all
                        # prompt content before it form the reusable prefix.
                        text_block["prompt_cache_breakpoint"] = {"mode": "explicit"}
                        stable_breakpoint_used = True
                    input_items.append(
                        {
                            "type": "message",
                            "role": "developer",
                            "content": [text_block],
                        }
                    )
                continue
            input_role = "user" if role == "user" else "assistant"
            if input_role == "user" and idx == last_user_idx:
                # Build content parts for the last user turn:
                # text parts + image parts (input_image).
                parts: list[dict[str, Any]] = []
                if isinstance(content, str) and content.strip():
                    parts.append({"type": "input_text", "text": content.strip()})
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get("type") in ("input_text", "text"):
                            parts.append(part)
                if images:
                    for img in images:
                        parts.append(self._build_image_part(img, storage_dir))
                # Use parts list (may be just text if no images)
                content_for_item = parts if parts else [{"type": "input_text", "text": str(content)}]
            else:
                content_for_item = [
                    {"type": "input_text" if input_role == "user" else "output_text", "text": str(content)}
                ]
            input_items.append(
                {
                    "type": "message",
                    "role": input_role,
                    "content": content_for_item,
                }
            )
        payload: dict[str, Any] = {
            "model": model,
            "instructions": instructions,
            "input": input_items,
            "store": False,
            "stream": stream,
        }
        if native_enabled:
            if native_input_items is not None:
                payload["input"] = validate_native_items(native_input_items)
            if native_compaction_threshold is not None:
                payload["context_management"] = [{"type": "compaction", "compact_threshold": native_compaction_threshold}]
        if max_tokens is not None:
            payload["max_output_tokens"] = max_tokens
        effort = _effort_for(model, thinking_level)
        if effort:
            # Request readable summaries rather than only invisible reasoning.
            payload["reasoning"] = {"effort": effort, "summary": "auto"}
        if tools:
            # Built-in schemas intentionally have optional properties; do not
            # claim Responses strict-mode conformance (which requires every
            # property to be required) on this compatibility schema.
            payload["tools"] = [{"type": "function", "name": t["name"], "description": t.get("description", ""), "parameters": t["parameters"]} for t in tools]
        if disable_tool_calls and tools:
            payload["tool_choice"] = "none"
        if prompt_cache and prompt_cache.get("enabled"):
            ttl = prompt_cache.get("ttl", "30m")
            if ttl not in ("30m", "12h"):
                raise ValueError(f"unsupported prompt cache ttl: {ttl}")
            options: dict[str, Any] = {"mode": "implicit", "ttl": ttl}
            if prompt_cache.get("prewarm"):
                options["prewarm"] = True
            payload["prompt_cache_options"] = options
            # `stableBreakpoint` marks the stable developer block above, not a
            # request-wide flag: a breakpoint with no block cannot isolate the
            # stable prefix from the dynamic tail (issue #93).  Native replay
            # replaces `input` with durable items and therefore carries no
            # developer block; nothing is added there.
            key = prompt_cache.get("key")
            if key and key != "off":
                # `account` maps to a stable, non-secret key derived from the
                # credential so all sessions of one account share a cache
                # partition without leaking the token. Never per-session.
                if key == "account":
                    import hashlib

                    key = "acct-" + hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
                payload["prompt_cache_key"] = str(key)
        return payload

    @staticmethod
    def _extract_output(data: dict[str, Any]) -> tuple[str, dict[str, Any], str | None]:
        text_parts: list[str] = []
        output = data.get("output", [])
        if not isinstance(output, list):
            output = []
        for item in output:
            if not isinstance(item, dict):
                continue
            if item.get("type") != "message":
                continue
            content = item.get("content", [])
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") == "output_text":
                    text = part.get("text")
                    if isinstance(text, str):
                        text_parts.append(text)
        usage = data.get("usage") or {}
        status = data.get("status")
        return "".join(text_parts), usage if isinstance(usage, dict) else {}, status if isinstance(status, str) else None

    @staticmethod
    def _extract_reasoning_summaries(data: dict[str, Any]) -> list[str]:
        """Extract only human-readable reasoning summaries from Responses output."""
        summaries: list[str] = []
        output = data.get("output", [])
        if not isinstance(output, list):
            return summaries
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "reasoning":
                continue
            summary = item.get("summary")
            if summary is None:
                continue
            entries = summary if isinstance(summary, list) else [summary]
            for entry in entries:
                if isinstance(entry, str):
                    summaries.append(entry)
                elif isinstance(entry, dict):
                    text = entry.get("text")
                    if isinstance(text, str) and (
                        entry.get("type") in (None, "summary_text")
                    ):
                        summaries.append(text)
        return summaries

    @staticmethod
    def _summary_key(chunk: dict[str, Any]) -> tuple[Any, ...]:
        """Return the stable identity supplied by Responses for a summary part."""
        return tuple(
            chunk.get(name)
            for name in ("item_id", "output_index", "summary_index", "content_index")
        )

    @staticmethod
    def _summary_text(value: Any) -> str | None:
        """Accept a textual summary value, never event metadata."""
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            text = value.get("text")
            return text if isinstance(text, str) else None
        return None

    @staticmethod
    def _incomplete_error(response: Any) -> RuntimeError:
        details = response.get("incomplete_details") if isinstance(response, dict) else None
        if not details and isinstance(response, dict):
            details = response.get("error")
        return RuntimeError(f"chatgpt responses incomplete: {details or 'response ended before completion'}")

    async def chat(
        self,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        thinking_level: str,
        headers: dict[str, str] | None = None,
        on_delta: Callable[[str], None] | None = None,
        on_thinking_delta: Callable[[str], None] | None = None,
        on_tool_call_delta: Callable[[str, str], None] | None = None,
        max_tokens: int | None = None,
        images: list[dict[str, Any]] | None = None,
        storage_dir: str = "",
        tools: list[dict[str, Any]] | None = None,
        stream_transport_timeout: float | None = None,
        codex_affinity_id: str | None = None,
        *,
        disable_tool_calls: bool = False,
        native_compaction_threshold: int | None = None,
        native_input_items: list[dict[str, Any]] | None = None,
        safe_errors: bool = False,
        prompt_cache: dict[str, Any] | None = None,
        runtime_context: str | None = None,
    ) -> ChatResult:
        url = f"{BASE_URL}/responses"
        native_enabled = self.supports_native_compaction_for(model, url) and (
            native_compaction_threshold is not None or native_input_items is not None
        )
        payload = self._build_payload(
            model, messages, thinking_level,
            # ChatGPT's Responses endpoint requires SSE, including calls made
            # for compaction where AgentSession intentionally supplies no live
            # callback.
            stream=True, max_tokens=max_tokens,
            images=images, storage_dir=storage_dir, tools=tools, disable_tool_calls=disable_tool_calls,
            native_compaction_threshold=native_compaction_threshold, native_input_items=native_input_items,
            prompt_cache=prompt_cache,
            api_key=api_key,
            runtime_context=runtime_context,
        )
        req_headers = self._headers(api_key, extra=headers, affinity_id=codex_affinity_id)
        transport_timeout = stream_transport_timeout or _IDLE_SSE_TIMEOUT

        text_parts: list[str] = []
        had_thinking = False
        usage: dict[str, Any] = {}
        stop_reason: str | None = None
        output_truncated = False
        raw_last: dict[str, Any] = {}
        native_done: dict[int, dict[str, Any]] = {}
        native_output: list[dict[str, Any]] | None = None
        summary_delta_keys: set[tuple[Any, ...]] = set()
        # Responses identifies a streamed output item by item.id/item_id.  A
        # call_id identifies the eventual replay item, not another pending
        # stream item.  Keeping those namespaces separate prevents one logical
        # call from being accumulated twice when terminal events omit item.id.
        call_parts: dict[str, dict[str, Any]] = {}
        item_keys: dict[str, str] = {}
        output_keys: dict[str, str] = {}
        finalized_item_ids: set[str] = set()
        finalized_call_ids: set[str] = set()
        finalized_calls: list[NativeToolCall] = []
        call_sequence = 0

        def item_identity(value: dict[str, Any]) -> str | None:
            for field in ("item_id", "id"):
                raw = value.get(field)
                if raw is not None and str(raw):
                    return str(raw)
            return None

        def get_call(value: dict[str, Any]) -> dict[str, Any]:
            nonlocal call_sequence
            item_id = item_identity(value)
            output_index = value.get("output_index")
            key = item_keys.get(item_id) if item_id else None
            if key is None and item_id is None and output_index is not None:
                key = output_keys.get(str(output_index))
            if key is None:
                key = f"call-{call_sequence}"
                call_sequence += 1
                call_parts[key] = {"id": "", "name": "", "arguments": ""}
            call = call_parts[key]
            if item_id:
                item_keys[item_id] = key
                call["_item_id"] = item_id
            # Keep the provider's output position as a fallback bridge for
            # terminal events which omit item_id; it never becomes a second
            # pending identity when a stable item id is available.
            if output_index is not None:
                output_keys[str(output_index)] = key
            return call

        def update_call(
            value: dict[str, Any], *, delta: str | None = None, final_arguments: bool = False
        ) -> dict[str, Any]:
            call = get_call(value)
            name = value.get("name")
            if isinstance(name, str) and name:
                call["name"] = name
            # call_id is the id that function_call_output must reference.  An
            # argument delta commonly has only item_id; retain it until a later
            # output-item event supplies the real call_id.
            call_id = value.get("call_id")
            if call_id is not None and str(call_id):
                call["id"] = str(call_id)
            if delta is not None:
                call["arguments"] += delta
                if delta:
                    try:
                        if on_tool_call_delta:
                            on_tool_call_delta(str(call.get("name") or ""), delta)
                    except Exception:
                        pass
            elif final_arguments and "arguments" in value and value.get("arguments") is not None:
                # Final item payload is authoritative and contains the complete
                # arguments, rather than another streamed fragment.
                call["arguments"] = value["arguments"]
            return call

        def finalize_call(value: dict[str, Any]) -> None:
            """Finalize one output item once; only output_item.done is decisive."""
            item_id = item_identity(value)
            call_id = str(value.get("call_id") or "")
            if (item_id and item_id in finalized_item_ids) or (call_id and call_id in finalized_call_ids):
                return
            call = update_call(value, final_arguments=True)
            # A terminal item can contain the authoritative id even when no
            # preceding added event supplied one.
            call_id = str(value.get("call_id") or call.get("id") or "")
            raw_args = call.get("arguments", "")
            try:
                arguments: dict[str, Any] | str = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                arguments = raw_args
            finalized_calls.append({"id": call_id, "name": str(call.get("name") or ""), "arguments": arguments})
            if item_id:
                finalized_item_ids.add(item_id)
            if call_id:
                finalized_call_ids.add(call_id)
            # Pending records are intentionally not emitted at stream end.
            for key, pending in list(call_parts.items()):
                if pending is call:
                    del call_parts[key]
                    break

        def ingest_completed_calls(response: dict[str, Any]) -> None:
            """Use the completed response only for calls without a done event."""
            output = response.get("output")
            if not isinstance(output, list):
                return
            for item in output:
                if not isinstance(item, dict) or item.get("type") != "function_call":
                    continue
                item_id = item_identity(item)
                call_id = str(item.get("call_id") or "")
                if (item_id and item_id in finalized_item_ids) or (call_id and call_id in finalized_call_ids):
                    continue
                finalize_call(item)

        async with httpx.AsyncClient(timeout=httpx.Timeout(transport_timeout, connect=30, write=30)) as client:
            async with client.stream("POST", url, json=payload, headers=req_headers) as resp:
                if resp.is_error:
                    if native_enabled or safe_errors:
                        raise NativeCompactionHTTPError(resp.status_code)
                    raw_body = await resp.aread()
                    # A 400/422 while prompt-cache fields are present usually
                    # means the backend does not support them. Signal a typed
                    # fallback instead of leaking the raw body.
                    if prompt_cache and prompt_cache.get("enabled") and resp.status_code in (400, 422):
                        raise PromptCacheUnsupportedError(resp.status_code)
                    raise _error_with_body(resp.status_code, raw_body.decode(errors="replace"))
                aiter = resp.aiter_lines()
                while True:
                    try:
                        line = await asyncio.wait_for(
                            aiter.__anext__(), timeout=transport_timeout
                        )
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        raise RuntimeError(
                            f"SSE stream idle for {transport_timeout:.0f}s — "
                            "the request did not resolve within the idle timeout"
                        )
                    if not line or not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if not data_str or data_str == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        if native_enabled:
                            raise NativeCompactionProtocolError("Invalid native compaction stream") from None
                        continue
                    if not isinstance(chunk, dict):
                        if native_enabled:
                            raise NativeCompactionProtocolError("Invalid native compaction stream")
                        continue
                    ctype = chunk.get("type")
                    if native_enabled and not isinstance(ctype, str):
                        raise NativeCompactionProtocolError("Invalid native compaction stream")
                    if native_enabled and ctype == "response.completed" and isinstance(chunk.get("response"), dict):
                        if chunk["response"].get("status") == "incomplete":
                            ctype = "response.incomplete"
                    if (native_enabled or safe_errors) and ctype in {"response.failed", "error"}:
                        raise RuntimeError("chatgpt responses failed")
                    raw_last = chunk
                    if ctype == "response.output_text.delta":
                        delta = chunk.get("delta")
                        if delta:
                            delta_s = str(delta)
                            text_parts.append(delta_s)
                            if on_delta and not native_enabled:
                                try:
                                    on_delta(delta_s)
                                except Exception:
                                    pass
                    elif ctype in {
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.delta",
                    }:
                        reasoning_delta = self._summary_text(chunk.get("delta"))
                        if reasoning_delta:
                            had_thinking = True
                            summary_delta_keys.add(self._summary_key(chunk))
                        if reasoning_delta and on_thinking_delta and not native_enabled:
                            try:
                                on_thinking_delta(reasoning_delta)
                            except Exception:
                                pass
                    elif ctype == "response.reasoning_summary_text.done":
                        # A done event repeats the complete text after delta
                        # events. Emit it only when it was not streamed.
                        key = self._summary_key(chunk)
                        summary_text = self._summary_text(chunk.get("text"))
                        had_thinking = had_thinking or bool(summary_text)
                        if summary_text and key not in summary_delta_keys and on_thinking_delta and not native_enabled:
                            try:
                                on_thinking_delta(summary_text)
                            except Exception:
                                pass
                    elif ctype == "response.reasoning_summary_part.done":
                        # Older part events carry the completed text nested in
                        # `part`, with the same no-duplicate fallback.
                        key = self._summary_key(chunk)
                        summary_text = self._summary_text(chunk.get("part"))
                        had_thinking = had_thinking or bool(summary_text)
                        if summary_text and key not in summary_delta_keys and on_thinking_delta and not native_enabled:
                            try:
                                on_thinking_delta(summary_text)
                            except Exception:
                                pass
                    elif ctype == "response.function_call_arguments.delta":
                        update_call(chunk, delta=str(chunk.get("delta") or ""))
                    elif ctype == "response.output_item.added":
                        item: dict[str, Any] = (
                            chunk["item"] if isinstance(chunk.get("item"), dict) else chunk
                        )
                        if item.get("type") == "function_call":
                            # The added event frequently carries the call name
                            # and call_id before argument deltas arrive.
                            item_with_event_ids = {**chunk, **item}
                            update_call(item_with_event_ids)
                    elif ctype == "response.function_call_arguments.done":
                        # This terminal arguments event has no output item in
                        # some Responses versions, but still bridges item_id to
                        # call_id and carries the complete JSON arguments.
                        update_call(chunk, final_arguments=True)
                    elif ctype == "response.output_item.done":
                        if native_enabled:
                            index = chunk.get("output_index")
                            if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index in native_done:
                                raise NativeCompactionProtocolError("Invalid native compaction stream")
                            native_done[index] = validate_native_items([chunk.get("item")])[0]
                        item: dict[str, Any] = (
                            chunk["item"] if isinstance(chunk.get("item"), dict) else chunk
                        )
                        if item.get("type") == "function_call":
                            # Deltas identify this item with item_id, while the
                            # terminal item commonly uses call_id.  Keep both
                            # aliases on the same normalized call.
                            item_with_event_ids = {**chunk, **item}
                            finalize_call(item_with_event_ids)
                    elif ctype == "response.completed":
                        response_obj = chunk.get("response") or {}
                        if native_enabled:
                            if not isinstance(response_obj, dict) or response_obj.get("status") != "completed":
                                raise NativeCompactionProtocolError("Native compaction did not complete")
                            native_output = validate_native_items(response_obj.get("output"))
                            if set(native_done) != set(range(len(native_output))) or any(
                                native_output[i] != item for i, item in native_done.items()
                            ):
                                raise NativeCompactionProtocolError("Inconsistent native compaction output")
                            final_text, _, _ = self._extract_output(response_obj)
                            if text_parts and "".join(text_parts) != final_text:
                                raise NativeCompactionProtocolError("Inconsistent native compaction text")
                            text_parts = [final_text] if final_text else []
                            finalized_calls.clear()
                            finalized_item_ids.clear()
                            finalized_call_ids.clear()
                            call_parts.clear()
                            item_keys.clear()
                            output_keys.clear()
                        if not isinstance(response_obj, dict):
                            response_obj = {}
                        u = response_obj.get("usage")
                        if isinstance(u, dict):
                            usage.update(u)
                        status = response_obj.get("status")
                        stop_reason = status if isinstance(status, str) else None
                        raw_last = response_obj or chunk
                        if stop_reason == "failed":
                            if native_enabled or safe_errors:
                                raise RuntimeError("chatgpt responses failed")
                            raise RuntimeError(f"chatgpt responses failed: {response_obj.get('error')}")
                        if stop_reason == "incomplete":
                            details = response_obj.get("incomplete_details")
                            if not isinstance(details, dict) or details.get("reason") != "max_output_tokens":
                                raise (RuntimeError("chatgpt responses incomplete") if native_enabled or safe_errors
                                       else self._incomplete_error(response_obj))
                            output_truncated = True
                            stop_reason = "max_output_tokens"
                        else:
                            ingest_completed_calls(response_obj)
                        break
                    elif ctype == "response.failed":
                        response_obj = chunk.get("response")
                        err = (
                            response_obj.get("error") if isinstance(response_obj, dict) else None
                        ) or chunk.get("error")
                        raise RuntimeError(f"chatgpt responses failed: {err}")
                    elif ctype == "response.incomplete":
                        response_obj = chunk.get("response") or chunk
                        if not isinstance(response_obj, dict):
                            raise (RuntimeError("chatgpt responses incomplete") if native_enabled or safe_errors
                                       else self._incomplete_error(response_obj))
                        details = response_obj.get("incomplete_details")
                        if not isinstance(details, dict) or details.get("reason") != "max_output_tokens":
                            raise (RuntimeError("chatgpt responses incomplete") if native_enabled or safe_errors
                                       else self._incomplete_error(response_obj))
                        u = response_obj.get("usage")
                        if isinstance(u, dict):
                            usage.update(u)
                        raw_last = response_obj
                        output_truncated = True
                        stop_reason = "max_output_tokens"
                        break

        if native_enabled:
            if native_output is None and not output_truncated:
                raise NativeCompactionProtocolError("Native compaction did not complete")
            raw_last = sanitize_native_raw(raw_last)

        # Never promote unfinished stream accumulators: a function call is
        # executable only after output_item.done or a completed-output fallback.
        if output_truncated and not text_parts:
            terminal_text, _, _ = self._extract_output(raw_last)
            if terminal_text:
                text_parts.append(terminal_text)
        native_calls = [] if output_truncated else finalized_calls
        if native_enabled and not output_truncated and on_delta and text_parts:
            try:
                on_delta("".join(text_parts))
            except Exception:
                pass
        return ChatResult(
            text="".join(text_parts), raw=raw_last, usage=usage,
            output_truncated=output_truncated, requested_max_tokens=max_tokens,
            stop_reason=stop_reason, had_thinking=had_thinking, native_tool_calls=native_calls or None,
            had_native_tool_call=bool(native_calls),
            native_output_items=native_output,
        )

    async def list_models(self, api_key: str, headers: dict[str, str] | None = None) -> list[str] | None:
        detailed = await self.list_models_detailed(api_key, headers)
        return [d["id"] for d in (detailed or [])]

    async def list_models_detailed(
        self, api_key: str, headers: dict[str, str] | None = None
    ) -> list[dict[str, Any]] | None:
        """Read the proprietary catalogue, including its optional context metadata."""
        url = f"{BASE_URL}/models?client_version={CLIENT_VERSION}"
        req_headers = self._headers(api_key, extra=headers)
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(url, headers=req_headers)
            if resp.is_error:
                body = ""
                try:
                    body = str(resp.json())
                except Exception:
                    body = resp.text[:1000]
                raise RuntimeError(f"chatgpt API error {resp.status_code}: {body}")
            data = resp.json()
        # HOTFIX-6: loud error on shape mismatch (silently returning [] hid
        # missing ChatGPT-Account-Id headers — the response lacked "models").
        if not isinstance(data, dict) or "models" not in data:
            raise RuntimeError(f"chatgpt models endpoint returned unexpected shape: {str(data)[:400]}")
        out: list[dict[str, Any]] = []
        for m in data.get("models", []):
            if not isinstance(m, dict):
                continue
            slug = m.get("slug")
            if isinstance(slug, str) and slug:
                # ``context_window`` is the active catalogue value.  Some
                # entries additionally advertise a larger maximum, which is
                # not the currently usable context and must not take priority.
                window = m.get("context_window")
                maximum = m.get("max_context_window")
                if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
                    window = None
                if isinstance(maximum, bool) or not isinstance(maximum, int) or maximum <= 0:
                    maximum = None
                out.append({"id": slug, "contextWindow": maximum, "maxContextWindow": maximum,
                            "defaultContextWindow": window, "defaultInputBudget": window})
        if not out:
            raise RuntimeError(
                "chatgpt models endpoint returned 0 models — server gates the "
                "list on client_version; try updating CLIENT_VERSION"
            )
        return out
