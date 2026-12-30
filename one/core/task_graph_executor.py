"""Event-driven Task DAG execution, retry handling and controlled replan.

The executor combines ``GraphScheduler`` (pure deterministic decision logic)
with ``TaskDispatcher`` (subagent lifecycle).  It reacts to each completed
attempt immediately, so a fast branch never waits for an unrelated slow branch.
The graph is persisted after every state transition when a store is provided.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from typing import Any

from one.core.subagent_policy import SubagentPolicy
from one.core.task_dispatcher import TaskDispatcher, session_admission
from one.core.task_graph import (
    TaskDependency,
    TaskGraph,
    TaskNode,
    TaskResult,
    TaskStatus,
    dependency_edges,
)
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import (
    GraphValidationError,
    derived_states,
    graph_outcome,
    validate_replan,
)


class TaskGraphExecutor:
    """Run one TaskGraph on the session's owner event loop."""

    def __init__(
        self,
        parent: Any,
        *,
        store: TaskGraphStore | None = None,
        scheduler: GraphScheduler | None = None,
        dispatcher: TaskDispatcher | None = None,
        emit: Callable[[dict[str, Any]], None] | None = None,
        on_dispatch: Callable[[str, str, str], None] | None = None,
        on_task_result: Callable[[str, Any], None] | None = None,
    ) -> None:
        self.parent = parent
        self.store = store
        self._admission = None
        self._run_limit = 1
        # Optional hooks fired right after a task gets a brand-new attempt and
        # after its attempt is finalized; the session-owned execution manager
        # uses them to report truthful dispatch and to wait for one target task.
        self.on_dispatch = on_dispatch
        self.on_task_result = on_task_result
        #: Set by the manager once the expected task reached a terminal state.
        self.stop_requested = False
        self.policy = SubagentPolicy.from_session(parent)
        self.scheduler = scheduler or GraphScheduler(policy=self.policy)
        self.emit = emit or getattr(parent, "_emit", None)
        self.dispatcher = dispatcher or TaskDispatcher(
            parent, scheduler=self.scheduler, emit=self.emit,
        )
        self._blocked_emitted: set[tuple[str, str]] = set()
        self._ready_emitted: set[tuple[str, int]] = set()
        self.graph: TaskGraph | None = None
        self._active_handles: dict[str, asyncio.Task[TaskResult]] = {}
        self._cancel_registry: dict[str, asyncio.Task[Any]] = {}
        self._dispatch_paused: str | None = None
        self._dispatch_paused_emitted = False

    # ── T106 provider rate-limit admission ──────────────────────────────
    def _rate_limit_key(self, graph: TaskGraph, node: Any) -> tuple[str, str]:
        """Resolve (provider, model) for a task's model selection."""
        from one.core.task_dispatcher import resolve_model_key

        return resolve_model_key(self.parent, graph, node)

    def _cooldown_until(self, graph: TaskGraph, node: Any, now: float) -> float:
        from one.core.provider_rate_limit import provider_rate_limiter

        limiter = provider_rate_limiter(self.parent)
        provider, model = self._rate_limit_key(graph, node)
        remaining = limiter.cooldown_remaining(provider, model, now=now)
        return now + remaining if remaining > 0 else 0.0

    def _note_rate_limit(self, graph: TaskGraph, task_id: str, result: TaskResult) -> None:
        """T106: a transient provider rate-limit records a session-wide cooldown."""
        if result.ok or result.error_type != "SubagentTransientError":
            return
        from one.core.provider_rate_limit import (
            parse_retry_after,
            provider_rate_limiter,
            rate_limit_hit,
        )

        text = result.error_summary or ""
        if not rate_limit_hit(text) and result.retry_after is None:
            return
        try:
            node = graph.task(task_id)
        except KeyError:
            return
        provider, model = self._rate_limit_key(graph, node)
        retry_after = result.retry_after or parse_retry_after(text)
        provider_rate_limiter(self.parent).note_rate_limit(
            provider, model, retry_after=retry_after, now=time.time(),
        )

    # ── Persistence / events ────────────────────────────────────────────
    def _save(self, graph: TaskGraph) -> None:
        if self.store is not None:
            self.store.save_graph(graph)

    def _emit_event(self, event_type: str, graph: TaskGraph, task_id: str | None = None,
                    attempt_id: str | None = None, **fields: Any) -> None:
        if self.emit is None:
            return
        payload: dict[str, Any] = {
            "type": event_type, "graphId": graph.graph_id, "revision": graph.revision,
            "taskId": task_id, "attemptId": attempt_id,
        }
        payload.update({key: value for key, value in fields.items() if value is not None})
        try:
            self.emit(payload)
        except Exception:
            pass

    def _emit_ready_and_blocked(self, graph: TaskGraph) -> None:
        states = derived_states(graph)
        for task in graph.tasks:
            item = states[task.task_id]
            if item["derived"] == "ready":
                marker = (task.task_id, graph.revision)
                if marker not in self._ready_emitted:
                    self._ready_emitted.add(marker)
                    self._emit_event("task_ready", graph, task.task_id)
            elif item["derived"] in ("blocked_by_failure", "blocked_by_interrupted", "blocked_by_condition"):
                marker = (task.task_id, f"{item['reason']}:{task.status.value}")
                if marker not in self._blocked_emitted:
                    self._blocked_emitted.add(marker)
                    self._emit_event("task_blocked", graph, task.task_id,
                                     reason=item["reason"], derived=item["derived"])

    def _finish_attempt(self, graph: TaskGraph, task_id: str, attempt_id: str,
                        result: TaskResult, attempts_by_task: dict[str, str] | None = None) -> None:
        """Apply one finished attempt result and emit the matching additive event."""
        # T121 review fix: a finished attempt (including a refusal) never
        # keeps its session-wide admission slot.  release() is idempotent.
        if self._admission is not None:
            self._admission.release(attempt_id)
        if result.error_type in ("subagents_disabled", "RunCapacityExceeded") and not result.ok:
            # Policy OFF or a full RunContext capacity is admission control,
            # never a task failure: restore the pending task and mark only the
            # unadmitted attempt interrupted so it consumes no retry budget.
            reason = result.error_type
            self.scheduler.refuse_attempt(graph, attempt_id, reason=reason, error_type=reason)
            if attempts_by_task is not None:
                attempts_by_task.pop(task_id, None)
            self._save(graph)
            self._dispatch_paused = reason
            if not getattr(self, "_dispatch_paused_emitted", False):
                self._dispatch_paused_emitted = True
                self._emit_event("task_dispatch_paused", graph,
                                 reason=reason, dispatchPaused=reason)
            self._emit_ready_and_blocked(graph)
            return
        self._note_rate_limit(graph, task_id, result)
        outcome = self.scheduler.apply_result(graph, attempt_id, result)
        if outcome.get("retryEligible") and attempts_by_task is not None and attempts_by_task.get(task_id) == attempt_id:
            # A retry uses a brand-new attempt_id; never reuse the old one.
            attempts_by_task.pop(task_id, None)
        if not outcome.get("applied"):
            return
        self._save(graph)
        if result.ok:
            self._emit_event("task_completed", graph, task_id, attempt_id,
                             summary=result.summary, sessionId=result.session_id)
        elif result.cancelled:
            self._emit_event("task_interrupted", graph, task_id, attempt_id, reason="cancelled")
        elif result.timed_out:
            self._emit_event("task_interrupted", graph, task_id, attempt_id, reason="timeout")
        else:
            self._emit_event("task_failed", graph, task_id, attempt_id,
                             error=result.error_summary, errorType=result.error_type,
                             externalState=result.external_state)
        self._emit_file_conflicts(graph, task_id, attempt_id)
        self._emit_ready_and_blocked(graph)
        if self.on_task_result is not None:
            try:
                self.on_task_result(task_id, result)
            except Exception:
                pass

    def _emit_file_conflicts(self, graph: TaskGraph, task_id: str, attempt_id: str) -> None:
        """Issue #109: surface a file-ownership conflict as soon as it is provable.

        The conflict becomes provable exactly when this attempt's artifact manifest
        is persisted: the paths, content hashes and write times it touched are then
        comparable with every other attempt's manifest.  Observational only - task
        status, retry disposition and scheduling never change here.
        """
        from one.core.task_graph_files import MAX_FILE_CONFLICTS, file_conflicts

        emitted = 0
        for conflict in file_conflicts(graph):
            actors = {
                conflict.get("readerAttemptId"), conflict.get("writerAttemptId"),
                conflict.get("attemptId"),
            }
            actors.update(str(item.get("attemptId")) for item in conflict.get("parties") or [])
            if attempt_id not in actors:
                continue
            if emitted >= MAX_FILE_CONFLICTS:
                break
            emitted += 1
            self._emit_event(
                "task_file_conflict", graph, task_id, attempt_id,
                conflictKind=conflict["kind"], ref=conflict["ref"], reason=conflict["reason"],
                contentChanged=conflict.get("contentChanged"),
                concurrent=conflict.get("concurrent"),
                unlinkedWriter=conflict.get("unlinkedWriter"),
            )

    # ── Main loop ───────────────────────────────────────────────────────
    async def run_graph(
        self,
        graph: TaskGraph,
        *,
        max_concurrent: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute *graph* to completion (or until cancelled/deadline)."""
        if max_concurrent is not None and (type(max_concurrent) is not int or max_concurrent < 1):
            raise ValueError("max_concurrent must be a positive integer or None")
        # T121/D-010: freeze both limits for this run. Configuration changes
        # (settings or a replan) apply from the next session/run only.
        run_limit = self.dispatcher.capacity_limit()
        if max_concurrent is not None:
            run_limit = min(run_limit, max_concurrent)
        if graph.max_concurrent is not None:
            run_limit = min(run_limit, graph.max_concurrent)
        self._run_limit = max(1, run_limit)
        self._admission = session_admission(self.parent)
        self.graph = graph
        self._save(graph)
        self._emit_ready_and_blocked(graph)
        active: dict[str, asyncio.Task[TaskResult]] = self._active_handles
        attempts_by_task: dict[str, str] = {}
        cancel_registry: dict[str, asyncio.Task[Any]] = self._cancel_registry
        started_at = time.monotonic()
        try:
            while not self.stop_requested:
                if timeout is not None and time.monotonic() - started_at >= timeout:
                    # T116/T108 review fix: a graph deadline must keep each
                    # attempt's real effect state.  Cancel the handles and use
                    # the cancelled TaskResult (built from runtime evidence) so
                    # an attempt with no started effect is known/retryable and
                    # one with a started effect stays unknown.
                    cancelled_results = await self._cancel_active_with_results(
                        graph, active, cancel_registry,
                    )
                    for task_id, attempt_id in list(attempts_by_task.items()):
                        node = graph.task(task_id)
                        if node.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
                            continue
                        observed = cancelled_results.get(task_id)
                        if observed is not None and observed.cancelled:
                            result = TaskResult(
                                ok=False,
                                summary=observed.summary,
                                error_summary="Task graph deadline exceeded",
                                error_type="TimeoutError",
                                artifacts=observed.artifacts,
                                session_id=observed.session_id,
                                run_node_id=observed.run_node_id,
                                external_state=observed.external_state,
                                timed_out=True,
                                external_effects=observed.external_effects,
                            )
                        elif observed is not None and (observed.artifacts or observed.external_effects):
                            result = TaskResult(
                                ok=False,
                                summary=observed.summary,
                                error_summary="Task graph deadline exceeded",
                                error_type="TimeoutError",
                                artifacts=observed.artifacts,
                                session_id=observed.session_id,
                                run_node_id=observed.run_node_id,
                                external_state="unknown",
                                timed_out=True,
                                external_effects=observed.external_effects,
                            )
                        else:
                            # No evidence captured: missing evidence is never
                            # treated as "no effects".
                            result = TaskResult(
                                ok=False, error_summary="Task graph deadline exceeded",
                                error_type="TimeoutError", external_state="unknown",
                                timed_out=True,
                            )
                        outcome = self.scheduler.apply_result(graph, attempt_id, result)
                        if outcome.get("applied"):
                            self._emit_event("task_interrupted", graph, task_id, attempt_id,
                                             reason="timeout")
                    if self._admission is not None:
                        for attempt_id in list(attempts_by_task.values()):
                            self._admission.release(attempt_id)
                    attempts_by_task.clear()
                    for task in list(graph.tasks):
                        if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
                            self.scheduler.cancel_task(graph, task.task_id, reason="deadline_exceeded")
                    self._save(graph)
                    break
                paused_reason = (
                    self.dispatcher.dispatch_paused_reason()
                    if hasattr(self.dispatcher, "dispatch_paused_reason")
                    else self.policy.paused_reason()
                )
                if paused_reason is None and self._dispatch_paused == "RunCapacityExceeded":
                    # A full RunContext capacity is transient admission control:
                    # wait briefly with no active graph work, then let this loop
                    # retry the dispatch (the task is still pending).
                    if not active:
                        await asyncio.sleep(0.05)
                    self._dispatch_paused = None
                    self._dispatch_paused_emitted = False
                    paused_reason = None
                if paused_reason is not None:
                    if self._dispatch_paused != paused_reason:
                        self._dispatch_paused = paused_reason
                        self._dispatch_paused_emitted = True
                        self._emit_event("task_dispatch_paused", graph,
                                         reason=paused_reason, dispatchPaused=paused_reason)
                    if active:
                        wait_timeout: float | None = 0.1
                        if timeout is not None:
                            wait_timeout = max(0.0, min(0.1, timeout - (time.monotonic() - started_at)))
                        try:
                            await asyncio.wait(
                                set(active.values()), timeout=wait_timeout,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                        except asyncio.CancelledError:
                            raise
                        # Finish the active tasks before re-evaluating admission;
                        # OFF never cancels running children.
                        for task_id, handle in list(active.items()):
                            if not handle.done():
                                continue
                            active.pop(task_id, None)
                            attempt_id = attempts_by_task.get(task_id)
                            if attempt_id is None:
                                continue
                            if self._admission is not None:
                                self._admission.release(attempt_id)
                            try:
                                result = handle.result()
                            except asyncio.CancelledError:
                                result = TaskResult(ok=False, error_summary="Task cancelled",
                                                    error_type="CancelledError", external_state="unknown",
                                                    cancelled=True)
                            except Exception as exc:  # noqa: BLE001
                                result = TaskResult(ok=False, error_summary=str(exc) or exc.__class__.__name__,
                                                    error_type=exc.__class__.__name__, external_state="unknown")
                            self._finish_attempt(graph, task_id, attempt_id, result, attempts_by_task)
                        continue
                    # No active work and admission paused: wait for ON without
                    # failing tasks, retrying or mutating graph revision.
                    remaining: float | None = None
                    if timeout is not None:
                        remaining = max(0.0, timeout - (time.monotonic() - started_at))
                    await self.policy.wait_for_change(timeout=remaining)
                    continue
                if self._dispatch_paused is not None:
                    last_reason = self._dispatch_paused
                    self._dispatch_paused = None
                    self._dispatch_paused_emitted = False
                    self._emit_event("task_dispatch_resumed", graph,
                                     previousReason=last_reason, revision=graph.revision)
                self._emit_ready_and_blocked(graph)
                # T121/D-010: the session-wide limit is authoritative; a graph
                # may only lower it, never raise it.
                limit = self._run_limit
                session_active = self._admission.active_count()
                free = max(0, limit - session_active)
                budget_blocked = self.dispatcher.budget_blocks_dispatch()
                ready = self.scheduler.get_ready_tasks(
                    graph,
                    limit=max(0, free),
                    max_concurrent=0,
                    active_count=0,
                    budget_exhausted=budget_blocked,
                ) if not budget_blocked and free > 0 else []
                # T106: skip tasks whose provider/model is in a rate-limit
                # cooldown; a different provider is unaffected.
                now_ts = time.time()
                if ready:
                    cooldown_until = {node.task_id: self._cooldown_until(graph, node, now_ts)
                                      for node in ready}
                    ready = [node for node in ready if cooldown_until.get(node.task_id, 0.0) <= now_ts]
                # Never start more tasks than the configured runtime capacity.
                for node in ready:
                    if node.task_id in active or node.task_id in attempts_by_task:
                        continue
                    attempt_id = f"{graph.graph_id}-{node.task_id}-{uuid.uuid4().hex[:12]}"
                    self.scheduler.mark_dispatched(
                        graph, node.task_id, attempt_id=attempt_id, session_id=None,
                    )
                    attempts_by_task[node.task_id] = attempt_id
                    self._admission.acquire(attempt_id, graph.graph_id)
                    self._save(graph)
                    self._emit_event("task_started", graph, node.task_id, attempt_id)
                    if self.on_dispatch is not None:
                        try:
                            self.on_dispatch(graph.graph_id, node.task_id, attempt_id)
                        except Exception:
                            pass
                    dispatch_kwargs: dict[str, Any] = {}
                    worktree_cwd = getattr(graph, "worktree_path", None)
                    if worktree_cwd:
                        dispatch_kwargs["cwd"] = worktree_cwd
                    handle = asyncio.create_task(self.dispatcher.execute_task(
                        graph.task(node.task_id),
                        graph_id=graph.graph_id,
                        revision=graph.revision,
                        attempt_id=attempt_id,
                        store=self.store,
                        graph=graph,
                        cancel_registry=cancel_registry,
                        emit_events=False,
                        **dispatch_kwargs,
                    ))
                    active[node.task_id] = handle
                if not active:
                    if self.scheduler.is_finished(graph):
                        break
                    # T121 review fix: tasks may be ready but blocked only by
                    # the session-wide capacity held by spawn_subagent or
                    # another graph.  Wait for a free slot (no failure, no
                    # retry budget, no revision change) instead of raising a
                    # deadlock error.
                    if not budget_blocked and limit - self._admission.active_count() <= 0:
                        states = derived_states(graph)
                        waiting_ready = [
                            task.task_id for task in graph.tasks
                            if task.status is TaskStatus.PENDING
                            and states[task.task_id]["derived"] == "ready"
                        ]
                        if waiting_ready:
                            wait_slot = 0.05
                            if timeout is not None:
                                wait_slot = max(
                                    0.0,
                                    min(wait_slot, timeout - (time.monotonic() - started_at)),
                                )
                            await asyncio.sleep(wait_slot)
                            continue
                    if budget_blocked:
                        # Budget/deadline closed admission; remaining tasks are interrupted.
                        for task in list(graph.tasks):
                            if task.status in (TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
                                self.scheduler.cancel_task(graph, task.task_id, reason="budget_exceeded")
                        self._save(graph)
                        break
                    # A task in retry backoff is ready but not yet dispatchable:
                    # wait until the earliest retryNotBefore instead of failing.
                    states = derived_states(graph)
                    backoff_until = [
                        task.retry_not_before for task in graph.tasks
                        if task.status is TaskStatus.PENDING
                        and states[task.task_id]["derived"] == "ready"
                        and task.retry_not_before is not None
                    ]
                    if backoff_until:
                        sleep_for = max(0.0, min(backoff_until) - time.time())
                        if timeout is not None:
                            sleep_for = min(sleep_for, max(0.0, timeout - (time.monotonic() - started_at)))
                        if sleep_for > 0:
                            await asyncio.sleep(sleep_for)
                        continue
                    # T106: tasks blocked only by a provider rate-limit cooldown
                    # wait for the earliest deadline instead of deadlocking.
                    cooldown_until = [
                        self._cooldown_until(graph, task, time.time())
                        for task in graph.tasks
                        if task.status is TaskStatus.PENDING
                        and states[task.task_id]["derived"] == "ready"
                    ]
                    cooldown_until = [moment for moment in cooldown_until if moment > 0]
                    if cooldown_until:
                        sleep_for = max(0.0, min(cooldown_until) - time.time())
                        if timeout is not None:
                            sleep_for = min(sleep_for, max(0.0, timeout - (time.monotonic() - started_at)))
                        if sleep_for > 0:
                            await asyncio.sleep(sleep_for)
                        continue
                    # No runnable task and nothing active.  A graph that is
                    # logically finished (every remaining task terminal or
                    # permanently blocked) ends the run; anything else is a
                    # genuine deadlock and must stay a readable error.
                    if self.scheduler.is_finished(graph):
                        break
                    states = derived_states(graph)
                    pending = [task.task_id for task in graph.tasks
                               if task.status is TaskStatus.PENDING]
                    if pending:
                        raise RuntimeError(
                            "Task graph has no runnable task while not finished: "
                            + ", ".join(sorted(pending))
                        )
                    break
                wait_timeout: float | None = None
                if timeout is not None:
                    wait_timeout = max(0.0, timeout - (time.monotonic() - started_at))
                done, _ = await asyncio.wait(
                    set(active.values()), timeout=wait_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task_id, handle in list(active.items()):
                    if handle not in done:
                        continue
                    active.pop(task_id, None)
                    attempt_id = attempts_by_task.get(task_id)
                    if attempt_id is None:
                        continue
                    if self._admission is not None:
                        self._admission.release(attempt_id)
                    try:
                        result = handle.result()
                    except asyncio.CancelledError:
                        result = TaskResult(ok=False, error_summary="Task cancelled",
                                            error_type="CancelledError", external_state="unknown",
                                            cancelled=True)
                    except Exception as exc:  # noqa: BLE001
                        result = TaskResult(ok=False, error_summary=str(exc) or exc.__class__.__name__,
                                            error_type=exc.__class__.__name__, external_state="unknown")
                    self._finish_attempt(graph, task_id, attempt_id, result, attempts_by_task)
        finally:
            # Atomic slot release on every exit path (cancel, exception,
            # timeout, normal completion): no attempt may keep a session slot.
            if self._admission is not None:
                for attempt_id in list(attempts_by_task.values()):
                    self._admission.release(attempt_id)
            if active:
                await self._cancel_active(graph, active, cancel_registry)
                for task_id, attempt_id in list(attempts_by_task.items()):
                    node = graph.task(task_id)
                    if node.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT):
                        continue
                    cancelled = TaskResult(
                        ok=False, error_summary="Task graph run cancelled",
                        error_type="CancelledError", external_state="unknown", cancelled=True,
                    )
                    outcome = self.scheduler.apply_result(graph, attempt_id, cancelled)
                    if outcome.get("applied"):
                        self._emit_event("task_interrupted", graph, task_id, attempt_id,
                                         reason="cancelled")
                for task in list(graph.tasks):
                    if task.status is TaskStatus.PENDING:
                        self.scheduler.cancel_task(graph, task.task_id, reason="graph_cancelled")
            self._save(graph)
        states = derived_states(graph)
        return {
            **graph.to_summary(),
            "finished": self.scheduler.is_finished(graph),
            "outcome": graph_outcome(graph, states=states),
            "dispatchPaused": self._dispatch_paused,
            "policy": self.policy.snapshot().to_dict(),
            "states": states,
            "tasks": [task.to_dict() for task in graph.tasks],
            "dependencies": [dep.to_dict() for dep in graph.dependencies],
            "attempts": [attempt.to_dict() for attempt in graph.attempts],
        }

    async def _cancel_active(
        self,
        graph: TaskGraph,
        active: dict[str, asyncio.Task[TaskResult]],
        cancel_registry: dict[str, asyncio.Task[Any]],
    ) -> None:
        handles = list(active.values()) + [h for h in cancel_registry.values() if not h.done()]
        for handle in handles:
            if not handle.done():
                handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        active.clear()

    async def _cancel_active_with_results(
        self,
        graph: TaskGraph,
        active: dict[str, asyncio.Task[TaskResult]],
        cancel_registry: dict[str, asyncio.Task[Any]],
    ) -> dict[str, TaskResult]:
        """Cancel active handles and return their observed TaskResults."""
        by_task = dict(active)
        handles = list(active.values()) + [h for h in cancel_registry.values() if not h.done()]
        for handle in handles:
            if not handle.done():
                handle.cancel()
        if handles:
            await asyncio.gather(*handles, return_exceptions=True)
        results: dict[str, TaskResult] = {}
        for task_id, handle in by_task.items():
            if not handle.done() or handle.cancelled():
                continue
            try:
                value = handle.result()
            except Exception:
                continue
            if isinstance(value, TaskResult):
                results[task_id] = value
        active.clear()
        return results

    # ── Cancellation ────────────────────────────────────────────────────
    def cancel_task(self, graph: TaskGraph, task_id: str, *,
                    cancel_registry: dict[str, asyncio.Task[Any]] | None = None,
                    reason: str = "user_cancelled") -> bool:
        outcome = self.scheduler.cancel_task(graph, task_id, reason=reason)
        if outcome.get("cancelled"):
            registry = cancel_registry if cancel_registry is not None else self._cancel_registry
            latest_attempt = graph.latest_attempt_for(task_id)
            for attempt in graph.attempts_for(task_id):
                handle = registry.get(attempt.attempt_id)
                if handle is not None and not handle.done():
                    handle.cancel()
            self._save(graph)
            self._emit_event(
                "task_interrupted", graph, task_id,
                latest_attempt.attempt_id if latest_attempt is not None else None,
                reason=reason,
            )
        return bool(outcome.get("cancelled"))

    def mark_parent_input_waiting(self, attempt_id: str | None, request_id: str,
                                  *, waiting: bool) -> None:
        """Reflect WAITING_FOR_PARENT_INPUT on the live graph without new attempts."""
        graph = self.graph
        if graph is None or not attempt_id:
            return
        try:
            if waiting:
                outcome = self.scheduler.mark_waiting_for_parent_input(
                    graph, attempt_id, request_id=request_id,
                )
            else:
                outcome = self.scheduler.resume_from_parent_input(graph, attempt_id)
        except (KeyError, ValueError):
            return
        if outcome.get("applied"):
            self._save(graph)

    def cancel_live_task(self, graph_id: str, task_id: str, *, reason: str = "user_cancelled") -> bool:
        """Cancel a task on the currently running graph, if IDs match."""
        graph = self.graph
        if graph is None or graph.graph_id != graph_id:
            return False
        if task_id not in graph.task_map:
            raise KeyError(task_id)
        return self.cancel_task(graph, task_id, reason=reason)


def _expand_task_dependencies(task_id: Any, depends: Any, *, where: str) -> list[dict[str, Any]]:
    """Normalize one task's ``dependsOn`` into dependency entries.

    Accepts a single task id, a list of ids, or dicts carrying an optional
    ``condition``.  Shared by ``addTasks`` and ``updateTasks`` so both reach the
    same unknown-reference, duplicate-edge and cycle validation.

    Every entry names one predecessor of ``task_id`` (the stored edge is
    ``taskId -> dependsOn``), so a rewrite touches this task's incoming
    dependency edges and never the tasks that depend on it.
    """
    if isinstance(depends, str):
        depends = [depends]
    if not isinstance(depends, list):
        raise GraphValidationError(f"{where}.dependsOn must be a list")
    entries: list[dict[str, Any]] = []
    for dependency in depends:
        if isinstance(dependency, dict):
            entries.append({
                "taskId": task_id,
                "dependsOn": dependency.get("dependsOn", dependency.get("depends_on", dependency.get("id"))),
                "condition": dependency.get("condition", "success"),
            })
        else:
            entries.append({"taskId": task_id, "dependsOn": dependency})
    return entries


def apply_replan(
    graph: TaskGraph,
    *,
    add_tasks: list[dict[str, Any]] | None = None,
    remove_tasks: list[str] | None = None,
    update_tasks: list[dict[str, Any]] | None = None,
    dependencies: list[dict[str, Any]] | None = None,
) -> TaskGraph:
    """Build a validated replanned graph with an incremented revision.

    Active (running) and completed tasks, their dependencies and all recorded
    attempts are immutable; only pending/not-yet-started parts may change.

    ``updateTasks[].dependsOn`` replaces the predecessors of one pending task
    (its own ``taskId -> dependsOn`` edges) and only while that task has no
    attempt history (D-002); the edges of its dependents are never touched.
    """
    add_tasks = list(add_tasks or [])
    update_tasks = list(update_tasks or [])
    remove_tasks = list(remove_tasks or [])
    now = time.time()
    tasks = {task.task_id: task.to_dict() for task in graph.tasks}
    for task_id in remove_tasks:
        if task_id not in tasks:
            raise GraphValidationError(f"cannot remove unknown task {task_id}")
        old = graph.task(task_id)
        if old.status in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT, TaskStatus.COMPLETED):
            raise GraphValidationError(f"cannot remove active or completed task {task_id}")
        if any(attempt.task_id == task_id for attempt in graph.attempts):
            # Attempt history is immutable, so a task that already ran cannot be
            # removed from the graph (a validator error would only say "attempt
            # references unknown task").
            raise GraphValidationError(
                f"cannot remove task {task_id}: it has attempt history; keep it and add a new task"
            )
        tasks.pop(task_id)
    mapping = {"title": "title", "description": "description", "priority": "priority",
               "maxAttempts": "maxAttempts", "max_attempts": "maxAttempts",
               "preset": "preset", "model": "model", "tools": "tools",
               "mcpServers": "mcpServers", "mcp_servers": "mcpServers",
               "timeoutSec": "timeoutSec", "timeout_sec": "timeoutSec",
               "retryBackoffSec": "retryBackoffSec", "retry_backoff_sec": "retryBackoffSec"}
    # D-002: rewiring ``dependsOn`` is legal only for a task without attempt
    # history; those rewrites are collected here and validated as edges below,
    # so ``validate_replan`` rejects them with the history-protection reason.
    redependencies: dict[Any, Any] = {}
    seen_update_ids: set[Any] = set()
    for raw in update_tasks:
        if not isinstance(raw, dict):
            raise GraphValidationError("update_tasks entries must be objects")
        task_id = raw.get("id", raw.get("taskId"))
        if task_id not in tasks:
            raise GraphValidationError(f"cannot update unknown task {task_id}")
        if task_id in seen_update_ids:
            # One entry per task id, exactly like `duplicate task_id` for
            # add_tasks and `duplicate dependency edge` for dependencies:
            # silently merging two entries (or letting a second `dependsOn`
            # win) hides what the caller actually asked for.
            raise GraphValidationError(f"duplicate update_tasks entry for task {task_id}")
        seen_update_ids.add(task_id)
        if "taskId" in raw and raw.get("taskId") not in (None, task_id):
            raise GraphValidationError(f"update_tasks cannot change taskId {task_id}")
        unknown = sorted(set(raw) - {"id", "taskId", "dependsOn", "depends_on", *mapping})
        if unknown:
            raise GraphValidationError(
                f"update_tasks[{task_id}] has unsupported fields: {', '.join(unknown)}"
            )
        old = graph.task(task_id)
        if old.status in (TaskStatus.RUNNING, TaskStatus.WAITING_FOR_PARENT_INPUT, TaskStatus.COMPLETED):
            raise GraphValidationError(f"cannot update active or completed task {task_id}")
        merged = dict(tasks[task_id])
        for key, target in mapping.items():
            if key in raw:
                merged[target] = raw[key]
        merged["updatedAt"] = now
        # Status is never editable through replan; an existing terminal status
        # stays terminal (validate_replan also rejects any reset to pending).
        tasks[task_id] = merged
        if "dependsOn" in raw or "depends_on" in raw:
            redependencies[task_id] = raw.get("dependsOn", raw.get("depends_on"))
    dependencies = list(dependencies or [])
    next_order = max((task.get("order", 0) for task in tasks.values()), default=-1) + 1
    for offset, raw in enumerate(add_tasks):
        if not isinstance(raw, dict):
            raise GraphValidationError("add_tasks entries must be objects")
        task_id = raw.get("id", raw.get("taskId"))
        if task_id in tasks:
            raise GraphValidationError(f"duplicate task_id in replan: {task_id}")
        entry = {**raw, "order": raw.get("order", next_order + offset)}
        entry.setdefault("createdAt", now)
        entry["updatedAt"] = now
        node = TaskNode.from_dict({
            "taskId": task_id, "title": entry.get("title") or entry.get("description") or task_id,
            "description": entry.get("description", entry.get("prompt", "")),
            "priority": entry.get("priority", 0),
            "maxAttempts": entry.get("maxAttempts", entry.get("max_attempts", 1)),
            "preset": entry.get("preset"), "model": entry.get("model"),
            "tools": entry.get("tools"),
            "mcpServers": entry.get("mcpServers", entry.get("mcp_servers")),
            "timeoutSec": entry.get("timeoutSec", entry.get("timeout_sec")),
            "retryBackoffSec": entry.get("retryBackoffSec", entry.get("retry_backoff_sec", 0)),
            "order": entry["order"],
            "createdAt": entry["createdAt"], "updatedAt": now,
            "status": TaskStatus.PENDING.value,
        })
        tasks[node.task_id] = node.to_dict()
        depends = raw.get("dependsOn", raw.get("depends_on", raw.get("dependencies")))
        if depends:
            dependencies.extend(
                _expand_task_dependencies(task_id, depends, where=f"tasks[{task_id}]"))
    deps_by_edge: dict[tuple[str, str], TaskDependency] = {
        (dep.task_id, dep.depends_on): dep for dep in graph.dependencies
    }
    for task_id in remove_tasks:
        deps_by_edge = {edge: dep for edge, dep in deps_by_edge.items()
                        if edge[0] != task_id and edge[1] != task_id}
    for rewired_id, depends_value in redependencies.items():
        # `updateTasks.dependsOn` replaces this task's predecessors (its own
        # ``taskId -> dependsOn`` edges).  Edges belonging to tasks that depend
        # on it stay in place, and the replacements run through the same
        # validation as ``dependencies``.
        deps_by_edge = {edge: dep for edge, dep in deps_by_edge.items() if edge[0] != rewired_id}
        dependencies.extend(
            _expand_task_dependencies(rewired_id, depends_value, where=f"update_tasks[{rewired_id}]"))
    # Existing dependency edges on removed/updated nodes are validated below.
    seen_in_request: set[tuple[str, str]] = set()
    for index, raw in enumerate(dependencies or []):
        try:
            edges = dependency_edges(raw, index=index)
        except ValueError as exc:
            raise GraphValidationError(str(exc)) from exc
        for dep in edges:
            if dep.task_id not in tasks or dep.depends_on not in tasks:
                raise GraphValidationError(
                    f"unknown dependency reference: {dep.task_id} -> {dep.depends_on}"
                )
            edge = (dep.task_id, dep.depends_on)
            if edge in seen_in_request:
                # One edge per (task, dependency) pair, exactly like create and
                # validate_graph; silently keeping the last condition hid the
                # duplicate.
                raise GraphValidationError(
                    f"duplicate dependency edge: {dep.task_id} -> {dep.depends_on}"
                )
            seen_in_request.add(edge)
            existing = deps_by_edge.get(edge)
            if existing is not None:
                if existing.condition != dep.condition:
                    raise GraphValidationError(
                        "cannot change condition of existing dependency edge "
                        f"{dep.task_id} -> {dep.depends_on}: "
                        f"{existing.condition} -> {dep.condition}; clear the task's "
                        "predecessors with updateTasks.dependsOn: [] before adding "
                        "the edge with the new condition"
                    )
                # Re-declaring the same persisted edge with the same condition
                # is idempotent; it must not replace or reinterpret the edge.
                continue
            deps_by_edge[edge] = dep
    for edge in list(deps_by_edge):
        if edge[0] not in tasks or edge[1] not in tasks:
            raise GraphValidationError(f"unknown dependency reference: {edge[0]} -> {edge[1]}")
    ordered_tasks = sorted(tasks.values(), key=lambda item: (item.get("order", 0), item.get("taskId", "")))
    candidate = TaskGraph.from_dict({
        **graph.to_dict(),
        "revision": graph.revision + 1,
        "updatedAt": now,
        "tasks": ordered_tasks,
        "dependencies": [dep.to_dict() for dep in sorted(deps_by_edge.values(),
                                                         key=lambda d: (d.task_id, d.depends_on))],
    })
    validate_replan(graph, candidate)
    return candidate


__all__ = ["TaskGraphExecutor", "apply_replan"]
