"""Native adapter for the self-hosted Strata inference server.

Strata (``strata launch``) is a llama.cpp-derived server that exposes the
OpenAI Chat Completions endpoint plus the llama-server operational routes
(``/props``, ``/slots``, ``/health``), so this adapter reuses
:class:`LlamaCppAdapter` — its HTTP/SSE transport, tool serialization,
``chat_template_kwargs`` reasoning control, response normalization, and
``timings``-based usage fallback — and overrides only where Strata differs:

- ``count_request_tokens`` returns ``None`` without issuing HTTP: Strata does
  not document ``/apply-template``/``/tokenize``, so the inherited path would
  spend two doomed requests (5 s timeout each) on every turn.
- ``get_context_window`` keeps the inherited ``/props`` → ``/slots`` →
  ``/v1/models`` chain and additionally accepts Strata's catalogue fields
  (``max_model_len``, ``context_length``, ``max_context_length``).
- ``with_base_url`` returns a ``StrataAdapter``.

The API key is optional: without one the server answers plain HTTP, and when a
key is configured it is sent as ``Authorization: Bearer`` by the shared
transport.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any

import httpx

from .llama_cpp import LlamaCppAdapter

DEFAULT_STRATA_BASE_URL = "http://127.0.0.1:8080"

# Provider key.  LlamaCppAdapter hard-codes ``"llama.cpp"`` in its super()
# call, so the subclass rebinds ``self.name``: the provider key, error prefixes,
# and endpoint selection all follow it.
STRATA_PROVIDER_NAME = "strata"

# Strata's /v1/models catalogue fields, ordered from the strongest serving
# constraint to the loosest advertised capability.
_STRATA_CONTEXT_FIELDS = ("max_model_len", "context_length", "max_context_length")


class StrataAdapter(LlamaCppAdapter):
    """OpenAI-compatible adapter for a local Strata server."""

    def __init__(
        self,
        base_url: str = DEFAULT_STRATA_BASE_URL,
        *,
        supports_reasoning_effort: bool = False,
        default_temperature: float | None = None,
    ) -> None:
        # Accept the OpenAI-style ``.../v1`` base users copy from the docs or
        # pass to ``--strata-url`` without doubling the prefix: the inherited
        # endpoint is ``/v1/chat/completions`` and ``_models_url`` already adds
        # ``/v1`` itself, so ``http://host/v1`` would otherwise post to
        # ``/v1/v1/chat/completions``.  The root also keeps ``/props`` and
        # ``/slots`` reachable, which live at the server root.
        trimmed = base_url.rstrip("/")
        if trimmed.endswith("/v1"):
            base_url = trimmed[:-3]
        super().__init__(
            base_url,
            supports_reasoning_effort=supports_reasoning_effort,
            default_temperature=default_temperature,
        )
        self.name = STRATA_PROVIDER_NAME

    def with_base_url(self, base_url: str) -> StrataAdapter:
        return StrataAdapter(
            base_url,
            supports_reasoning_effort=self.supports_reasoning_effort,
            default_temperature=self.default_temperature,
        )

    def _stream_options(self) -> dict[str, Any]:
        # Strata documents a final usage-only SSE chunk, which is what keeps
        # session token calibration and output telemetry populated.
        return {"include_usage": True}

    async def count_request_tokens(self, *args: Any, **kwargs: Any) -> None:
        """No native token count: Strata serves neither /apply-template nor /tokenize."""
        return None

    async def get_context_window(
        self,
        api_key: str,
        model: str,
        headers: dict[str, str] | None = None,
    ) -> int | None:
        """Server context from the llama-server routes, then Strata's catalogue.

        A missing, malformed, or unreachable endpoint yields ``None`` so any
        configured ``contextWindow`` stays in charge.
        """
        if not isinstance(model, str) or not model:
            return None
        window = await super().get_context_window(api_key, model, headers)
        if window is not None:
            return window
        return await self._context_from_catalogue(api_key, model, headers)

    async def _context_from_catalogue(
        self,
        api_key: str,
        model: str,
        headers: dict[str, str] | None = None,
    ) -> int | None:
        req_headers = self._build_headers(api_key, headers)
        try:
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                response = await client.get(self._models_url(), headers=req_headers)
                if response.is_error:
                    return None
                entries = response.json().get("data") or []
        except Exception:
            return None
        if not isinstance(entries, list):
            return None
        candidates: list[int] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if model and entry.get("id") != model:
                continue
            for key in _STRATA_CONTEXT_FIELDS:
                candidates.append(_positive_int(entry.get(key)))
        return next((value for value in candidates if value is not None), None)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None
