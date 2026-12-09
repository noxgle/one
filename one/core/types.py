# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from one.core.run_pricing import PriceSnapshot

ThinkingLevel = Literal["off", "on", "minimal", "low", "medium", "high", "xhigh"]


@dataclass
class ModelInfo:
    provider: str
    id: str
    reasoning: bool = True
    context_window: int | None = None
    base_url: str | None = None
    tool_parser: list[dict[str, Any]] | None = None
    input_image: bool = False  # True when the model explicitly supports image input
    # Limits are deliberately separate.  ``context_window`` remains the legacy
    # total-context field; it is never repurposed as an input budget.
    input_limit: int | None = None
    output_limit: int | None = None
    effective_input_budget: int | None = None
    max_context_window: int | None = None
    server_context_window: int | None = None
    metadata_source: str | None = None
    metadata_updated_at: int | None = None
    default_context_window: int | None = None
    default_input_budget: int | None = None
    # Per-field provenance keeps a catalogue refresh from erasing a user or
    # endpoint value when only some capacity fields came from the catalogue.
    manual_fields: frozenset[str] = field(default_factory=frozenset)
    catalog_fields: frozenset[str] = field(default_factory=frozenset)
    catalog_baseline: dict[str, int | None] = field(default_factory=dict)
    catalog_values: dict[str, int] = field(default_factory=dict)
    endpoint_fields: frozenset[str] = field(default_factory=frozenset)
    pricing: PriceSnapshot | None = None
    # Only populate from a verified serving hard cap, not advertised capability.
    server_output_limit: int | None = None
    # Generation sampling defaults belong to the model, not the provider: two
    # models behind one provider can need different values or support none.
    # ``None`` means "no forced value"; the provider/model decides.
    default_temperature: float | None = None
    default_top_p: float | None = None
    default_top_k: int | None = None
    # Declared capability names (``temperature``, ``top_p``, ``top_k``).
    # Empty means "not declared", which adapters treat as unsupported.
    supported_parameters: frozenset[str] = field(default_factory=frozenset)


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict[str, Any]


@dataclass
class ToolResult:
    tool_call_id: str
    content: list[dict[str, Any]]
    is_error: bool = False
    details: Any = None


@dataclass
class AgentMessage:
    role: str
    content: Any
    provider: str | None = None
    model: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    stop_reason: str | None = None
    timestamp: int | None = None
