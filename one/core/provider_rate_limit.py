"""T106: shared per-provider/model rate-limit cooldown for subagent tasks.

Pure runtime coordination (no network): when a child attempt fails with a
transient provider error that carries rate-limit evidence (HTTP 429, "rate
limit", "too many requests"), the cooldown is recorded for that provider/model
so every graph and task in the session stops retrying it until the cooldown
expires.  A ``Retry-After`` value or an inline "retry after Ns" is honoured.
Permanent provider errors are never recorded here.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import re
import time
from typing import Any

DEFAULT_COOLDOWN_SEC = 30.0
MAX_COOLDOWN_SEC = 300.0

_RATE_LIMIT_RE = re.compile(
    r"(?:\b429\b|rate[\s_-]?limit|too many requests|free-models-per-m)", re.IGNORECASE,
)
_RETRY_AFTER_RE = re.compile(
    r"retry[\s_-]?after\s*[:=]?\s*(\d+(?:\.\d+)?)|retry in\s+(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds)?",
    re.IGNORECASE,
)


def rate_limit_hit(text: str) -> bool:
    """True when provider error text carries rate-limit evidence."""
    return isinstance(text, str) and bool(_RATE_LIMIT_RE.search(text))


def parse_retry_after(text: str) -> float | None:
    """Extract a retry delay in seconds from provider error text, if present."""
    if not isinstance(text, str):
        return None
    match = _RETRY_AFTER_RE.search(text)
    if match is None:
        return None
    seconds = float(match.group(1) or match.group(2) or 0)
    unit = (match.group(3) or "s").lower()
    if unit == "ms":
        seconds /= 1000.0
    if seconds <= 0:
        return None
    return min(seconds, MAX_COOLDOWN_SEC)


class ProviderRateLimiter:
    """Session-scoped cooldown ledger keyed by (provider, model)."""

    def __init__(self, clock: Any = time.time) -> None:
        self._clock = clock
        self._until: dict[tuple[str, str], float] = {}

    def note_rate_limit(
        self,
        provider: str,
        model: str,
        *,
        retry_after: float | None = None,
        now: float | None = None,
    ) -> float:
        """Record a rate-limit cooldown; returns the resulting deadline."""
        current = self._clock() if now is None else float(now)
        delay = float(retry_after) if retry_after and retry_after > 0 else DEFAULT_COOLDOWN_SEC
        delay = min(delay, MAX_COOLDOWN_SEC)
        deadline = current + delay
        key = (str(provider or "unknown"), str(model or "unknown"))
        self._until[key] = max(self._until.get(key, 0.0), deadline)
        return self._until[key]

    def cooldown_remaining(
        self, provider: str, model: str, *, now: float | None = None,
    ) -> float:
        current = self._clock() if now is None else float(now)
        deadline = self._until.get((str(provider or "unknown"), str(model or "unknown")), 0.0)
        return max(0.0, deadline - current)

    def clear(self, provider: str | None = None, model: str | None = None) -> None:
        if provider is None and model is None:
            self._until.clear()
            return
        self._until.pop((str(provider), str(model)), None)


def provider_rate_limiter(session: Any) -> ProviderRateLimiter:
    """Return the session-wide rate limiter (lazily created)."""
    existing = getattr(session, "_provider_rate_limiter", None)
    if isinstance(existing, ProviderRateLimiter):
        return existing
    limiter = ProviderRateLimiter()
    try:
        session._provider_rate_limiter = limiter  # noqa: SLF001
    except (AttributeError, TypeError):
        pass
    return limiter
