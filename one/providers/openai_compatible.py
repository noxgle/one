# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from one.core.attachments import AttachmentStorageError

from .base import ChatResult, ProviderAdapter, native_tool_replay_pairs

# 120 s is the direct-call/default finite transport watchdog. AgentSession
# overrides it with a longer value for managed streams so its meaningful-token
# idle timeout remains authoritative.
_IDLE_SSE_TIMEOUT = 120
# Non-streaming requests (notably compaction, which can legitimately take
# minutes at low tokens/sec) use their own longer wall-clock timeout so a slow
# summary is not killed by the short streaming idle default.
NONSTREAM_TIMEOUT_SEC = 600

# After the chunk carrying `finish_reason`, Chat Completions servers may still
# send a terminal usage-only chunk.  This short window waits for it without
# letting a server that never sends `[DONE]` hold the stream open indefinitely.
_TERMINAL_CHUNK_GRACE_SEC = 5.0

# Chat Completions reasoning effort supports minimal through high.  ``xhigh``
# has no equivalent there, so it deliberately uses the strongest supported
# effort rather than silently collapsing every non-high selection to medium.
_REASONING_EFFORT_BY_LEVEL = {
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "high",
}


def _is_gpt_62(model: str) -> bool:
    """True for GPT-6.2 family slugs (e.g. gpt-6.2-sol, gpt-6.2-astra)."""
    return isinstance(model, str) and model.startswith("gpt-6.2")


class ProviderHTTPError(RuntimeError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class MissingBlobError(AttachmentStorageError):
    """Raised when a required image blob is missing or corrupt before HTTP."""


class OpenAICompatibleAdapter(ProviderAdapter):
    def __init__(
        self,
        name: str,
        base_url: str,
        endpoint: str = "/v1/chat/completions",
        *,
        supports_reasoning_effort: bool = True,
        default_temperature: float | None = 0.1,
        reasoning_mode: str = "openai",
        supports_native_tools: bool = False,
        supports_top_k: bool = False,
    ) -> None:
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.endpoint = endpoint
        self.supports_reasoning_effort = supports_reasoning_effort
        self.default_temperature = default_temperature
        # OpenRouter uses the OpenAI wire format for chat, but its reasoning
        # control and trace fields are provider-specific.  Keep this opt-in so
        # local llama.cpp and every other compatible endpoint retain behavior.
        self.reasoning_mode = reasoning_mode
        # OpenAI-compatible does not imply tool-compatible.  Local/custom
        # endpoints retain JSON-in-text unless explicitly opted in.
        self.supports_native_tools = supports_native_tools
        # ``top_k`` is not part of the OpenAI Chat Completions contract.  Only
        # endpoints that document it (llama.cpp, Ollama, Strata, OpenRouter
        # upstreams) opt in; everything else must not receive the field.
        self.supports_top_k = supports_top_k
        endpoint_url = urlsplit(self.base_url)
        self.supports_cache_aware_compaction = supports_native_tools and endpoint_url.scheme == "https" and (
            (name == "openai" and endpoint_url.netloc == "api.openai.com" and endpoint_url.path in ("", "/v1"))
            or (name == "azure-openai" and bool(endpoint_url.hostname)
                and endpoint_url.hostname.endswith(".openai.azure.com") and endpoint_url.netloc == endpoint_url.hostname)
        )

    def _build_image_part(self, image_ref: dict[str, Any], storage_dir: str) -> dict[str, Any]:
        """Build an ``image_url`` part from an image reference.

        *storage_dir* is resolved from the session context — never from the
        image_ref itself so that the persisted JSONL contains no internal paths.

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
        return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}

    def _read_blob(self, storage_dir: str, blob_hash: str) -> bytes | None:
        """Read a blob from the local store (inline import to avoid circular deps)."""
        try:
            from one.core.attachments import read_blob_bytes
            return read_blob_bytes(storage_dir, blob_hash)
        except Exception:
            return None

    def _resolve_message_content(
        self, role: str, content: Any, images: list[dict[str, Any]] | None,
        storage_dir: str,
    ) -> list[dict[str, Any]] | str:
        """Expand message content with inline image parts for OpenAI format.

        Note: _build_image_part now raises ``MissingBlobError`` on failure,
        so this method propagates that exception when blobs are corrupt.
        """
        if role != "user":
            return content

        if images:
            parts: list[dict[str, Any]] = []
            # Text content (may be a string or list of text parts)
            if isinstance(content, str) and content.strip():
                parts.append({"type": "text", "text": content.strip()})
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        parts.append(part)
            # Add image parts (may raise MissingBlobError)
            for img in images:
                part = self._build_image_part(img, storage_dir)
                parts.append(part)
            return parts if parts else content

        return content

    def _build_payload(self, model: str, messages: list[dict[str, Any]], thinking_level: str,
                       images: list[dict[str, Any]] | None = None, storage_dir: str = "", temperature: float | None = None, tools: list[dict[str, Any]] | None = None, *, disable_tool_calls: bool = False,
                       top_p: float | None = None, top_k: int | None = None,
                       runtime_context: str | None = None) -> dict[str, Any]:
        # Validate all image blobs are present BEFORE building payload / making HTTP.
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
        if self.supports_native_tools:
            messages = self._serialize_native_replay_messages(messages)
        # Attach images to the last user message (current turn), so tool-loaded
        # images follow the tool result instead of rewriting the first prompt.
        if images:
            last_user = -1
            for i, m in enumerate(messages):
                if m.get("role", "") == "user":
                    last_user = i
            expanded: list[dict[str, Any]] = []
            for i, m in enumerate(messages):
                role = m.get("role", "")
                content = m.get("content", "")
                if role == "user" and i == last_user:
                    content = self._resolve_message_content(role, content, images, storage_dir)
                expanded.append({"role": role, "content": content})
            messages = expanded

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        # GPT-6.2+ rejects temperature/top_p; leave them out for that family.
        if not _is_gpt_62(model):
            if temperature is not None:
                payload["temperature"] = temperature
            elif self.default_temperature is not None:
                payload["temperature"] = self.default_temperature
            if top_p is not None:
                payload["top_p"] = top_p
            if top_k is not None and self.supports_top_k:
                payload["top_k"] = top_k
        if self.reasoning_mode == "openrouter":
            effort = _REASONING_EFFORT_BY_LEVEL.get(thinking_level)
            if effort:
                payload["reasoning"] = {"effort": effort}
        elif self.supports_reasoning_effort:
            effort = _REASONING_EFFORT_BY_LEVEL.get(thinking_level)
            if effort:
                payload["reasoning_effort"] = effort
        # Native tools are opt-in: local/legacy endpoints retain the proven
        # JSON-in-text contract even though they share this adapter.
        if tools and self.supports_native_tools:
            payload["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""), "parameters": t["parameters"]}} for t in tools]
        if disable_tool_calls and tools and self.supports_native_tools:
            payload["tool_choice"] = "none"
        runtime_message = self._runtime_context_message(runtime_context)
        if runtime_message is not None:
            # Volatile plan/date state belongs after the whole reusable prefix -
            # system message, tool definitions and history - so a plan transition
            # cannot invalidate the provider-side cache (issue #112).  Images were
            # attached to the real last user turn above, so this stays last.
            payload["messages"] = [*payload["messages"], runtime_message]
        return payload

    @staticmethod
    def _runtime_context_message(runtime_context: str | None) -> dict[str, Any] | None:
        """The trailing conversation turn that carries this request's volatile state.

        A ``user`` turn is used deliberately: every Chat Completions server accepts it
        at the end of the message list, while a second ``system`` message after the
        history is rejected by some compatible endpoints.  The block is wrapped in its
        own ``<system-reminder>`` marker, and the system prompt states that such a
        block outside the untrusted tool-output boundary keeps system authority.
        """
        text = (runtime_context or "").strip()
        if not text:
            return None
        return {"role": "user", "content": text}

    @staticmethod
    def _serialize_native_replay_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Translate only complete durable pairs to Chat Completions items."""
        paired_calls, paired_outputs = native_tool_replay_pairs(messages)
        serialized: list[dict[str, Any]] = []
        for message_index, message in enumerate(messages):
            content = message.get("content", "")
            if message_index in paired_outputs:
                call_index = paired_outputs[message_index][1]
                call = messages[paired_outputs[message_index][0]]["_nativeToolCalls"][call_index]
                serialized.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": str(content),
                })
                continue
            role = message.get("role", "user")
            if role == "assistant" and isinstance(message.get("_nativeToolCalls"), list):
                tool_calls = []
                for call_index, call in enumerate(message["_nativeToolCalls"]):
                    if (message_index, call_index) not in paired_calls:
                        continue
                    tool_calls.append({
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                        },
                    })
                if tool_calls:
                    item: dict[str, Any] = {"role": "assistant", "tool_calls": tool_calls}
                    # Chat Completions accepts text alongside tool calls.
                    item["content"] = content if content else None
                    serialized.append(item)
                    continue
                if not content:
                    # Do not send a dangling empty assistant tool-call turn as
                    # an ordinary message; it is invalid for some providers.
                    continue
            serialized.append({"role": role, "content": content})
        return serialized

    def with_base_url(self, base_url: str) -> OpenAICompatibleAdapter:
        return OpenAICompatibleAdapter(
            self.name,
            base_url,
            endpoint=self.endpoint,
            supports_reasoning_effort=self.supports_reasoning_effort,
            default_temperature=self.default_temperature,
            reasoning_mode=self.reasoning_mode,
            supports_native_tools=self.supports_native_tools,
            supports_top_k=self.supports_top_k,
        )

    def _build_headers(self, api_key: str, headers: dict[str, str] | None = None) -> dict[str, str]:
        req_headers = {
            "Content-Type": "application/json",
        }
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        if headers:
            req_headers.update(headers)
        return req_headers

    def _models_url(self) -> str:
        """OpenAI-compatible models endpoint.

        Bases that already include ``/v1`` (e.g. Ollama local
        ``http://localhost:11434/v1``) append ``/models``; bases without it
        (e.g. OpenRouter ``https://openrouter.ai/api``) use ``/v1/models``.
        """
        base = self.base_url
        if base.endswith("/v1"):
            return f"{base}/models"
        return f"{base}/v1/models"

    def _stream_options(self) -> dict[str, Any]:
        """Optional streaming usage report for this provider.

        Returning an empty dict keeps the established wire format for
        compatible servers that can reject unknown fields.  Subclasses whose
        documented API emits a final usage-only SSE chunk override this.

        OpenRouter is deliberately not on this list: its current documentation marks
        ``stream_options.include_usage`` deprecated with no effect and states that full
        usage is always included, so the counters it sends are captured instead of
        requested (see the terminal-chunk grace window in the stream loop).
        """
        if self.name in {"openai", "azure-openai"}:
            return {"include_usage": True}
        return {}

    async def _fetch_models_payload(self, api_key: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
        req_headers = self._build_headers(api_key, headers)
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
            resp = await client.get(self._models_url(), headers=req_headers)
            if resp.is_error:
                body = ""
                try:
                    parsed = resp.json()
                    body = str(parsed.get("error") or parsed)
                except Exception:
                    body = resp.text[:1000]
                raise ProviderHTTPError(f"{self.name} API error {resp.status_code}: {body}", resp.status_code)
            return resp.json()

    async def list_models(self, api_key: str, headers: dict[str, str] | None = None) -> list[str] | None:
        data = await self._fetch_models_payload(api_key, headers)
        return [m.get("id") for m in data.get("data", []) if m.get("id")]

    async def list_models_detailed(self, api_key: str, headers: dict[str, str] | None = None) -> list[dict[str, Any]] | None:
        """Map entries to {"id", "contextWindow"}; OpenRouter exposes context_length."""
        data = await self._fetch_models_payload(api_key, headers)
        out: list[dict[str, Any]] = []
        for m in data.get("data", []):
            mid = m.get("id")
            if not mid:
                continue
            ctx = m.get("context_length")
            output = m.get("max_completion_tokens") or m.get("top_provider", {}).get("max_completion_tokens") if isinstance(m.get("top_provider"), dict) else m.get("max_completion_tokens")
            out.append({"id": mid, "contextWindow": ctx if isinstance(ctx, int) and not isinstance(ctx, bool) and ctx > 0 else None,
                        "outputLimit": output if isinstance(output, int) and not isinstance(output, bool) and output > 0 else None})
        return out

    async def get_context_window(
        self, api_key: str, model: str, headers: dict[str, str] | None = None,
    ) -> int | None:
        """Return Ollama's model context length via its ``/api/show`` route.

        Ollama's ``model_info`` describes a model training capability, not the
        configured server ``num_ctx``; it is only used when no better value is
        available.  llama.cpp's slot context is handled by ``LlamaCppAdapter``.
        """
        if self.name != "ollama" or not isinstance(model, str) or not model:
            return None
        root = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                response = await client.post(f"{root}/api/show", json={"name": model})
                if response.is_error:
                    return None
                info = response.json().get("model_info", {})
            values = [value for key, value in info.items() if isinstance(key, str) and key.endswith(".context_length")]
            return next((value for value in values if isinstance(value, int) and not isinstance(value, bool) and value > 0), None)
        except Exception:
            return None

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
        temperature: float | None = None,
        stream_transport_timeout: float | None = None,
        tools: list[dict[str, Any]] | None = None,
        top_p: float | None = None,
        top_k: int | None = None,
        *,
        disable_tool_calls: bool = False,
        runtime_context: str | None = None,
    ) -> ChatResult:
        payload = self._build_payload(model, messages, thinking_level, images=images, storage_dir=storage_dir, temperature=temperature, tools=tools, disable_tool_calls=disable_tool_calls, top_p=top_p, top_k=top_k, runtime_context=runtime_context)
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        use_stream = callable(on_delta)
        if use_stream:
            payload["stream"] = True
            # OpenAI and current llama.cpp servers emit a final usage-only SSE
            # chunk when requested. Other compatible servers can reject unknown
            # fields, so preserve their established wire format.
            stream_options = self._stream_options()
            if stream_options:
                payload["stream_options"] = stream_options
        transport_timeout = stream_transport_timeout or _IDLE_SSE_TIMEOUT
        req_headers = self._build_headers(api_key, headers)
        if not use_stream:
            async with httpx.AsyncClient(timeout=NONSTREAM_TIMEOUT_SEC, follow_redirects=True) as client:
                resp = await client.post(f"{self.base_url}{self.endpoint}", json=payload, headers=req_headers)
                if resp.is_error:
                    body = ""
                    try:
                        parsed = resp.json()
                        body = str(parsed.get("error") or parsed)
                    except Exception:
                        body = resp.text[:1000]
                    raise ProviderHTTPError(f"{self.name} API error {resp.status_code}: {body}", resp.status_code)
                data = resp.json()

            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message", {})
            content = msg.get("content") or ""
            # Reasoning is never parseable assistant content.  Non-streaming
            # callers can still surface it through the thinking callback.
            thinking = msg.get("reasoning_content") or ""
            if not thinking and self.reasoning_mode == "openrouter":
                # OpenRouter normalizes Chat Completions reasoning to the
                # ``reasoning`` message field; upstreams may still send
                # ``reasoning_content``.
                thinking = msg.get("reasoning") or ""
            if thinking:
                try:
                    if on_thinking_delta:
                        on_thinking_delta(str(thinking))
                except Exception:
                    pass
            text = content
            usage = data.get("usage") or {}
            stop = choice.get("finish_reason")
            native_calls = self._parse_native_calls(msg)
            return ChatResult(
                text=text,
                raw=data,
                usage=usage,
                stop_reason=stop,
                had_thinking=bool(str(thinking).strip()),
                had_native_tool_call=bool(native_calls), native_tool_calls=native_calls or None,
            )

        text_parts: list[str] = []
        usage: dict[str, Any] = {}
        stop_reason: str | None = None
        raw_last: dict[str, Any] = {}
        had_thinking = False
        had_native_tool_call = False
        calls_by_index: dict[int, dict[str, Any]] = {}

        async with httpx.AsyncClient(timeout=httpx.Timeout(transport_timeout, connect=30, write=30), follow_redirects=True) as client:
            async with client.stream("POST", f"{self.base_url}{self.endpoint}", json=payload, headers=req_headers) as resp:
                if resp.is_error:
                    body = (await resp.aread()).decode("utf-8", errors="ignore")[:1000]
                    raise ProviderHTTPError(f"{self.name} API error {resp.status_code}: {body}", resp.status_code)

                aiter = resp.aiter_lines()
                while True:
                    try:
                        line = await asyncio.wait_for(
                            aiter.__anext__(),
                            timeout=_TERMINAL_CHUNK_GRACE_SEC if stop_reason else transport_timeout,
                        )
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        if stop_reason:
                            # The completion is already known; the short window only
                            # looked for a terminal usage chunk.
                            break
                        raise RuntimeError(
                            f"SSE stream idle for {transport_timeout:.0f}s — "
                            "the request did not resolve within the idle timeout"
                        )
                    if not line:
                        continue
                    if not line.startswith("data:"):
                        continue
                    data_str = line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data_str)
                    except Exception:
                        continue
                    stream_error = chunk.get("error")
                    if isinstance(stream_error, dict) and stream_error:
                        # Chat Completions reports mid-stream failures in a
                        # normal SSE chunk with a top-level error object.  Never
                        # turn that into an empty successful answer.
                        code = stream_error.get("code")
                        status = code if isinstance(code, int) and not isinstance(code, bool) else 502
                        message = str(stream_error.get("message") or stream_error)
                        raise ProviderHTTPError(f"{self.name} API error {status}: {message}", status)
                    terminal_usage = chunk.get("usage")
                    if isinstance(terminal_usage, dict):
                        usage = terminal_usage
                        if not (chunk.get("choices") or []):
                            # A usage-only terminal chunk supplements the completion.  It
                            # must not replace the final completion chunk, which carries
                            # the `timings` block some builds use for the usage fallback.
                            continue
                    raw_last = chunk
                    choice = (chunk.get("choices") or [{}])[0]
                    delta = choice.get("delta") or {}
                    had_native_tool_call = had_native_tool_call or bool(
                        delta.get("tool_calls") or delta.get("toolCalls") or delta.get("function_call")
                    )
                    for call_delta in delta.get("tool_calls") or delta.get("toolCalls") or []:
                        if not isinstance(call_delta, dict):
                            continue
                        index = int(call_delta.get("index", 0))
                        call = calls_by_index.setdefault(index, {"id": str(call_delta.get("id") or ""), "name": "", "arguments": ""})
                        if call_delta.get("id"):
                            call["id"] = str(call_delta["id"])
                        fn = call_delta.get("function") or {}
                        if isinstance(fn, dict):
                            call["name"] = str(fn.get("name") or call["name"])
                            fragment = str(fn.get("arguments") or "")
                            if fragment:
                                call["arguments"] += fragment
                                try:
                                    if on_tool_call_delta:
                                        on_tool_call_delta(call["name"], fragment)
                                except Exception:
                                    pass
                    piece = delta.get("content")
                    if piece:
                        text_parts.append(str(piece))
                        try:
                            on_delta(str(piece))
                        except Exception:
                            pass
                    if self.reasoning_mode == "openrouter":
                        # Prefer delta fields, then top-level fallbacks used by
                        # different OpenRouter upstream providers.
                        piece_reasoning = (
                            delta.get("reasoning")
                            or delta.get("reasoning_content")
                            or chunk.get("reasoning")
                            or chunk.get("reasoning_content")
                        )
                    else:
                        piece_reasoning = delta.get("reasoning_content")
                    if piece_reasoning:
                        reasoning_str = str(piece_reasoning)
                        had_thinking = had_thinking or bool(reasoning_str.strip())
                        # Forward raw reasoning_content exactly as-is (no synthetic spacing).
                        try:
                            if on_thinking_delta:
                                on_thinking_delta(reasoning_str)
                            elif on_delta:
                                on_delta(reasoning_str)
                        except Exception:
                            pass
                    if choice.get("finish_reason"):
                        stop_reason = choice.get("finish_reason")
                        # Keep reading: OpenAI and OpenRouter report the streamed usage
                        # counters in a terminal chunk that arrives after this one.
                        continue

        if stop_reason == "error":
            raise ProviderHTTPError(f"{self.name} API error 502: stream ended with finish_reason 'error'", 502)

        full_text = "".join(text_parts)
        native_calls = []
        for call in calls_by_index.values():
            try:
                call["arguments"] = json.loads(call["arguments"])
            except json.JSONDecodeError:
                pass
            native_calls.append(call)
        return ChatResult(
            text=full_text,
            raw=raw_last,
            usage=usage,
            stop_reason=stop_reason,
            had_thinking=had_thinking,
            had_native_tool_call=had_native_tool_call or bool(native_calls), native_tool_calls=native_calls or None,
        )

    @staticmethod
    def _parse_native_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
        raw_calls = message.get("tool_calls") or message.get("toolCalls") or []
        if isinstance(message.get("function_call"), dict):
            raw_calls = [message["function_call"]]
        calls = []
        for raw in raw_calls:
            if not isinstance(raw, dict):
                continue
            fn = raw.get("function") if isinstance(raw.get("function"), dict) else raw
            arguments = fn.get("arguments", "")
            try:
                arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
            except json.JSONDecodeError:
                pass
            calls.append({"id": str(raw.get("id") or ""), "name": str(fn.get("name") or ""), "arguments": arguments})
        return calls
