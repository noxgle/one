"""Session-owned lifecycle manager for Task DAG runs (ADR-007).

The executor used to be created for a single ``_run_task_graph()`` call and
discarded afterwards, so ``resume_task`` could persist ``pending`` and report a
dispatch that never happened.  This manager owns graph runs for the lifetime of
one ``AgentSession``:

* it never creates a second scheduler or a second source of truth — runs still
  go through ``TaskGraphExecutor`` over the same ``TaskGraphStore``;
* it can start a new run for an already persisted graph (after a resume or a
  restart), on the session owner loop, through the normal run lifecycle;
* it reports whether the resumed task actually got a new attempt
  (``dispatched``) or was only scheduled/accepted, so the API never claims work
  that did not start.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
from typing import Any

#: Bounded wait for the first attempt of a resumed task.  Dispatch happens in
#: the first loop turn of a fresh run, so this only guards against a hung
#: provider/policy gate; timing out means "scheduled but not dispatched yet".
DISPATCH_WAIT_SEC = 5.0


class TaskGraphExecutionManager:
    """Own the graph runs of one session and answer ``resume_task`` truthfully."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._dispatch_events: dict[str, asyncio.Event] = {}
        self._last_outcome: dict[str, dict[str, Any]] = {}

    # ── Introspection ───────────────────────────────────────────────────
    def executor_for(self, graph_id: str) -> Any | None:
        """Return the live executor for *graph_id*, if a run is in progress."""
        executor = getattr(self.session, "_task_graph_executor", None)
        graph = getattr(executor, "graph", None) if executor is not None else None
        if graph is not None and getattr(graph, "graph_id", None) == graph_id:
            return executor
        return None

    def is_running(self, graph_id: str) -> bool:
        task = self._tasks.get(graph_id)
        if task is not None and not task.done():
            return True
        return self.executor_for(graph_id) is not None

    def outcome(self, graph_id: str) -> dict[str, Any] | None:
        return self._last_outcome.get(graph_id)

    # ── Lifecycle ───────────────────────────────────────────────────────
    def _dispatch_event(self, graph_id: str) -> asyncio.Event:
        event = self._dispatch_events.get(graph_id)
        if event is None:
            event = asyncio.Event()
            self._dispatch_events[graph_id] = event
        return event

    def policy_paused_reason(self) -> str | None:
        """Effective pause reason from the central ``SubagentPolicy`` (or None)."""
        from one.core.subagent_policy import SubagentPolicy

        try:
            return SubagentPolicy.from_session(self.session).paused_reason()
        except Exception:
            return None

    async def start(self, graph: Any, *, await_dispatch: bool = True) -> dict[str, Any]:
        """Start (or reuse) a run for a persisted graph and report dispatch.

        Returns ``{"scheduled": bool, "dispatched": bool, "reason": str|None}``.
        The run itself continues in the background and never blocks the caller
        beyond one bounded dispatch wait.
        """
        graph_id = graph.graph_id
        paused = self.policy_paused_reason()
        if paused is not None:
            # SubagentPolicy OFF: admission is paused, so no attempt can start.
            # Never report a dispatch that the policy will refuse.
            return {"scheduled": False, "dispatched": False,
                    "reason": paused}
        task = self._tasks.get(graph_id)
        if task is not None and not task.done():
            event = self._dispatch_event(graph_id)
            scheduled, reason = True, "already_running"
        else:
            if self.executor_for(graph_id) is not None:
                return {"scheduled": True, "dispatched": False, "reason": "already_running"}
            event = asyncio.Event()
            self._dispatch_events[graph_id] = event
            task = asyncio.create_task(self._run(graph, event))
            self._tasks[graph_id] = task
            task.add_done_callback(lambda _t, gid=graph_id: self._discard(gid))
            scheduled, reason = True, None
        dispatched = event.is_set()
        if scheduled and not dispatched and await_dispatch:
            try:
                await asyncio.wait_for(event.wait(), timeout=DISPATCH_WAIT_SEC)
                dispatched = True
            except TimeoutError:
                dispatched = False
                reason = reason or "dispatch_pending"
        return {"scheduled": scheduled, "dispatched": dispatched, "reason": reason}

    async def _run(self, graph: Any, event: asyncio.Event) -> None:
        def on_dispatch(graph_id: str, task_id: str, attempt_id: str) -> None:
            event.set()

        try:
            await self.session._run_graph_lifecycle(  # noqa: SLF001
                graph, on_dispatch=on_dispatch,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced through the run state
            self._last_outcome[graph.graph_id] = {
                "error": str(exc) or exc.__class__.__name__,
                "errorType": exc.__class__.__name__,
            }
        finally:
            event.set()

    def _discard(self, graph_id: str) -> None:
        task = self._tasks.get(graph_id)
        if task is not None and task.done():
            self._tasks.pop(graph_id, None)


def execution_manager(session: Any) -> TaskGraphExecutionManager:
    """Return the per-session manager (lazily created, never shared)."""
    manager = getattr(session, "_task_graph_execution_manager", None)
    if not isinstance(manager, TaskGraphExecutionManager):
        manager = TaskGraphExecutionManager(session)
        session._task_graph_execution_manager = manager  # noqa: SLF001
    return manager


def register_dispatch_hook(
    session: Any,
    graph_id: str,
    task_id: str,
    attempt_id: str,
) -> None:
    """Notify the manager that *task_id* got a new attempt (executor hook)."""
    manager = getattr(session, "_task_graph_execution_manager", None)
    if not isinstance(manager, TaskGraphExecutionManager):
        return
    event = manager._dispatch_events.get(graph_id)  # noqa: SLF001
    if event is not None:
        event.set()


__all__ = [
    "DISPATCH_WAIT_SEC",
    "TaskGraphExecutionManager",
    "execution_manager",
    "register_dispatch_hook",
]
