"""Plan a contiguous, replay-safe tail without modifying session messages.

The caller must reserve space for the prompt, output and summary before passing
available_tokens. AgentSession restores active plans from durable plan messages
and keeps the active plan separately; do not duplicate it in the retained tail.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from one.providers.base import native_tool_replay_pairs


@dataclass(frozen=True)
class RetentionPlan:
    """A suffix boundary and its estimated cost, or an explicit failure reason."""

    keep_start: int
    tokens_kept: int
    reason: Literal["ok", "no_safe_reduction", "oversized_exchange", "split_exchange"]


def native_replay_keep_start(messages: list[dict[str, Any]], keep_start: int) -> int:
    """Do not compact away one half of a persisted Responses call pair."""
    pairs, _ = native_tool_replay_pairs(messages)
    for (call_index, _), output_index in pairs.items():
        if call_index < keep_start <= output_index:
            keep_start = call_index
    return keep_start


def _step_boundaries(messages: list[dict[str, Any]], latest: int) -> list[int]:
    """Return safe internal boundaries of an agentic exchange.

    A single user message can span an entire tool loop, so the "last exchange"
    is not necessarily indivisible. A boundary is only offered where the kept
    tail starts with an assistant message that follows a tool result: that keeps
    every tool call paired with its result and never starts the tail with an
    orphaned ``toolResult``.
    """
    boundaries: list[int] = []
    for index in range(latest + 1, len(messages)):
        if messages[index].get("role") != "assistant":
            continue
        if index == 0 or messages[index - 1].get("role") != "toolResult":
            continue
        boundaries.append(index)
    return boundaries


def plan_retention(
    messages: list[dict[str, Any]],
    estimate_tokens: Callable[[dict[str, Any]], int],
    recent_tokens: int,
    min_kept_messages: int,
    available_tokens: int,
) -> RetentionPlan:
    """Choose a safe suffix, prioritizing the latest exchange and message floor.

    A user boundary may expand the target by up to 15%, provided the resulting
    suffix fits available_tokens. When the latest exchange alone exceeds the
    budget, an internal tool-step boundary is used instead of refusing to
    compact; the message floor adapts downward to the effective budget. Failures
    are non-actionable: callers must not compact with their boundary. Plan
    markers are not user exchange boundaries.
    """
    if min(recent_tokens, min_kept_messages, available_tokens) < 0:
        raise ValueError("retention limits must be nonnegative")
    costs = [estimate_tokens(message) for message in messages]
    if any(cost < 0 for cost in costs):
        raise ValueError("message token estimates must be nonnegative")
    total = len(messages)
    suffix = [0] * (total + 1)
    for i in range(total - 1, -1, -1):
        suffix[i] = suffix[i + 1] + costs[i]

    def safe(start: int) -> int:
        # The legacy helper is intentionally unchanged; repeated calls close
        # overlapping pairs even when their discovery order crosses the boundary.
        while True:
            adjusted = native_replay_keep_start(messages, start)
            if adjusted == start:
                return start
            start = adjusted

    user_boundaries = [i for i, m in enumerate(messages) if m.get("role") == "user" and not m.get("customType")]
    latest = safe(user_boundaries[-1] if user_boundaries else max(0, total - 1))
    target = min(recent_tokens, available_tokens)
    if suffix[latest] > target:
        # The mandatory tail (from the latest user message to the end) exceeds
        # the soft token target. This is the common single-turn agentic shape:
        # one user message followed by a long tool loop. Split it at a tool-step
        # boundary so the kept tail targets ``recent_tokens`` instead of filling
        # the budget. Filling the budget (observed 90-99%) leaves no headroom,
        # so the next tool result overflows again and the turn thrashes
        # (compact -> grow -> compact -> fail).
        #
        # Keep the smallest suffix that still retains at least the target; fall
        # back to the largest suffix that fits ``available`` only when every
        # boundary keeps less than the target. A boundary that does not fit
        # ``available`` is never chosen.
        fitting: list[tuple[int, int]] = []
        for candidate in _step_boundaries(messages, latest):
            start = safe(candidate)
            if start <= latest or start >= total:
                continue
            if suffix[start] > available_tokens:
                continue
            fitting.append((start, suffix[start]))
        if fitting:
            at_least_target = [(start, kept) for start, kept in fitting if kept >= target]
            if at_least_target:
                start, kept = min(at_least_target, key=lambda item: item[1])
            else:
                start, kept = max(fitting, key=lambda item: item[1])
            return RetentionPlan(start, kept, "split_exchange")
        if suffix[latest] > available_tokens:
            # No internal boundary fits the budget: the mandatory tail is
            # genuinely indivisible.
            return RetentionPlan(latest, suffix[latest], "oversized_exchange")
        # No internal boundary exists (e.g. a single assistant/tool pair). Keep
        # the mandatory tail as-is; it fits the budget even if above the target.
        return RetentionPlan(latest, suffix[latest], "ok" if latest else "no_safe_reduction")

    # Adapt the message floor downward until the mandatory tail fits the budget.
    # The lower bound is -1 so a configured ``minKeptMessages: 0`` is honored;
    # stopping at 1 silently turned "keep nothing" into a refusal to compact.
    target = min(recent_tokens, available_tokens)
    floor = latest
    for floor_size in range(min_kept_messages, -1, -1):
        candidate = safe(min(latest, max(0, total - floor_size)))
        if suffix[candidate] <= available_tokens:
            floor = candidate
            break
    else:
        # Nothing fits. Report the whole history so a manual compaction can still
        # retain it alongside a summary (keep_start == 0 is that explicit signal).
        return RetentionPlan(0, suffix[0], "no_safe_reduction")

    start = floor
    # The message floor is a minimum count, but it must not force keeping more
    # than the soft token target: a floor of huge tool results fills the budget
    # (observed 90-99%), leaving no headroom, so the next tool result overflows
    # again and the turn thrashes (compact -> grow -> compact -> fail). Shrink
    # toward the target, never dropping the mandatory tail.
    if suffix[start] > target:
        while start < latest:
            nxt = safe(start + 1)
            if nxt <= start:
                nxt = start + 1  # a native pair pulled it back; force progress
            start = nxt
            if suffix[start] <= target:
                break
    # Expand backward to the largest suffix that still fits the target.
    while start > 0:
        candidate = safe(start - 1)
        if suffix[candidate] > target:
            break
        start = candidate
    # Prefer the nearest preceding user boundary, but do not expand an already
    # mandatory tail beyond the soft target's tolerance.
    preceding = next((i for i in reversed(user_boundaries) if i <= start), None)
    if preceding is not None:
        candidate = safe(preceding)
        if candidate > 0 and suffix[candidate] * 100 <= recent_tokens * 115 and suffix[candidate] <= available_tokens:
            start = candidate
    return RetentionPlan(start, suffix[start], "ok" if start else "no_safe_reduction")


@dataclass(frozen=True)
class TruncationPlan:
    """A projection-only reduction that preserves atomic structures, or a blocker."""

    keep_start: int
    tokens_kept: int
    reason: Literal["ok", "impossible"]
    blocked_index: int | None = None
    blocked_reason: str | None = None


def force_truncate(
    messages: Sequence[Mapping[str, Any]],
    estimate_tokens: Callable[[Mapping[str, Any]], int],
    *,
    input_budget: int,
    min_output_tokens: int,
    serialize_tokens: Callable[[Sequence[Mapping[str, Any]]], int],
    preserve_from: int = 0,
) -> TruncationPlan:
    """Projection-only last-resort reduction keeping a newest, replay-safe suffix.

    The planner never mutates ``messages``.  The pinned prefix
    (``messages[:preserve_from]``: system prompt, active constraints, plan) and
    the mandatory tail (from the latest real user message to the end) are never
    dropped.  The only safe reduction is dropping messages between the pinned
    prefix and the mandatory boundary, so ``keep_start`` is the mandatory
    boundary snapped through ``native_replay_keep_start`` so a persisted native
    call/result pair is never cut in half.

    If the pinned prefix plus that mandatory tail cannot fit ``input_budget``
    while leaving ``min_output_tokens`` of output room, no safe reduction exists:
    the plan returns ``impossible`` with the offending index and a stable reason
    instead of truncating silently.
    """
    if input_budget < 0 or min_output_tokens < 0:
        raise ValueError("truncation limits must be nonnegative")
    total = len(messages)
    if not 0 <= preserve_from <= total:
        raise ValueError("preserve_from is out of range")
    if total == 0:
        return TruncationPlan(0, 0, "impossible", None, "empty_history")
    limit = max(0, input_budget - min_output_tokens)
    prefix_cost = serialize_tokens(list(messages[:preserve_from])) if preserve_from else 0
    if prefix_cost > limit:
        return TruncationPlan(total, prefix_cost, "impossible", None, "pinned_prefix_exceeds_budget")

    def safe(start: int) -> int:
        while True:
            adjusted = native_replay_keep_start(list(messages), start)
            if adjusted == start:
                return start
            start = adjusted

    user_boundaries = [i for i, m in enumerate(messages) if m.get("role") == "user" and not m.get("customType")]
    mandatory = safe(user_boundaries[-1] if user_boundaries else total - 1)
    if mandatory < preserve_from:
        mandatory = preserve_from
    # The mandatory tail is the newest safe suffix.  It may already fit, in
    # which case no reduction is needed; otherwise move the boundary forward
    # (dropping the oldest kept messages) while preserving atomic pairs until a
    # suffix fits, or the boundary reaches the single newest atomic message.
    def projected_cost(start: int) -> int:
        # ``serialize_tokens`` measures whatever list it is given.  Always give
        # it the complete projection (pinned prefix + kept suffix) so a
        # request-level estimator that includes fixed system/tool overhead is
        # not double-counted, while a plain message-sum estimator still sees
        # the prefix.
        return serialize_tokens([*messages[:preserve_from], *messages[start:]])

    cost = projected_cost(mandatory)
    if cost <= limit:
        return TruncationPlan(mandatory, cost, "ok")

    start = mandatory
    while start < total - 1:
        nxt = safe(start + 1)
        if nxt <= start:
            nxt = start + 1  # a native pair pulled it back; force progress
        start = nxt
        cost = projected_cost(start)
        if cost <= limit:
            return TruncationPlan(start, cost, "ok")

    # Even the single newest atomic message does not fit alongside the pins.
    cost = projected_cost(start)
    return TruncationPlan(total, cost, "impossible", start, "atomic_tail_exceeds_budget")
