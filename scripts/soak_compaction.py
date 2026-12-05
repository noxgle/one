#!/usr/bin/env python3
"""T050: offline compaction soak + fault-injection report (aggregate metrics only)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Support direct invocation from the repository root without installing ONE.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.test_compaction_soak import (  # noqa: E402
    _FakeProvider,
    _measured_request,
    _mk_agent,
    _seed,
)


def _peak_rss_kb() -> int:
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        return 0


async def scenario(*, turns: int, window: int, fault: str | None) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as cwd:
        tmp = Path(cwd)
        provider = _FakeProvider(fault) if fault else None
        agent = _mk_agent(tmp, window=window, provider=provider)
        _seed(agent, turns=turns, pad=300)
        request_before = _measured_request(agent)
        timings: list[float] = []
        commits = skips = 0
        tier = None
        strategy = None
        for _ in range(3):
            start = time.perf_counter()
            result = await agent.compact(reason="auto_preflight")
            timings.append(time.perf_counter() - start)
            if result.get("skipped") or result.get("failureReason"):
                skips += 1
            else:
                commits += 1
                tier = result.get("tier") or tier
                strategy = result.get("strategy") or strategy
            _seed(agent, turns=max(10, turns // 6), pad=200)
        storage = agent.session_manager.storage_usage()
        stats = agent.session_manager.get_compaction_stats()
        ordered = sorted(timings)
        return {
            "fault": fault or "none",
            "turns": turns,
            "window": window,
            "requestBefore": request_before,
            "requestAfter": _measured_request(agent),
            "commits": commits,
            "skips": skips,
            "strategy": strategy,
            "tier": tier,
            "preflightP50Ms": round(statistics.median(ordered) * 1000, 2),
            "preflightP95Ms": round(ordered[int(len(ordered) * 0.95) - 1] * 1000, 2),
            "sessionBytes": storage["sessionBytes"],
            "evidenceBytes": storage["evidenceBytes"],
            "cacheRequests": stats.get("cache", {}).get("requests"),
            "consecutiveFailures": stats.get("consecutiveFailures", 0),
        }


async def run(full: bool) -> dict[str, Any]:
    turns = 200_000 if full else 120
    window = 200_000 if full else 16000
    results = []
    for fault in (None, "timeout", "http500", "auth"):
        results.append(await scenario(turns=turns, window=window, fault=fault))
    return {
        "schema_version": 1,
        "full": full,
        "peakRssKb": _peak_rss_kb(),
        "note": "Offline synthetic soak; aggregate metrics only, no prompts or paths.",
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Run the full-size (200k message) soak")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.full)), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()