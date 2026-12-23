"""Main Agent tool: create (and optionally execute) a durable Task DAG."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any


async def task_graph_create_tool(**_: Any) -> dict[str, Any]:
    """Placeholder: task_graph_create is dispatched by AgentSession (session context)."""
    raise RuntimeError("task_graph_create is executed by the session loop")
