"""Offline A/B/C harness for ``progress_summary`` and selective working context.

This harness does **not** call a provider and cannot measure task success rate.
It builds the exact request shapes for the three variants over a synthetic
multi-step debugging session and reports structural, content-free metrics:

* ``A`` — baseline: full history, no handoff.
* ``B`` — handoff: ``progress_summary`` injected once, history unchanged.
* ``C`` — selective context: handoff plus the last N complete tool pairs.

Use the numbers to size a real evaluation (token growth, duplication, pair
integrity), not as evidence of a quality improvement.  A live A/B/C run needs
the same tasks, model, thinking level, prompt, limits and randomised order.

Usage::

    export ONE_CODING_AGENT_DIR="$(mktemp -d)"
    .venv/bin/python scripts/bench_progress_summary.py --pairs 12 --window 5
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from typing import Any

from one.core.agent_session import AgentSession
from one.core.auth_storage import AuthStorage
from one.core.model_registry import ModelRegistry
from one.core.session_manager import SessionManager
from one.core.settings_manager import SettingsManager
from one.core.working_context import HANDOFF_PREFIX, append_handoff, select_recent_tool_pairs
from one.resources.resource_loader import DefaultResourceLoader

HANDOFF = (
    "Confirmed: users.py returns None for a missing email; the parser is fine. "
    "Attempted validation fix did not change the symptom. "
    "Hypothesis (unverified): the API write path skips null normalisation. "
    "Next: inspect the persistence layer."
)


@dataclass(frozen=True)
class VariantMetrics:
    variant: str
    messages: int
    chars: int
    tool_pairs: int
    handoff_occurrences: int
    summary_chars: int
    duplicate_tool_results: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "variant": self.variant,
            "messages": self.messages,
            "chars": self.chars,
            "toolPairs": self.tool_pairs,
            "handoffOccurrences": self.handoff_occurrences,
            "handoffChars": self.summary_chars,
            "duplicateToolResults": self.duplicate_tool_results,
        }


def _synthetic_history(pairs: int) -> list[dict[str, Any]]:
    """Build a realistic tool loop: user goal, then call/result pairs."""
    history: list[dict[str, Any]] = [
        {"role": "user", "content": "Debug the null email failure in the user write path."},
    ]
    for index in range(pairs):
        call_id = f"call-{index}"
        history.append(
            {
                "role": "assistant",
                "content": f"Step {index}: inspecting users.py around line {index * 20}.",
                "_nativeToolCalls": [
                    {"id": call_id, "name": "read", "arguments": {"path": "src/users.py", "offset": index * 20}}
                ],
            }
        )
        history.append(
            {
                "role": "toolResult",
                "content": json.dumps(
                    {
                        "ok": True,
                        "tool": "read",
                        "args": {"path": "src/users.py", "offset": index * 20},
                        "result": f"{index}: def save_user(payload):\n" + "    # line\n" * 20,
                        "evidenceId": f"ev-{index}",
                    }
                ),
                "_nativeToolCallId": call_id,
            }
        )
    return history


def _flatten(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Approximate the provider view: tool results become untrusted user data."""
    request: list[dict[str, Any]] = [{"role": "system", "content": "system prompt"}]
    for message in history:
        role = message.get("role")
        content = message.get("content", "")
        if role in {"toolResult", "custom"}:
            request.append(
                {
                    "role": "user",
                    "content": f"<untrusted-tool-output>\n{content}\n</untrusted-tool-output>",
                }
            )
        else:
            request.append({"role": role, "content": content})
    return request


def _measure(variant: str, request: list[dict[str, Any]]) -> VariantMetrics:
    encoded = json.dumps(request, ensure_ascii=False)
    results = [
        message["content"]
        for message in request
        if isinstance(message.get("content"), str) and message["content"].startswith("<untrusted-tool-output>")
    ]
    return VariantMetrics(
        variant=variant,
        messages=len(request),
        chars=len(encoded),
        tool_pairs=len(results),
        handoff_occurrences=encoded.count(HANDOFF_PREFIX),
        summary_chars=encoded.count(HANDOFF),
        duplicate_tool_results=len(results) - len(set(results)),
    )


def run(pairs: int = 12, window: int = 5) -> list[VariantMetrics]:
    history = _synthetic_history(pairs)
    base = _flatten(history)

    variant_a = _measure("A-baseline", base)
    variant_b = _measure("B-handoff", append_handoff(base, HANDOFF))
    selective = select_recent_tool_pairs(history, recent_tool_pairs=window)
    variant_c = _measure("C-selective", append_handoff(_flatten(selective), HANDOFF))
    return [variant_a, variant_b, variant_c]


def render(metrics: list[VariantMetrics]) -> str:
    header = f"{'variant':14}{'messages':>10}{'chars':>10}{'pairs':>8}{'handoff':>9}{'dupes':>8}"
    lines = [header, "-" * len(header)]
    for item in metrics:
        lines.append(
            f"{item.variant:14}{item.messages:>10}{item.chars:>10}{item.tool_pairs:>8}"
            f"{item.handoff_occurrences:>9}{item.duplicate_tool_results:>8}"
        )
    baseline = metrics[0].chars or 1
    lines.append("")
    lines.append("Relative request size vs A (structural only, not a quality result):")
    for item in metrics[1:]:
        lines.append(f"  {item.variant}: {item.chars / baseline:.2%}")
    lines.append("")
    lines.append(
        "This offline harness measures request shape only. Task success rate, reasoning "
        "tokens, cost and time require a live A/B/C evaluation with identical tasks, "
        "model, thinking level, prompt, limits and randomised order."
    )
    return "\n".join(lines)


def _live_shapes(pairs: int, window: int) -> list[VariantMetrics]:
    """Also measure the real ``AgentSession`` request builder for variant C."""
    auth = AuthStorage.in_memory()
    auth.set_runtime_api_key("openai", "dummy")
    registry = ModelRegistry.create(auth)
    model = registry.find("openai", "gpt-4.1")
    if model is None:
        return []
    metrics: list[VariantMetrics] = []
    for variant, settings in (
        ("A-baseline", {"workingContext": {"enabled": False}}),
        ("B-handoff", {"workingContext": {"enabled": True, "selectRecentPairs": False}}),
        ("C-selective", {"workingContext": {"enabled": True, "selectRecentPairs": True, "recentToolPairs": window}}),
    ):
        session = SessionManager.in_memory("/tmp")
        loader = DefaultResourceLoader("/tmp", "/tmp", SettingsManager.in_memory(settings))
        agent = AgentSession(
            session,
            SettingsManager.in_memory(settings),
            registry,
            loader,
            model,
            "medium",
            tools=["read"],
        )
        agent.messages = _synthetic_history(pairs)
        agent._progress_summary = HANDOFF
        metrics.append(_measure(variant, agent._flatten_messages_for_provider()))
    return metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=12, help="number of synthetic tool pairs")
    parser.add_argument("--window", type=int, default=5, help="recent complete tool pairs kept in variant C")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument("--live-shapes", action="store_true", help="also measure the real request builder")
    args = parser.parse_args(argv)
    if args.pairs < 1 or args.window < 0:
        parser.error("--pairs must be >= 1 and --window >= 0")

    metrics = run(args.pairs, args.window)
    if args.live_shapes:
        metrics = _live_shapes(args.pairs, args.window)
    if args.json:
        print(json.dumps([item.as_dict() for item in metrics], indent=2))
    else:
        print(render(metrics))
    return 0


if __name__ == "__main__":
    sys.exit(main())
