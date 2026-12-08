"""Restore recent elided tool output for a *summary* request only.

Compaction has two different views of the same history:

* the **planning view** decides what must be dropped, so it needs the smaller,
  elided projection (large markers still cost tokens);
* the **summary view** is what the model reads to write the checkpoint, so it
  must describe what actually happened.

Reusing the elided projection for both made model-generated checkpoints see
placeholders ("output elided") exactly where the freshest outcome was, while the
deterministic fallback saw nothing better. This module restores original content
only for the newest elided results, under a hard message and token budget, and
never mutates the caller's messages.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

DEFAULT_MAX_MESSAGES = 20
DEFAULT_MAX_TOKENS = 6000


def restore_recent_elisions(
    original: Sequence[Mapping[str, Any]],
    projected: Sequence[Mapping[str, Any]],
    *,
    estimate_tokens: Callable[[dict[str, Any]], int],
    max_messages: int = DEFAULT_MAX_MESSAGES,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> list[dict[str, Any]]:
    """Return a copy of *projected* with recent elisions replaced by originals.

    Both sequences must be aligned (same length and order); the pruning helpers
    replace entries in place, so index ``i`` in one is index ``i`` in the other.
    Pruning is always applied to a boundary that leaves the newest messages
    untouched, so walking from the end restores the most relevant results first.

    A message whose content is unchanged is kept as-is and costs nothing
    against the restoration budget. Everything beyond the budget stays elided:
    the summary is still bounded, just better informed.
    """
    if len(original) != len(projected):
        return [dict(message) for message in projected]
    if max_messages <= 0 or max_tokens <= 0:
        return [dict(message) for message in projected]

    restored: list[dict[str, Any]] | None = None
    used_messages = 0
    used_tokens = 0
    for index in range(len(projected) - 1, -1, -1):
        current = projected[index]
        source = original[index]
        current_content = current.get("content")
        source_content = source.get("content")
        if current_content == source_content:
            continue
        if used_messages >= max_messages:
            continue
        cost = max(0, estimate_tokens(dict(source)) - estimate_tokens(dict(current)))
        if cost and used_tokens + cost > max_tokens:
            continue
        if restored is None:
            restored = [dict(message) for message in projected]
        restored[index] = dict(source)
        used_messages += 1
        used_tokens += cost
    return restored if restored is not None else [dict(message) for message in projected]
