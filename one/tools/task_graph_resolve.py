"""Main Agent tool: durably resolve an attempt with unknown external state."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any


async def task_graph_resolve_tool(**_: Any) -> dict[str, Any]:
    """Placeholder: task_graph_resolve is dispatched by AgentSession (session context)."""
    raise RuntimeError("task_graph_resolve is executed by the session loop")
