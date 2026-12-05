# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from copy import deepcopy

import pytest

from one.core.compaction.policy import should_compact, trigger_threshold
from one.core.compaction.retention import native_replay_keep_start, plan_retention


def msg(role, tokens, **extra):
    return {"role": role, "tokens": tokens, **extra}


def plan(messages, recent=100, floor=1, available=1000):
    return plan_retention(messages, lambda m: m["tokens"], recent, floor, available)


@pytest.mark.parametrize(
    ("budget", "window", "expected"),
    [(32000, 32000, 16000), (200000, 200000, 160000),
     (1000000, 1000000, 800000), (100000, None, 80000),
     (10000, 32000, 8000)],
)
def test_trigger(budget, window, expected):
    assert trigger_threshold(budget, window) == expected
    assert not should_compact(expected - 1, budget, window)
    assert should_compact(expected, budget, window)


def test_trigger_overrides_and_rounding():
    assert trigger_threshold(1000, 1001, 95, 10, 0) == 899
    assert trigger_threshold(1000, None, 50, 0, 0) == 500
    with pytest.raises(ValueError):
        trigger_threshold(0, None)


@pytest.mark.parametrize(
    "args",
    [(0, None), (-1, None), (1, 0), (1, -1), (1, None, -1), (1, None, 101),
     (1, None, 80, -1), (1, None, 80, 101), (1, None, 80, 15, -1)],
)
def test_trigger_rejects_invalid_parameters(args):
    with pytest.raises(ValueError):
        trigger_threshold(*args)


def test_trigger_boundaries_and_request_validation():
    assert trigger_threshold(100, None, 100, 0, 0) == 100
    assert trigger_threshold(100, None, 0, 100, 0) == 0
    assert trigger_threshold(100, 100, 80, 100, 0) == 80
    with pytest.raises(ValueError):
        should_compact(-1, 100, None)
    with pytest.raises(ValueError):
        should_compact(0, 0, None)


def test_boundary_tolerance_and_budget():
    messages = [msg("user", 10), msg("assistant", 50), msg("user", 15), msg("assistant", 100)]
    assert plan(messages).keep_start == 2  # 115% is inclusive
    # The latest exchange is mandatory, even when the soft target is exceeded.
    assert plan(messages, available=110).reason == "oversized_exchange"
    messages[2]["tokens"] = 16
    assert plan(messages).keep_start == 2  # latest exchange outranks tolerance
    messages = [msg("assistant", 20), msg("user", 15), msg("assistant", 49),
                msg("assistant", 50), msg("user", 1)]
    assert plan(messages).keep_start == 1  # boundary expansion to exactly 115
    messages[1]["tokens"] = 16
    assert plan(messages).keep_start == 2
    messages[1]["tokens"] = 15
    assert plan(messages, available=110).keep_start == 2
    assert plan(messages[1:]).keep_start == 1  # prefer a reduction to retaining all


def test_floor_adaptation_short_and_empty():
    messages = [msg("user", 20), msg("assistant", 20)] * 5
    # The soft token target is authoritative: a floor that would keep more than
    # recent_tokens yields to it, so the kept tail leaves headroom instead of
    # filling the budget (which caused compact -> grow -> compact thrashing).
    # latest (the last user message) is the mandatory tail; the floor yields to
    # the token target but never drops below latest.
    assert plan(messages, recent=20, floor=4).keep_start == 8
    assert plan(messages, recent=200, floor=2, available=60).keep_start == 7
    # The message floor adapts downward instead of refusing to compact.
    adapted = plan(messages, recent=20, floor=4, available=60)
    assert (adapted.keep_start, adapted.reason) == (8, "ok")
    # A single indivisible message with no internal step boundary is still an
    # explicit refusal rather than a silently oversized request.
    assert plan([msg("user", 100)], recent=20, floor=4, available=60).reason == "oversized_exchange"
    assert plan(messages[:2]).reason == "no_safe_reduction"
    assert plan([]).reason == "no_safe_reduction"


def test_v2_default_15k_tail_and_eight_message_floor():
    messages = [msg("user" if i % 2 == 0 else "assistant", 1000) for i in range(30)]
    result = plan(messages, recent=15000, floor=8, available=30000)
    assert (result.keep_start, result.tokens_kept, result.reason) == (14, 16000, "ok")


def test_latest_exchange_and_large_tool_result():
    messages = [msg("user", 1), msg("assistant", 1), msg("user", 5), msg("assistant", 300)]
    result = plan(messages, recent=10, available=304)
    assert (result.reason, result.tokens_kept) == ("oversized_exchange", 305)
    assert plan(messages, recent=10, available=305).keep_start == 2


def test_native_pairs_and_legacy_helper():
    call = {"id": "x", "name": "read", "arguments": {}}
    messages = [msg("user", 1), msg("assistant", 10, _nativeToolCalls=[call]),
                msg("user", 1), msg("toolResult", 10, _nativeToolCallId="x")]
    assert native_replay_keep_start(messages, 3) == 1
    assert plan(messages, recent=1, available=100).keep_start == 1
    assert plan(messages, recent=1, available=20).reason == "oversized_exchange"


def test_plan_marker_is_not_a_user_boundary_and_input_is_unchanged():
    messages = [msg("user", 2), msg("assistant", 2), msg("user", 4),
                msg("user", 1, customType="plan", content=[{"step": "fix"}]), msg("assistant", 4)]
    original = deepcopy(messages)
    result = plan(messages, recent=1, available=20)
    assert result.keep_start == 2
    assert messages == original


def test_invalid_limits_and_estimates():
    with pytest.raises(ValueError):
        plan([], available=-1)
    with pytest.raises(ValueError):
        plan([msg("user", -1)])


def test_single_user_message_splits_at_tool_boundary():
    """One user message can span an entire tool loop; it must still be splittable."""
    messages = [msg("user", 10)]
    for _ in range(20):
        messages.append(msg("assistant", 100))
        messages.append(msg("toolResult", 400))
    total = sum(m["tokens"] for m in messages)
    # The whole history does not fit, but a suffix starting at a tool step does.
    result = plan(messages, recent=15000, floor=8, available=total - 1000)
    assert result.reason == "split_exchange"
    assert result.keep_start > 0
    assert result.tokens_kept <= total - 1000
    assert messages[result.keep_start]["role"] == "assistant"
    assert messages[result.keep_start - 1]["role"] == "toolResult"


def test_split_never_starts_with_orphaned_tool_result():
    messages = [msg("user", 10), msg("assistant", 100), msg("toolResult", 400),
                msg("assistant", 100), msg("toolResult", 400)]
    result = plan(messages, recent=15000, floor=1, available=500)
    assert result.reason == "split_exchange"
    assert messages[result.keep_start]["role"] == "assistant"


def test_split_never_orphans_native_pair():
    call = {"id": "x", "name": "read", "arguments": {}}
    messages = [msg("user", 10)]
    for _ in range(5):
        messages.append(msg("assistant", 100, _nativeToolCalls=[call]))
        messages.append(msg("toolResult", 400, _nativeToolCallId="x"))
    result = plan(messages, recent=15000, floor=1, available=900)
    assert result.reason == "split_exchange"
    # The kept tail must not begin with a tool result whose call was dropped.
    assert messages[result.keep_start].get("role") == "assistant"


def test_floor_adapts_below_min_kept():
    """Eight huge messages must not force a refusal when fewer still fit."""
    messages = [msg("user", 10)] + [msg("assistant", 500) for _ in range(7)] + [msg("user", 10)]
    result = plan(messages, recent=15000, floor=8, available=1200)
    assert result.reason == "ok"
    assert result.keep_start > 0
    assert result.tokens_kept <= 1200


def test_zero_min_kept_messages_is_honored():
    """minKeptMessages=0 must not turn into a refusal."""
    messages = [msg("user", 20), msg("assistant", 20)] * 5
    result = plan(messages, recent=20, floor=0, available=10000)
    assert result.reason == "ok"
    assert result.keep_start > 0


def test_split_exchange_targets_recent_tokens_not_full_budget():
    """A split must leave headroom, not fill the budget to ~99%.

    Regression: ``split_exchange`` kept the largest suffix that merely fit, so
    the next tool result overflowed again and the turn thrashed
    (compact -> grow -> compact -> fail).
    """
    messages = [msg("user", 1)]
    for i in range(13):
        messages.append(msg("assistant", 1))
        messages.append(msg("toolResult", 3000))
    available = 33452
    result = plan(messages, recent=15000, floor=20, available=available)
    assert result.reason == "split_exchange"
    # Kept tail targets recent_tokens (15k), not the full 33k budget.
    assert result.tokens_kept <= 15000 + 3000
    assert result.tokens_kept < available * 0.6


def test_floor_adaptation_targets_recent_tokens_when_floor_does_not_fit():
    """When the requested floor overflows, adapt toward recent_tokens, not the budget."""
    # Summary + 7 tool pairs, no user boundary; floor 20 cannot fit.
    messages = [msg("custom", 1)]
    for i in range(7):
        messages.append(msg("assistant", 1))
        messages.append(msg("toolResult", 3000))
    available = 33452
    result = plan(messages, recent=15000, floor=20, available=available)
    assert result.reason == "ok"
    assert result.tokens_kept <= 15000 + 3000
    assert result.tokens_kept < available * 0.6


def test_floor_yields_to_token_target_but_keeps_mandatory_tail():
    """A floor above the token target shrinks toward it, never below latest."""
    messages = [msg("user", 20), msg("assistant", 20)] * 5
    # latest is index 8 (last user); the tail is 40 tokens even though the
    # target is 20, because the mandatory tail cannot be dropped.
    assert plan(messages, recent=20, floor=4).keep_start == 8


def test_mandatory_tail_above_target_but_below_budget_is_split():
    """A single-turn tool loop whose tail fits the budget but exceeds the target
    must still be split, not kept whole.

    Regression: the split only triggered when the tail exceeded ``available``.
    A tail of 32k tokens fit a 34k budget but was 2x the 15k target, so
    compaction kept 88-99% of the budget and the next tool result overflowed
    again (compact -> grow -> compact -> fail).
    """
    messages = [msg("user", 12), msg("assistant", 8), msg("user", 12)]
    for i in range(7):
        messages.append(msg("assistant", 4))
        messages.append(msg("toolResult", 4500))
    available = 34754
    result = plan(messages, recent=15000, floor=20, available=available)
    assert result.reason == "split_exchange"
    # The kept tail targets recent_tokens, leaving real headroom.
    assert result.tokens_kept <= 15000 + 4500
    assert result.tokens_kept < available * 0.6


def test_indivisible_tail_above_target_but_below_budget_is_kept():
    """With no internal step boundary, a fitting tail is kept whole (nothing to drop)."""
    messages = [msg("user", 12), msg("assistant", 4), msg("toolResult", 20000)]
    result = plan(messages, recent=15000, floor=20, available=34754)
    # keep_start == 0 is the explicit "nothing to drop" signal; the tail fits.
    assert result.keep_start == 0
    assert result.reason == "no_safe_reduction"


def _serialize(messages):
    return sum(m["tokens"] for m in messages) if messages else 0


def test_force_truncate_keeps_mandatory_tail_when_it_fits():
    from one.core.compaction.retention import force_truncate

    messages = [msg("user", 10), msg("assistant", 100), msg("toolResult", 400)]
    result = force_truncate(messages, lambda m: m["tokens"], input_budget=10_000,
                            min_output_tokens=100, serialize_tokens=_serialize, preserve_from=1)
    assert result.reason == "ok"
    assert result.keep_start >= 1
    assert result.tokens_kept <= 9_900


def test_force_truncate_shrinks_to_newest_atomic_message():
    from one.core.compaction.retention import force_truncate

    messages = [msg("user", 10)] + [msg("assistant", 500, _nativeToolCalls=[{"id": "x"}])
                                    for _ in range(5)]
    # Limit just enough for the pinned prefix plus a single assistant message.
    result = force_truncate(messages, lambda m: m["tokens"], input_budget=600,
                            min_output_tokens=50, serialize_tokens=_serialize, preserve_from=1)
    assert result.reason == "ok"
    assert result.keep_start == len(messages) - 1
    assert result.tokens_kept <= 550


def test_force_truncate_reports_impossible_for_oversized_atomic_message():
    from one.core.compaction.retention import force_truncate

    messages = [msg("user", 10), msg("assistant", 5_000)]
    result = force_truncate(messages, lambda m: m["tokens"], input_budget=1_000,
                            min_output_tokens=100, serialize_tokens=_serialize, preserve_from=1)
    assert result.reason == "impossible"
    assert result.blocked_reason in {"atomic_tail_exceeds_budget", "pinned_prefix_exceeds_budget"}
    assert result.keep_start == len(messages)


def test_force_truncate_rejects_negative_and_bad_range():
    from one.core.compaction.retention import force_truncate

    messages = [msg("user", 10)]
    with pytest.raises(ValueError):
        force_truncate(messages, lambda m: m["tokens"], input_budget=-1, min_output_tokens=0,
                       serialize_tokens=_serialize)
    with pytest.raises(ValueError):
        force_truncate(messages, lambda m: m["tokens"], input_budget=10, min_output_tokens=0,
                       serialize_tokens=_serialize, preserve_from=5)


def test_force_truncate_never_mutates_input():
    from one.core.compaction.retention import force_truncate

    messages = [msg("user", 10), msg("assistant", 100), msg("toolResult", 400)]
    before = deepcopy(messages)
    force_truncate(messages, lambda m: m["tokens"], input_budget=300, min_output_tokens=50,
                   serialize_tokens=_serialize, preserve_from=1)
    assert messages == before
