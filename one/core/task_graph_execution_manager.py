"""Session-owned lifecycle manager for Task DAG runs (ADR-007, ADR-012).

The executor used to be created for a single ``_run_task_graph()`` call and
discarded afterwards, so ``resume_task`` could persist ``pending`` and report a
dispatch that never happened.  This manager owns graph runs for the lifetime of
one ``AgentSession``:

* it never creates a second scheduler or a second source of truth — runs still
  go through ``TaskGraphExecutor`` over the same ``TaskGraphStore``;
* it can start a new run for an already persisted graph (after a resume, a
  replan or a restart), on the session owner loop, through the normal run
  lifecycle;
* ``dispatched`` is reported only when a *new* attempt for the requested
  ``task_id`` really exists.  A dispatch of an unrelated task, the end of the
  run without dispatch and a live executor that merely exists never count
  (ADR-012).
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

#: Bounded wait for the first attempt of a resumed task.  Dispatch happens in
#: the first loop turn of a fresh run, so this only guards against a hung
#: provider/policy gate; timing out means "scheduled but not dispatched yet".
DISPATCH_WAIT_SEC = 5.0

#: Poll interval while observing a run this manager does not own (a live
#: executor started by the create/replan tools).
_OBSERVE_POLL_SEC = 0.02


@dataclass
class _Expectation:
    """One pending observation of a specific task dispatch."""

    graph_id: str
    task_id: str
    resume_id: str | None
    baseline: frozenset[str]
    dispatched: bool = False
    task_finished: bool = False
    reason: str | None = None
    event: asyncio.Event = field(default_factory=asyncio.Event)

    def matches(self, graph_id: str, task_id: str, attempt_id: str) -> bool:
        return (
            graph_id == self.graph_id
            and task_id == self.task_id
            and attempt_id not in self.baseline
        )

    def resolve(self, *, dispatched: bool, reason: str | None = None) -> None:
        if self.event.is_set():
            return
        self.dispatched = dispatched
        self.reason = reason
        self.event.set()


class TaskGraphExecutionManager:
    """Own the graph runs of one session and answer ``resume_task`` truthfully."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._graphs: dict[str, Any] = {}
        self._expectations: list[_Expectation] = []
        self._last_outcome: dict[str, dict[str, Any]] = {}
        # A detached AgentSession view owns each background graph's RunContext.
        # The public session may continue accepting Main Agent turns while a
        # graph is running; sharing its root context would let the prompt's
        # finalizer close a root that still has active DAG children.
        self._runtime_sessions: dict[str, Any] = {}

    # ── Introspection ───────────────────────────────────────────────────
    def executor_for(self, graph_id: str) -> Any | None:
        """Return the live executor for *graph_id*, if a run is in progress."""
        runtime = self._runtime_sessions.get(graph_id, self.session)
        executor = getattr(runtime, "_task_graph_executor", None)
        graph = getattr(executor, "graph", None) if executor is not None else None
        if graph is not None and getattr(graph, "graph_id", None) == graph_id:
            return executor
        return None

    def is_running(self, graph_id: str) -> bool:
        task = self._tasks.get(graph_id)
        if task is not None and not task.done():
            return True
        return self.executor_for(graph_id) is not None

    def active_graph(self, graph_id: str) -> Any | None:
        """Return the graph object currently observed by a run, if any."""
        executor = self.executor_for(graph_id)
        if executor is not None:
            return getattr(executor, "graph", None)
        task = self._tasks.get(graph_id)
        if task is not None and not task.done():
            return self._graphs.get(graph_id)
        return None

    def outcome(self, graph_id: str) -> dict[str, Any] | None:
        return self._last_outcome.get(graph_id)

    # ── Policy ──────────────────────────────────────────────────────────
    def policy_state(self) -> tuple[str | None, bool]:
        """Return ``(paused_reason, read_error)`` from the central policy.

        A failure to read the policy is *not* treated as "dispatch allowed":
        callers must report ``scheduled: false`` / ``dispatched: false`` with an
        explicit reason instead of failing open (T069).
        """
        from one.core.subagent_policy import SubagentPolicy

        try:
            return SubagentPolicy.from_session(self.session).paused_reason(), False
        except Exception:
            return None, True

    def policy_paused_reason(self) -> str | None:
        paused, error = self.policy_state()
        return "policy_read_error" if error else paused

    # ── Lifecycle ───────────────────────────────────────────────────────
    def _new_expectation(
        self, graph_id: str, task_id: str, resume_id: str | None,
        baseline: Iterable[str] | None,
    ) -> _Expectation:
        expectation = _Expectation(
            graph_id=graph_id,
            task_id=task_id,
            resume_id=resume_id,
            baseline=frozenset(baseline or ()),
        )
        self._expectations.append(expectation)
        return expectation

    def _forget(self, expectation: _Expectation) -> None:
        with contextlib.suppress(ValueError):
            self._expectations.remove(expectation)

    def _emit_attempt_started(self, graph_id: str, task_id: str, attempt_id: str,
                              resume_id: str | None) -> None:
        """T118/D-006: a new attempt really started (after task_resumed)."""
        emit = getattr(self.session, "_emit", None)
        if not callable(emit):
            return
        try:
            emit({
                "type": "task_dispatch_attempt_started",
                "graphId": graph_id, "taskId": task_id,
                "attemptId": attempt_id, "resumeId": resume_id,
            })
        except Exception:
            pass

    def notify_dispatch(self, graph_id: str, task_id: str, attempt_id: str) -> None:
        """Called by the executor right after a brand-new attempt is created."""
        for expectation in list(self._expectations):
            if expectation.matches(graph_id, task_id, attempt_id):
                expectation.dispatched = True
                expectation.event.set()
                self._emit_attempt_started(graph_id, task_id, attempt_id, expectation.resume_id)
                self._forget(expectation)

    def notify_task_result(self, graph_id: str, task_id: str, result: Any) -> None:
        """Called when an attempt of *task_id* is finalized (any outcome)."""
        error_type = getattr(result, "error_type", None)
        ok = bool(getattr(result, "ok", False))
        for expectation in list(self._expectations):
            if expectation.graph_id != graph_id or expectation.task_id != task_id:
                continue
            expectation.task_finished = True
            if not expectation.dispatched:
                expectation.reason = "executor_error" if error_type and not ok else "no_dispatch"
            elif error_type and not ok:
                # A dispatched attempt may fail immediately; that is still a
                # real dispatch, but the reason explains the outcome.
                expectation.reason = "task_failed"
            expectation.resolve(dispatched=expectation.dispatched,
                                 reason=expectation.reason)
            self._forget(expectation)

    async def start(
        self,
        graph: Any,
        *,
        target_task_id: str | None = None,
        baseline: Iterable[str] | None = None,
        resume_id: str | None = None,
        await_dispatch: bool = True,
    ) -> dict[str, Any]:
        """Start (or reuse) a run for a persisted graph and report dispatch.

        Returns ``{"scheduled": bool, "dispatched": bool, "reason": str|None}``.
        ``dispatched`` is true only for a new attempt of ``target_task_id``; the
        wait is bounded and never blocks the caller on a hung provider.
        """
        graph_id = graph.graph_id
        paused, error = self.policy_state()
        if error:
            return {"scheduled": False, "dispatched": False, "reason": "policy_read_error"}
        if paused is not None:
            # SubagentPolicy OFF: admission is paused, so no attempt can start.
            return {"scheduled": False, "dispatched": False, "reason": paused}

        expectation = (
            self._new_expectation(graph_id, target_task_id, resume_id, baseline)
            if target_task_id
            else None
        )
        try:
            task = self._tasks.get(graph_id)
            live_executor = self.executor_for(graph_id)
            reason: str | None = None
            if task is not None and not task.done():
                scheduled, reason = True, "already_running"
            elif live_executor is not None:
                scheduled, reason = True, "live_executor"
            else:
                if self.is_running(graph_id):
                    return {"scheduled": True, "dispatched": False,
                            "reason": "already_running"}
                self._graphs[graph_id] = graph
                task = asyncio.create_task(self._run(graph))
                self._tasks[graph_id] = task
                task.add_done_callback(lambda _t, gid=graph_id: self._discard(gid))
                scheduled = True
            if expectation is None or not await_dispatch:
                return {"scheduled": scheduled, "dispatched": False, "reason": reason}
            if reason == "live_executor":
                await self._observe_live(graph_id, expectation)
            else:
                await self._wait(expectation)
            outcome = {
                "scheduled": True,
                "dispatched": expectation.dispatched,
                "reason": expectation.reason,
            }
            if not expectation.dispatched and outcome["reason"] is None:
                outcome["reason"] = "dispatch_pending"
            return outcome
        finally:
            if expectation is not None:
                self._forget(expectation)

    def apply_replan(self, graph: Any, replanned: Any) -> bool:
        """Make a replan visible to a live run, or report that none is running.

        A running executor keeps its graph object; the revision is adopted in
        place (same object, same loop) so its next iteration schedules the new
        ``ready`` work and its own persistence keeps the new revision
        (revision guard in ``TaskGraphStore`` refuses a stale write anyway).
        """
        executor = self.executor_for(graph.graph_id)
        if executor is None:
            return False
        live = getattr(executor, "graph", None)
        if live is None:
            return False
        live.tasks = replanned.tasks
        live.dependencies = replanned.dependencies
        live.attempts = replanned.attempts
        live.revision = replanned.revision
        live.title = replanned.title
        live.updated_at = replanned.updated_at
        return True

    async def _wait(self, expectation: _Expectation) -> None:
        try:
            await asyncio.wait_for(expectation.event.wait(), timeout=DISPATCH_WAIT_SEC)
        except TimeoutError:
            expectation.resolve(dispatched=False, reason="dispatch_pending")
        if not expectation.dispatched and expectation.reason is None:
            expectation.reason = "no_dispatch"

    async def _observe_live(self, graph_id: str, expectation: _Expectation) -> None:
        """Observe a run this manager does not own (create/replan tools).

        The manager registers its own hooks on the live executor, so a dispatch
        of the expected task resolves the wait immediately; polling is only a
        fallback for executors created without hooks.
        """
        executor = self.executor_for(graph_id)
        if executor is not None:
            self._attach_hooks(executor)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DISPATCH_WAIT_SEC
        while not expectation.event.is_set():
            executor = self.executor_for(graph_id)
            graph = getattr(executor, "graph", None) if executor is not None else None
            if graph is not None:
                for attempt in getattr(graph, "attempts_for", lambda _tid: ())(expectation.task_id):
                    if attempt.attempt_id not in expectation.baseline:
                        expectation.dispatched = True
                        self._emit_attempt_started(graph_id, expectation.task_id,
                                                   attempt.attempt_id, expectation.resume_id)
                        expectation.resolve(dispatched=True)
                        return
            if executor is None and not self.is_running(graph_id):
                expectation.resolve(dispatched=False, reason="no_dispatch")
                return
            if loop.time() >= deadline:
                expectation.resolve(dispatched=False, reason="dispatch_pending")
                return
            await asyncio.sleep(_OBSERVE_POLL_SEC)

    def _attach_hooks(self, executor: Any) -> None:
        """Chain the manager hooks onto a live executor (idempotent)."""
        if getattr(executor, "_manager_hooks", False):
            return
        executor._manager_hooks = True  # noqa: SLF001
        previous_dispatch = getattr(executor, "on_dispatch", None)
        previous_result = getattr(executor, "on_task_result", None)

        def on_dispatch(graph_id: str, task_id: str, attempt_id: str) -> None:
            if callable(previous_dispatch):
                previous_dispatch(graph_id, task_id, attempt_id)
            self.notify_dispatch(graph_id, task_id, attempt_id)

        def on_result(task_id: str, result: Any) -> None:
            if callable(previous_result):
                previous_result(task_id, result)
            graph = getattr(executor, "graph", None)
            graph_id = getattr(graph, "graph_id", "")
            self.notify_task_result(graph_id, task_id, result)

        executor.on_dispatch = on_dispatch
        executor.on_task_result = on_result

    async def _run(self, graph: Any) -> None:
        graph_id = graph.graph_id

        def on_dispatch(gid: str, task_id: str, attempt_id: str) -> None:
            self.notify_dispatch(gid, task_id, attempt_id)

        def on_task_result(task_id: str, result: Any) -> None:
            self.notify_task_result(graph_id, task_id, result)

        error: Exception | None = None
        runtime = copy.copy(self.session)
        # Background graph work must not attach descendants to a Main Agent
        # prompt's RunContext: that root is finalized when the prompt returns.
        # Give the graph its own lifecycle context while sharing session-level
        # admission/cooldown registries, event listeners, stores and settings.
        runtime._run_context = None  # noqa: SLF001
        runtime._run_node_id = None  # noqa: SLF001
        runtime._last_run_context = None  # noqa: SLF001
        runtime._task_graph_executor = None  # noqa: SLF001
        runtime._task_graph_execution_manager = self  # noqa: SLF001
        from one.core.task_dispatcher import session_admission
        from one.core.provider_rate_limit import provider_rate_limiter

        runtime._task_graph_admission = session_admission(self.session)  # noqa: SLF001
        runtime._provider_rate_limiter = provider_rate_limiter(self.session)  # noqa: SLF001
        self._runtime_sessions[graph_id] = runtime
        try:
            await runtime._run_graph_lifecycle(  # noqa: SLF001
                graph, on_dispatch=on_dispatch, on_task_result=on_task_result,
            )
        except Exception as exc:  # noqa: BLE001 - surfaced through the run state
            error = exc
            self._last_outcome[graph_id] = {
                "error": str(exc) or exc.__class__.__name__,
                "errorType": exc.__class__.__name__,
            }
        finally:
            # The run ending is not a dispatch: unresolved expectations fail
            # with an explicit reason instead of being released as "dispatched".
            reason = "executor_error" if error is not None else "no_dispatch"
            for expectation in list(self._expectations):
                if expectation.graph_id == graph_id:
                    expectation.resolve(dispatched=False, reason=reason)
            if self._runtime_sessions.get(graph_id) is runtime:
                self._runtime_sessions.pop(graph_id, None)

    def _discard(self, graph_id: str) -> None:
        task = self._tasks.get(graph_id)
        if task is not None and task.done():
            self._tasks.pop(graph_id, None)
            self._graphs.pop(graph_id, None)
            self._runtime_sessions.pop(graph_id, None)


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
    if isinstance(manager, TaskGraphExecutionManager):
        manager.notify_dispatch(graph_id, task_id, attempt_id)


__all__ = [
    "DISPATCH_WAIT_SEC",
    "TaskGraphExecutionManager",
    "execution_manager",
    "register_dispatch_hook",
]
