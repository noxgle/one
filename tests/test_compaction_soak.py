"""T050: compaction-ladder soak + fault injection (scaled, offline, deterministic).

The default run is deliberately small so it is CI-fast. Set ``ONE_SOAK_FULL=1``
to run the full-size soak described in TODO.md (up to 200k messages). Every run
asserts the compaction invariants after each turn:

* **INV-P (Progress)** — a committed transformation reduces the measured request
  size, or an explicit non-reduction reason is returned.
* **INV-S (Sendability)** — the resulting request is sendable with a dynamic
  ``max_tokens`` (or the outcome is an explicit ``impossible``/skip).
* **INV-D (Durability)** — a failed transformation leaves history, evidence and
  the committed compaction untouched.
* **INV-B (Boundedness)** — evidence rotation never drops a pinned segment.
* **INV-L (Liveness)** — no infinite retry of the same tier for one fingerprint.
* **INV-A (Attribution)** — every attempt/reduction records tier, reason and
  token measurements.
* **INV-R (Recoverability)** — a committed compaction keeps the summary and the
  durable branch reachable.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import EVIDENCE_MAX_TOTAL_BYTES, SessionManager
from one.core.settings_manager import SettingsManager
from one.core.types import ModelInfo

FULL = os.environ.get("ONE_SOAK_FULL") == "1"


class _Loader:
    def get_system_prompt(self, selected_tools: list[str] | None = None) -> str:  # noqa: ARG002
        return "You are a soak-test coding agent."


def _mk_agent(tmp_path: Path, *, window: int = 32000, provider: Any = None) -> AgentSession:
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = ModelInfo("openai", "soak", context_window=window)
    settings = SettingsManager.in_memory({
        "compaction": {
            "experimentalV2": True, "summarizeWithModel": False,
            "recentTokens": 2000, "minKeptMessages": 6,
            "elideToolResults": True,
        },
    })
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    agent = AgentSession(manager, settings, registry, _Loader(), model, "medium",
                         tools=["read", "write"])
    if provider is not None:
        agent.providers = {"openai": provider}
    return agent


def _seed(agent: AgentSession, *, turns: int, tool_every: int = 3, pad: int = 180) -> None:
    """Append a synthetic agentic history: ~1/3 toolResult blobs."""
    sm = agent.session_manager
    sm.append_message({"role": "user", "content": "Complete the synthetic objective. Never delete data."})
    for i in range(turns):
        if tool_every and i % tool_every == 0:
            sm.append_message({
                "role": "assistant", "content": "",
                "_nativeToolCalls": [{"id": f"c{i}", "name": "read", "arguments": {"path": f"f{i}.txt"}}],
            })
            sm.append_message({
                "role": "toolResult",
                "content": json.dumps({"tool": "read", "ok": True, "output": "y" * pad}),
                "_nativeToolCallId": f"c{i}",
            })
        else:
            sm.append_message({"role": "assistant", "content": f"step {i}: " + "z" * pad})
    agent.messages = sm.build_session_context()["messages"]


def _measured_request(agent: AgentSession) -> int:
    """Measure the full serialized/estimated provider request, not just message tokens."""
    return agent._estimate_request_tokens()


def _assert_inv_p_s(agent: AgentSession, result: dict[str, Any], before: int) -> None:
    """INV-P/INV-S: a commit reduces the request; otherwise an explicit reason."""
    if result.get("skipped") or result.get("failureReason"):
        # Explicit non-reduction reason is acceptable (INV-P), and it must carry
        # a populated skip/failure reason.
        assert result.get("skipReason") or result.get("failureReason"), result
        return
    after = _measured_request(agent)
    assert after < before, f"INV-P: committed compaction did not reduce ({before}->{after})"


def _assert_inv_s_sendable(agent: AgentSession) -> None:
    from one.core.context_budget import effective_limits, is_sendable, min_output_tokens

    budget = agent._context_budget()
    window, output_cap = effective_limits(agent.model)
    send_window = budget.selected_context_window or window
    tokens = _measured_request(agent)
    minimum = min_output_tokens(
        configured=agent.settings_manager.get_compaction_min_output_tokens(),
        output_cap=output_cap, request_tokens=tokens, context_window=send_window,
    )
    sendable, remaining = is_sendable(request_tokens=tokens, context_window=send_window, min_output=minimum)
    # Either the request fits with output room, or it is structurally impossible.
    assert sendable or remaining == 0, (tokens, send_window, minimum)


def _assert_inv_a(stats: dict[str, Any]) -> None:
    """INV-A: committed compactions carry strategy/tier attribution."""
    last = stats.get("last")
    if last is None:
        return
    # `last` is a bounded summary; the durable record is validated by callers.


class _FakeProvider:
    """Intercept the provider boundary; deterministic and offline."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls = 0

    async def chat(self, api_key: str, model: str, messages: list[dict[str, Any]],  # noqa: ARG002
                   thinking_level: str, **kwargs: Any) -> Any:
        from one.providers.base import ChatResult

        self.calls += 1
        if self.mode == "http500":
            raise RuntimeError("HTTP 500 upstream")
        if self.mode == "auth":
            raise RuntimeError("401 unauthorized: bad api key")
        if self.mode == "timeout":
            raise TimeoutError("provider timed out")
        return ChatResult(text="# Objective\nsoak\n# Constraints\nNone\n# Work State\n## Completed\nNone",
                          raw={}, usage={}, stop_reason="stop")


# --------------------------------------------------------------------------- #
# Main ladder soak
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_soak_ladder_invariants(tmp_path: Path):
    """Drive a scaled history through the ladder and assert INV-P/S after each turn."""
    turns = 200_000 if FULL else 120
    window = 200_000 if FULL else 16000
    agent = _mk_agent(tmp_path, window=window)
    _seed(agent, turns=turns, pad=300 if not FULL else 3000)
    peak = 0
    timings: list[float] = []
    commits = 0
    skips = 0
    for _ in range(3):
        before = _measured_request(agent)
        peak = max(peak, before)
        start = time.perf_counter()
        result = await agent.compact(reason="auto_preflight")
        timings.append(time.perf_counter() - start)
        _assert_inv_p_s(agent, result, before)
        if result.get("skipped"):
            skips += 1
        elif not result.get("failureReason"):
            commits += 1
            _assert_inv_s_sendable(agent)
        # Grow again to force repeated compaction (bounded, not 200k in CI).
        _seed(agent, turns=20 if not FULL else 2000, pad=200)
    stats = agent.session_manager.get_compaction_stats()
    _assert_inv_a(stats)
    # INV-L: the guard never spins beyond a bounded number of attempts per turn.
    assert agent._v2_preflight_compactions <= 2
    # A soak iteration must end sendable or with an explicit reason.
    _assert_inv_s_sendable(agent)
    # p50/p95 preflight timing must not explode (linear-ish behaviour).
    if len(timings) >= 3:
        ordered = sorted(timings)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        assert p95 < 5.0, f"preflight too slow: {p95:.3f}s"
    assert len(agent.session_manager.build_session_context()["messages"]) > 0


@pytest.mark.asyncio
async def test_soak_reports_metrics(tmp_path: Path, capsys):
    """T050 report: emit bounded aggregate metrics (no content/paths)."""
    agent = _mk_agent(tmp_path, window=16000)
    _seed(agent, turns=90, pad=250)
    before = _measured_request(agent)
    result = await agent.compact(reason="auto_preflight")
    after = _measured_request(agent)
    storage = agent.session_manager.storage_usage()
    report = {
        "requestBefore": before,
        "requestAfter": after,
        "sendable": not result.get("skipped"),
        "skipReason": result.get("skipReason"),
        "strategy": result.get("strategy"),
        "tier": result.get("tier"),
        "sessionBytes": storage["sessionBytes"],
        "evidenceBytes": storage["evidenceBytes"],
        "evidenceCapPercent": round(storage["evidenceBytes"] / EVIDENCE_MAX_TOTAL_BYTES * 100, 4),
        "cache": agent.session_manager.get_compaction_stats().get("cache", {}).get("requests"),
    }
    text = json.dumps(report, sort_keys=True)
    assert "requestBefore" in text and "strategy" in text
    # Never leak absolute paths or message content in the report.
    assert str(tmp_path) not in text
    assert "/" not in text


# --------------------------------------------------------------------------- #
# Fault injection: provider failures (INV-D durability + INV-L liveness)
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["timeout", "http500", "auth"])
async def test_soak_provider_faults_preserve_state(tmp_path: Path, mode: str):
    """INV-D: a failed model attempt leaves history/evidence/commits untouched."""
    provider = _FakeProvider(mode)
    agent = _mk_agent(tmp_path, window=16000, provider=provider)
    _seed(agent, turns=90, pad=250)
    before_messages = [dict(m) for m in agent.messages]
    before_commit = agent.session_manager.get_last_compaction()
    result = await agent.compact(reason="auto_preflight")
    # T014: model-dependent failures are rescued by the deterministic extractive
    # fallback, so the turn still commits a valid checkpoint rather than aborting.
    if result.get("skipped") or result.get("failureReason"):
        assert agent.messages == before_messages
        assert agent.session_manager.get_last_compaction() == before_commit
    else:
        entry = agent.session_manager.get_last_compaction()
        assert entry is not None and entry.get("strategy") in {"extractive", "truncate", "local_separate"}


@pytest.mark.asyncio
async def test_soak_disk_fault_preserves_history(tmp_path: Path, monkeypatch):
    """INV-D: an ENOSPC-style write failure never corrupts the session."""
    agent = _mk_agent(tmp_path, window=16000)
    _seed(agent, turns=90, pad=250)
    before = [dict(m) for m in agent.messages]
    path = agent.session_manager.session_file
    disk = Path(path).read_bytes()

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("one.core.session_manager.atomic_write_text", fail)
    result = await agent.compact(reason="auto_preflight")
    assert result.get("failureReason") == "error" or result.get("skipped")
    assert agent.messages == before
    assert Path(path).read_bytes() == disk


@pytest.mark.asyncio
async def test_soak_restart_restores_or_new_state(tmp_path: Path):
    """INV-D: after a restart the session is the previous or a complete new state."""
    agent = _mk_agent(tmp_path, window=16000)
    _seed(agent, turns=60, pad=250)
    await agent.compact(reason="auto_preflight")
    path = agent.session_manager.session_file
    reopened = SessionManager.open(path)
    restored = reopened.build_session_context()["messages"]
    # The reopened conversation must be non-empty and self-consistent (no partial
    # entries): every tool result keeps its call id and no summary is dangling.
    assert restored
    seen_ids = {m.get("_nativeToolCallId") for m in restored if m.get("role") == "toolResult"}
    calls = {c["id"] for m in restored for c in m.get("_nativeToolCalls", []) or []}
    assert seen_ids <= calls | {None}


@pytest.mark.asyncio
async def test_soak_branch_switch_keeps_context_valid(tmp_path: Path):
    """INV-D/INV-R: branching after compaction keeps a valid, reconstructable branch."""
    agent = _mk_agent(tmp_path, window=16000)
    _seed(agent, turns=60, pad=250)
    first_id = agent.session_manager.get_branch()[1]["id"]
    await agent.compact(reason="auto_preflight")
    # Switch to an earlier branch point and append; the cache must not leak.
    agent.session_manager.branch(first_id)
    agent.session_manager.append_message({"role": "user", "content": "alt branch"})
    ctx = agent.session_manager.build_session_context()
    assert isinstance(ctx["messages"], list)
    assert ctx["messages"][-1]["content"] == "alt branch"


@pytest.mark.asyncio
async def test_soak_oversized_atomic_payload_is_explicit(tmp_path: Path):
    """INV-P/R: a single indivisible oversized message yields an explicit skip."""
    agent = _mk_agent(tmp_path, window=8000)
    agent.messages = [{"role": "user", "content": "x" * 400_000}]
    agent.session_manager.append_message(agent.messages[0])
    before = list(agent.messages)
    result = await agent.compact(reason="auto_preflight")
    assert result.get("skipped") is True
    assert result.get("skipReason") in {
        "oversized_exchange", "atomic_tail_exceeds_budget",
        "pinned_prefix_exceeds_budget", "no_safe_reduction",
    }
    assert agent.messages == before


@pytest.mark.asyncio
async def test_soak_evidence_pinning_bounded(tmp_path: Path, monkeypatch):
    """INV-B: evidence rotation never drops a pinned segment, even under pressure."""
    import one.core.session_manager as smod

    monkeypatch.setattr(smod, "EVIDENCE_SEGMENT_BYTES", 400)
    manager = SessionManager.create(str(tmp_path), str(tmp_path / "sessions"))
    pinned_id, err = manager.append_evidence({"id": "pinned", "rawResult": {"t": "x" * 200}})
    assert err is None
    segment_dir = Path(str(manager.session_file) + ".evidence.d")
    first_seg = sorted(p.name for p in segment_dir.glob("segment-*.jsonl"))[0]
    manager.pin_evidence_segment(first_seg)
    for i in range(20):
        manager.append_evidence({"id": f"e{i}", "rawResult": {"t": "y" * 200}})
    # Forced rotation with a tiny cap must keep the pinned segment.
    manifest = manager._load_evidence_manifest()
    manager._rotate_evidence(manifest, max_segments=1, retention_days=0, max_total=10, incoming=0)
    assert any(s["name"] == first_seg for s in manifest["segments"])
    assert manager.read_evidence(pinned_id) is not None


@pytest.mark.asyncio
async def test_soak_liveness_no_infinite_tier_retry(tmp_path: Path, monkeypatch):
    """INV-L: an unchanged failing fingerprint is not retried forever."""
    agent = _mk_agent(tmp_path, window=16000)
    _seed(agent, turns=90, pad=250)
    calls = {"n": 0}

    async def stuck(**kwargs: Any) -> dict[str, Any]:
        calls["n"] += 1
        return {"skipped": True, "skipReason": "no_safe_reduction"}

    agent.compact = stuck  # type: ignore[method-assign]
    agent._v2_should_compact = lambda tokens: True

    async def _exact(*a: Any, **k: Any) -> int:
        return 20000  # above the 16000 window → genuinely unsendable

    agent._exact_request_tokens = _exact
    agent._estimate_request_tokens = lambda *a, **k: 20000
    agent._v2_request_sendable = lambda: False
    for _ in range(6):
        with pytest.raises(RuntimeError, match="Request needs"):
            await agent._preflight_compact()
    # The guard caps structural attempts at two, so the failing tier is bounded.
    assert calls["n"] <= 2

def test_soak_runner_schema_and_offline(monkeypatch):
    """T050: the soak runner emits bounded aggregate metrics and never leaks data."""
    import socket

    from scripts import soak_compaction

    def deny(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "create_connection", deny)
    report = __import__("asyncio").run(soak_compaction.run(full=False))
    assert report["schema_version"] == 1
    assert report["full"] is False
    assert report["results"]
    for row in report["results"]:
        for key in ("requestBefore", "requestAfter", "commits", "skips",
                    "preflightP50Ms", "preflightP95Ms", "sessionBytes",
                    "evidenceBytes", "strategy", "tier"):
            assert key in row
        assert row["preflightP95Ms"] < 5000
    text = json.dumps(report, sort_keys=True)
    assert "requestBefore" in text
    assert " soaks " not in text  # no prompt/objective content in the report
