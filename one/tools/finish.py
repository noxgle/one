# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations


async def finish_tool(summary: str, goal_success: bool = True,
                      report: dict | None = None) -> dict:
    """Signal task completion and end the current turn.

    The harness treats a `finish` tool call as terminal: the summary becomes
    the final assistant message and no further provider calls are made for
    this turn.  An optional structured ``report`` is validated by the runtime
    (T087); an invalid report is flagged, never silently treated as a fact.
    """
    text = (summary or "").strip() or "Task complete."
    result = {
        "summary": text,
        "goal_success": bool(goal_success),
        "isFinish": True,
        "output": text,
        "content": [{"type": "text", "text": text}],
    }
    if report is not None:
        if not isinstance(report, dict):
            raise ValueError("finish.report must be a JSON object when provided")
        result["report"] = report
    return result
