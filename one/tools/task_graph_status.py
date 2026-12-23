"""Main Agent tool: read persisted Task DAG status (no mutation)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any


async def task_graph_status_tool(**_: Any) -> dict[str, Any]:
    """Placeholder: task_graph_status is dispatched by AgentSession (session context)."""
    raise RuntimeError("task_graph_status is executed by the session loop")
