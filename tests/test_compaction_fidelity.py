# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json

import pytest

from one.core.compaction.fidelity import restore_recent_elisions
from one.core.types import ModelInfo
from tests.test_compaction import _mk_agent, _seed_agentic_loop


def _tokens(message: dict) -> int:
    return max(1, len(str(message.get("content", ""))) // 4)


def _pair(original: str, projected: str) -> tuple[dict, dict]:
    return ({"role": "toolResult", "content": original}, {"role": "toolResult", "content": projected})


def test_unchanged_messages_are_not_copied_and_input_is_not_mutated() -> None:
    original, projected = _pair('{"ok": true, "result": "%s"}' % ("y" * 500),
                               '{"tool":"bash","pruned":true,"digest":"output elided"}')
    user = {"role": "user", "content": "go"}
    view = restore_recent_elisions([user, original], [user, projected], estimate_tokens=_tokens)
    assert view[0] is not user  # detached copy
    assert view[0] == user
    assert view[1]["content"] == original["content"]
    assert projected["content"].startswith('{"tool"')


def test_restoration_is_bounded_by_message_and_token_budget() -> None:
    original = '{"ok": true, "result": "%s"}' % ("y" * 4000)
    projected = '{"tool":"bash","pruned":true}'
    originals = [{"role": "user", "content": "go"}] + [_pair(original, projected)[0] for _ in range(30)]
    projections = [{"role": "user", "content": "go"}] + [_pair(original, projected)[1] for _ in range(30)]

    view = restore_recent_elisions(originals, projections, estimate_tokens=_tokens,
                                   max_messages=3, max_tokens=100_000)
    restored = [m for m in view if m["content"] == original]
    assert len(restored) == 3
    # Newest first: the last three, never the oldest.
    assert view[-1]["content"] == original and view[-3]["content"] == original
    assert view[-4]["content"] == projected

    # A token budget smaller than one restored result restores nothing at all:
    # the limit is a hard ceiling, never a target to overshoot.
    view = restore_recent_elisions(originals, projections, estimate_tokens=_tokens,
                                   max_messages=100, max_tokens=500)
    assert not [m for m in view if m["content"] == original]
    tiny_original = '{"ok": true, "result": "small"}'
    smalls = [{"role": "user", "content": "go"}] + [{"role": "toolResult", "content": tiny_original}] * 10
    markers = [{"role": "user", "content": "go"}] + [{"role": "toolResult", "content": projected}] * 10
    view = restore_recent_elisions(smalls, markers, estimate_tokens=_tokens,
                                   max_messages=100, max_tokens=20)
    added = sum(_tokens({"content": tiny_original}) - _tokens({"content": projected})
                for m in view if m["content"] == tiny_original)
    assert added <= 20


def test_zero_limits_disable_restoration_entirely() -> None:
    originals = [_pair("A" * 900, "elided")[0]]
    projections = [_pair("A" * 900, "elided")[1]]
    for kwargs in ({"max_messages": 0}, {"max_tokens": 0}):
        view = restore_recent_elisions(originals, projections, estimate_tokens=_tokens, **kwargs)
        assert view[0]["content"] == "elided"


def test_misaligned_sequences_fall_back_to_the_projection() -> None:
    originals = [{"role": "toolResult", "content": "A"}]
    projections = [{"role": "toolResult", "content": "a"}, {"role": "toolResult", "content": "b"}]
    view = restore_recent_elisions(originals, projections, estimate_tokens=_tokens)
    assert [m["content"] for m in view] == ["a", "b"]


@pytest.mark.asyncio
async def test_v2_summary_history_contains_real_output_despite_l1_elision(tmp_path, monkeypatch):
    """P2: the summarizer must see the outcome, not only the pruning marker."""
    seen: list[list[dict]] = []
    agent = _mk_agent(tmp_path, {"compaction": {
        "experimentalV2": True, "summarizeWithModel": False,
        "recentTokens": 300, "minKeptMessages": 2, "elideToolResults": True,
    }}, model=ModelInfo("openai", "small", context_window=200_000))
    _seed_agentic_loop(agent, steps=8, tool_chars=1200)
    for message in agent.messages:
        agent.session_manager.append_message(message)
    agent.messages = agent.session_manager.build_session_context()["messages"]

    import one.core.agent_session as session_module
    original = session_module.generate_checkpoint

    async def spy(messages, *args, **kwargs):
        seen.append(list(messages))
        return await original(messages, *args, **kwargs)

    monkeypatch.setattr(session_module, "generate_checkpoint", spy)
    result = await agent.compact(reason="auto_preflight")
    assert seen, "generate_checkpoint was never invoked"
    text = json.dumps(seen[0], ensure_ascii=False)
    assert "yyyy" in text, "the real tool output never reached the summarizer"
    assert result["skipped"] is False or result.get("skipReason")


def test_configurable_fidelity_switch_defaults_on_and_can_be_disabled() -> None:
    from one.core.settings_manager import SettingsManager

    defaults = SettingsManager.in_memory({}).get_compaction_fidelity()
    assert defaults == {"enabled": True, "maxMessages": 20, "maxTokens": 6000}
    off = SettingsManager.in_memory({"compaction": {"fidelity": {"enabled": False, "maxMessages": -5}}})
    assert off.get_compaction_fidelity() == {"enabled": False, "maxMessages": 20, "maxTokens": 6000}


def test_checkpoint_context_keeps_both_ends_of_a_long_tool_result() -> None:
    from one.core.compaction.checkpoint import _context

    head = "HEAD-MARKER " + "a" * 200
    tail = "b" * 200 + " TAIL-MARKER"
    text = _context([{"role": "toolResult", "content": head + "X" * 5000 + tail}],
                    max_input_tokens=100_000, clip_chars=400)
    assert "HEAD-MARKER" in text and "TAIL-MARKER" in text
    assert "[...truncated...]" in text
    assert "X" * 3000 not in text


def test_context_clip_is_a_hard_bound_even_for_a_tiny_limit() -> None:
    """The truncation marker is charged against clipChars, not added on top."""
    from one.core.compaction.checkpoint import _context

    for clip in (7, 30, 400):
        text = _context([{"role": "toolResult", "content": "x" * 100}],
                        max_input_tokens=100_000, clip_chars=clip)
        body = text.split(": ", 1)[1]
        assert len(body) <= clip, (clip, body)
    # A limit too small for the marker degrades to a plain head clip.
    assert _context([{"role": "toolResult", "content": "x" * 100}],
                    max_input_tokens=100_000, clip_chars=7).endswith("xxxxxxx")
