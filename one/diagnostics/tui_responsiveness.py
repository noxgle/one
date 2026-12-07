"""Metadata-only, deterministic building blocks for the offline TUI profiler.

This module deliberately has no dependency on a session, provider transport, MCP
client, filesystem state, or environment configuration.  The executable harness
owns a temporary directory and uses these helpers to make its report testable.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import math
import random
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field


def percentile(values: Iterable[float], percent: int) -> float | None:
    """Return the nearest-rank percentile, or ``None`` for an empty sample."""
    samples = sorted(values)
    if not samples:
        return None
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return samples[max(0, math.ceil(len(samples) * percent / 100) - 1)]


@dataclass
class MetricSeries:
    """A numeric metric with summaries suitable for a machine-readable report."""

    values: list[float] = field(default_factory=list)

    def add(self, value_ms: float) -> None:
        self.values.append(float(value_ms))

    def summary(self) -> dict[str, float | int | None]:
        return {
            "count": len(self.values),
            "p95Ms": percentile(self.values, 95),
            "p99Ms": percentile(self.values, 99),
            "maxMs": max(self.values, default=None),
        }


@dataclass(frozen=True)
class QueueItem:
    """Queue accounting data only; payloads are intentionally never retained."""

    created_ns: int
    byte_count: int


class BoundedQueueCounters:
    """Queue age/byte/high-water counters without inspecting or logging payloads."""

    def __init__(self) -> None:
        self._items: deque[QueueItem] = deque()
        self.pending_bytes = 0
        self.high_water_items = 0
        self.high_water_bytes = 0
        self.max_age_ms = 0.0

    def enqueue(self, *, byte_count: int, now_ns: int | None = None) -> None:
        if byte_count < 0:
            raise ValueError("byte_count cannot be negative")
        self._items.append(QueueItem(now_ns if now_ns is not None else time.monotonic_ns(), byte_count))
        self.pending_bytes += byte_count
        self.high_water_items = max(self.high_water_items, len(self._items))
        self.high_water_bytes = max(self.high_water_bytes, self.pending_bytes)

    def drain_one(self, *, now_ns: int | None = None) -> float | None:
        if not self._items:
            return None
        item = self._items.popleft()
        self.pending_bytes -= item.byte_count
        age_ms = ((now_ns if now_ns is not None else time.monotonic_ns()) - item.created_ns) / 1_000_000
        self.max_age_ms = max(self.max_age_ms, age_ms)
        return age_ms

    def snapshot(self) -> dict[str, float | int]:
        oldest_age_ms = 0.0
        if self._items:
            oldest_age_ms = (time.monotonic_ns() - self._items[0].created_ns) / 1_000_000
        return {
            "pendingItems": len(self._items),
            "pendingBytes": self.pending_bytes,
            "highWaterItems": self.high_water_items,
            "highWaterBytes": self.high_water_bytes,
            "oldestAgeMs": oldest_age_ms,
            "maxDrainedAgeMs": self.max_age_ms,
        }


@dataclass(frozen=True)
class SyntheticWorkload:
    """Sizes and rates only; it deliberately has no prompt or tool-argument text."""

    durable_entries: int
    visible_entries: int
    delta_count: int
    delta_bytes: int
    child_count: int
    output_bytes: int
    argument_bytes: int
    thinking_bytes: int


def synthetic_workload(durable_entries: int, *, seed: int = 1) -> SyntheticWorkload:
    """Produce repeatable metadata-only workload dimensions for one history size."""
    if durable_entries < 1:
        raise ValueError("durable_entries must be positive")
    rng = random.Random(f"tui-responsiveness:{seed}:{durable_entries}")
    return SyntheticWorkload(
        durable_entries=durable_entries,
        visible_entries=500,
        delta_count=48,
        delta_bytes=512 + rng.randrange(128),
        child_count=3,
        output_bytes=64 * 1024,
        argument_bytes=32 * 1024,
        thinking_bytes=48 * 1024,
    )


def redact_metadata(value: object) -> object:
    """Reject accidental content-bearing report fields before JSON serialization."""
    sensitive = {
        "prompt",
        "prompts",
        "argument",
        "arguments",
        "args",
        "evidence",
        "credential",
        "credentials",
        "token",
        "tokens",
        "apikey",
        "authorization",
        "reason",
    }
    if isinstance(value, dict):
        return {
            key: "[redacted]"
            if key.lower().replace("-", "").replace("_", "") in sensitive
            else redact_metadata(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_metadata(item) for item in value]
    return value


def measure(series: MetricSeries, operation: Callable[[], object]) -> object:
    """Run the supplied operation and record elapsed monotonic milliseconds."""
    started = time.monotonic_ns()
    result = operation()
    series.add((time.monotonic_ns() - started) / 1_000_000)
    return result


class StreamingDiagnostics:
    """Lightweight, metadata-only counters for the TUI streaming pipeline.

    It records timings and counts only (never transcript text, prompts, tool
    arguments, or evidence payloads) so it is safe to expose in a debug or
    diagnostics view.  All methods are cheap and allocation-light; they are
    intended to be called from the UI loop.
    """

    def __init__(self, *, slow_render_ms: float = 50.0, queue_warn_items: int = 128) -> None:
        self.slow_render_ms = slow_render_ms
        self.queue_warn_items = queue_warn_items
        self.first_token_ns: int | None = None
        self.last_token_ns: int | None = None
        self.token_count = 0
        self.inter_token = MetricSeries()
        self.event_receive = MetricSeries()
        self.render_update = MetricSeries()
        self.render_frame = MetricSeries()
        self.queue_depth = MetricSeries()
        self.coalesced_updates = 0
        self.skipped_updates = 0
        self.logical_lines = 0
        self.physical_rows = 0
        self.active_components = 0
        self.cache_size = 0
        # Transcript reflow health.  These are counts only: a reflow failure
        # resets widget geometry and heals on the next render, so the counters
        # are the only observable signal that the self-heal path ran.
        self.reflow_failures = 0
        self.stale_lines = 0
        self.geometry_mismatches = 0
        self.warnings: list[str] = []

    def _warn(self, message: str) -> None:
        # Keep the warning list bounded; repeated warnings collapse to one.
        if message not in self.warnings and len(self.warnings) < 32:
            self.warnings.append(message)

    def note_token(self, *, now_ns: int | None = None) -> None:
        now = now_ns if now_ns is not None else time.monotonic_ns()
        if self.first_token_ns is None:
            self.first_token_ns = now
        if self.last_token_ns is not None:
            self.inter_token.add((now - self.last_token_ns) / 1_000_000)
        self.last_token_ns = now
        self.token_count += 1

    def note_event_receive(self, elapsed_ms: float) -> None:
        self.event_receive.add(elapsed_ms)

    def note_render_update(self, elapsed_ms: float) -> None:
        self.render_update.add(elapsed_ms)
        if elapsed_ms > self.slow_render_ms:
            self._warn(f"slow transcript update: {elapsed_ms:.1f} ms")

    def note_render_frame(self, elapsed_ms: float) -> None:
        self.render_frame.add(elapsed_ms)
        if elapsed_ms > self.slow_render_ms:
            self._warn(f"slow full frame: {elapsed_ms:.1f} ms")

    def note_queue_depth(self, depth: int) -> None:
        self.queue_depth.add(float(depth))
        if depth > self.queue_warn_items:
            self._warn(f"event queue overload: {depth} pending")

    def note_coalesced(self, count: int = 1) -> None:
        self.coalesced_updates += count

    def note_skipped(self, count: int = 1) -> None:
        self.skipped_updates += count

    def note_window(self, *, logical_lines: int, physical_rows: int, active_components: int, cache_size: int) -> None:
        self.logical_lines = logical_lines
        self.physical_rows = physical_rows
        self.active_components = active_components
        self.cache_size = cache_size

    def note_reflow_failure(self, count: int = 1) -> None:
        self.reflow_failures += count
        self._warn("transcript reflow self-healed; layout resynced on next frame")

    def note_stale_snapshot(self) -> None:
        self.stale_lines += 1
        self._warn("transcript snapshot was shorter than the rendered line IDs")

    def note_geometry_mismatch(self) -> None:
        self.geometry_mismatches += 1
        self._warn("transcript height/offset mismatch detected")

    def ttft_ms(self) -> float | None:
        if self.first_token_ns is None:
            return None
        return (self.first_token_ns - self._start_ns) / 1_000_000 if getattr(self, "_start_ns", None) else None

    def start(self, *, now_ns: int | None = None) -> None:
        self._start_ns = now_ns if now_ns is not None else time.monotonic_ns()

    def snapshot(self) -> dict[str, object]:
        return {
            "ttftMs": self.ttft_ms(),
            "tokenCount": self.token_count,
            "interToken": self.inter_token.summary(),
            "eventReceive": self.event_receive.summary(),
            "renderUpdate": self.render_update.summary(),
            "renderFrame": self.render_frame.summary(),
            "queueDepth": self.queue_depth.summary(),
            "coalescedUpdates": self.coalesced_updates,
            "skippedUpdates": self.skipped_updates,
            "logicalLines": self.logical_lines,
            "physicalRows": self.physical_rows,
            "activeComponents": self.active_components,
            "cacheSize": self.cache_size,
            "reflowFailures": self.reflow_failures,
            "staleLines": self.stale_lines,
            "geometryMismatches": self.geometry_mismatches,
            "warnings": list(self.warnings),
        }
