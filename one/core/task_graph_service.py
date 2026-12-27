"""Read/write facade over the durable Task DAG used by RPC, TUI and tools."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from datetime import UTC
from typing import Any

from one.core.task_graph import TaskGraph, attempt_counters, build_graph
from one.core.task_graph_metrics import graph_diagnostics
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states, graph_is_finished, graph_outcome

MAX_GRAPH_PAGE_SIZE = 50
MAX_GRAPH_DEPENDENCY_PAGE = 200


def _store(session: Any, *, create: bool = False) -> TaskGraphStore | None:
    manager = getattr(session, "session_manager", None)
    if manager is None or not hasattr(manager, "task_graph_store"):
        return None
    try:
        return manager.task_graph_store(create=create)
    except ValueError:
        return None


def _validate_page(offset: Any, limit: Any) -> tuple[int, int]:
    if type(offset) is not int or offset < 0:
        raise ValueError("offset must be a non-negative integer")
    if type(limit) is not int or not 1 <= limit <= MAX_GRAPH_PAGE_SIZE:
        raise ValueError(f"limit must be an integer between 1 and {MAX_GRAPH_PAGE_SIZE}")
    return offset, limit


def _utc_iso(timestamp: float | None) -> str | None:
    """Runtime-formatted UTC ISO timestamp (never text from a child, T086)."""
    if timestamp is None:
        return None
    from datetime import datetime

    return datetime.fromtimestamp(float(timestamp), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def graph_summary(session: Any, graph_id: str | None = None) -> dict[str, Any]:
    """Return metadata for one or the latest persisted graph (no task rows)."""
    if graph_id is not None and (not isinstance(graph_id, str) or not graph_id):
        raise ValueError("graph_id must be a non-empty string or None")
    store = _store(session)
    if store is None:
        return {"available": False}
    graph = store.load_graph(graph_id)
    if graph is None:
        return {"available": False}
    states = derived_states(graph)
    from one.core.task_dispatcher import capacity_diagnostics

    diagnostics: dict[str, Any] = {
        "available": True, **graph.to_summary(),
        "states": states,
        "finished": graph_is_finished(graph, states=states),
        "outcome": graph_outcome(graph, states=states),
        "resolutions": [item.to_dict() for item in graph.resolutions],
        "metrics": graph_diagnostics(graph, states=states),
    }
    # T092: report configured/run/effective subagent concurrency and the
    # reload contract alongside the graph summary (additive field).
    capacity = capacity_diagnostics(session)
    if capacity:
        capacity = dict(capacity)
        from one.core.task_dispatcher import session_admission

        admission = session_admission(session)
        active_children = admission.active_count()
        graph_limit = graph.max_concurrent
        effective_graph = capacity.get("effectiveMaxConcurrent")
        if graph_limit is not None and isinstance(effective_graph, int):
            effective_graph = min(effective_graph, graph_limit)
        capacity.update({
            "graphMaxConcurrent": graph_limit,
            "activeChildren": active_children,
            "sessionActiveChildren": active_children,
            "graphActiveChildren": admission.active_count(graph.graph_id),
            "effectiveGraphMaxConcurrent": effective_graph,
        })
        diagnostics["capacity"] = capacity
    return diagnostics


def graph_page(
    session: Any,
    graph_id: str | None = None,
    offset: int = 0,
    limit: int = MAX_GRAPH_PAGE_SIZE,
    *,
    revision: int | None = None,
) -> dict[str, Any]:
    """Return a bounded, read-only page of tasks, dependencies and attempts."""
    offset, limit = _validate_page(offset, limit)
    if revision is not None and type(revision) is not int:
        raise ValueError("revision must be an integer or None")
    store = _store(session)
    if store is None:
        return {"available": False}
    graph = store.load_graph(graph_id)
    if graph is None:
        return {"available": False}
    current_revision = graph.revision
    metadata = graph.to_summary()
    if revision is not None and revision != current_revision:
        return {
            "available": True, **metadata, "stale": True,
            "requestedRevision": revision, "tasks": [], "dependencies": [],
            "attempts": [], "offset": offset, "totalTasks": len(graph.tasks),
            "nextOffset": None, "truncated": False, "hasMore": False,
            "dependenciesTruncated": False, "totalDependencies": len(graph.dependencies),
        }
    states = derived_states(graph)
    attempts_by_task: dict[str, list[dict[str, Any]]] = {}
    for attempt in graph.attempts:
        row = attempt.to_dict()
        row["startedAtUtc"] = _utc_iso(attempt.started_at)
        row["endedAtUtc"] = _utc_iso(attempt.ended_at)
        # T107: artifact observation time is exposed as ISO 8601 UTC alongside
        # the runtime attempt timestamps (the authoritative time source).
        for artifact in row.get("artifacts") or []:
            if isinstance(artifact, dict):
                artifact["observedAtUtc"] = _utc_iso(artifact.get("observedAt"))
        attempts_by_task.setdefault(attempt.task_id, []).append(row)
    tasks = graph.tasks[offset:offset + limit]
    task_rows: list[dict[str, Any]] = []
    for task in tasks:
        row = task.to_dict()
        state = states.get(task.task_id, {})
        row["derived"] = state.get("derived")
        row["derivedReason"] = state.get("reason")
        row["dependencies"] = state.get("dependencies", [])
        row["dependents"] = state.get("dependents", [])
        row["attempts"] = attempts_by_task.get(task.task_id, [])
        # T094: consistent attempt counters on every task row. Admission
        # refusals never consume the retry budget.
        row.update(attempt_counters(graph, task.task_id))
        task_rows.append(row)
    all_dependencies = [dep.to_dict() for dep in graph.dependencies]
    dependencies = all_dependencies[:MAX_GRAPH_DEPENDENCY_PAGE]
    next_offset = offset + limit if offset + limit < len(graph.tasks) else None
    return {
        "available": True, **metadata, "stale": False,
        "finished": graph_is_finished(graph, states=states),
        "outcome": graph_outcome(graph, states=states),
        "resolutions": [item.to_dict() for item in graph.resolutions],
        "offset": offset, "limit": limit, "totalTasks": len(graph.tasks),
        # T096: explicit page indicators, not only nextOffset.
        "nextOffset": next_offset,
        "truncated": next_offset is not None,
        "hasMore": next_offset is not None,
        "dependenciesTruncated": len(all_dependencies) > MAX_GRAPH_DEPENDENCY_PAGE,
        "totalDependencies": len(all_dependencies),
        "tasks": task_rows, "dependencies": dependencies,
        "states": states,
    }


def create_task_graph(
    session: Any,
    tasks: list[dict[str, Any]],
    *,
    title: str = "",
    graph_id: str | None = None,
    dependencies: list[dict[str, Any]] | None = None,
    execute: bool = True,
    max_concurrent: int | None = None,
    worktree: bool = False,
) -> TaskGraph:
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("tasks must be a non-empty list")
    # T119 review fix: validate the graph and every task BEFORE creating a
    # worktree, so an invalid plan never leaves an orphan directory behind.
    graph = build_graph(
        str(getattr(session, "session_id", "") or "session"), tasks,
        title=title, graph_id=graph_id, dependencies=dependencies,
        auto_execute=execute, max_concurrent=max_concurrent,
    )
    from one.core.task_dispatcher import validate_task_spec

    for index, task in enumerate(graph.tasks):
        validate_task_spec(session, task, index=index)
    worktree_path: str | None = None
    worktree_cwd: str | None = None
    if worktree:
        from one.core.task_graph_worktree import (
            WorktreeError,
            create_graph_worktree,
            remove_graph_worktree,
        )

        cwd = str(getattr(getattr(session, "session_manager", None), "cwd", "") or "")
        if not cwd:
            raise ValueError("worktree isolation requires a session working directory")
        try:
            info = create_graph_worktree(cwd, graph.graph_id)
        except WorktreeError as exc:
            raise ValueError(str(exc)) from exc
        worktree_path = info["worktreePath"]
        worktree_cwd = cwd
        graph.base_commit = info["baseCommit"]
        graph.worktree_path = info["worktreePath"]
        graph.worktree_id = info["worktreeId"]
        graph.start_dirty = tuple(info["startDirty"])
    try:
        store = _store(session, create=True)
        if store is not None:
            store.save_graph(graph)
    except Exception:
        # Only the directory created by THIS operation is cleaned up; the
        # original error is re-raised even if cleanup itself fails.
        if worktree_path is not None and worktree_cwd is not None:
            try:
                remove_graph_worktree(worktree_cwd, worktree_path)
            except Exception:
                pass
        raise
    return graph


def load_task_graph(session: Any, graph_id: str | None = None) -> TaskGraph | None:
    store = _store(session)
    if store is None:
        return None
    return store.load_graph(graph_id)


def save_task_graph(session: Any, graph: TaskGraph) -> None:
    store = _store(session, create=True)
    if store is not None:
        store.save_graph(graph)


def cancel_task(session: Any, graph_id: str, task_id: str) -> dict[str, Any]:
    """Cancel a live task attempt or a persisted unfinished logical task."""
    if not isinstance(graph_id, str) or not graph_id:
        raise ValueError("graph_id must be a non-empty string")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    executor = getattr(session, "_task_graph_executor", None)
    if executor is not None:
        live_graph = getattr(executor, "graph", None)
        if live_graph is not None and live_graph.graph_id == graph_id:
            if task_id not in live_graph.task_map:
                raise KeyError(f"Unknown task_id: {task_id}")
            accepted = executor.cancel_live_task(graph_id, task_id, reason="user_cancelled")
            if accepted:
                # Also cancel the matching RunContext subtree, if any.
                attempt = live_graph.latest_attempt_for(task_id)
                context = getattr(session, "_run_context", None)
                if attempt is not None and attempt.run_node_id and context is not None:
                    try:
                        context.cancel_tasks_subtree(attempt.run_node_id, "user_cancelled")
                    except Exception:
                        pass
                return {"accepted": True, "graphId": graph_id, "taskId": task_id}
            # Task already terminal on the live graph: fall through so the
            # persisted snapshot yields the same authoritative answer.
    store = _store(session)
    if store is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    graph = store.load_graph(graph_id)
    if graph is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    if task_id not in graph.task_map:
        raise KeyError(f"Unknown task_id: {task_id}")
    scheduler = GraphScheduler()
    outcome = scheduler.cancel_task(graph, task_id, reason="user_cancelled")
    if outcome.get("cancelled"):
        store.save_graph(graph)
    return {"accepted": bool(outcome.get("cancelled")), "graphId": graph_id, "taskId": task_id}


def execution_state(session: Any, graph: Any) -> dict[str, Any]:
    """Describe the execution state of one graph with a closed value set.

    ``executionState`` is one of ``running``, ``idle_with_ready_tasks``,
    ``waiting_dependencies`` and ``finished``.  ``readyCount`` describes
    schedulability, never that work already started (L1/T081).
    """
    from one.core.task_graph_execution_manager import execution_manager

    manager = execution_manager(session)
    states = derived_states(graph)
    ready = [task_id for task_id, item in states.items() if item["derived"] == "ready"]
    running = manager.is_running(graph.graph_id)
    if running:
        state = "running"
    elif ready:
        state = "idle_with_ready_tasks"
    elif all(item["derived"] in ("completed", "failed", "cancelled", "interrupted",
                                 "blocked_by_failure", "blocked_by_interrupted", "blocked_by_condition")
             for item in states.values()):
        state = "finished"
    else:
        state = "waiting_dependencies"
    from one.core.task_graph_scheduler import GraphScheduler

    return {
        "executionState": state,
        "readyCount": len(ready),
        "running": running,
        "finished": bool(GraphScheduler().is_finished(graph)),
    }


async def replan_and_resume(
    session: Any, graph: Any, *, previous: Any = None, execute: bool = True,
) -> dict[str, Any]:
    """Replan visibility + truthful execution report (L1/T079/T081).

    The graph snapshot was already validated and persisted by the caller.  A
    live run adopts the new revision in place; otherwise a new run is started
    only when there is ``ready`` work and ``SubagentPolicy`` admits it.  A graph
    with no ready work never starts an empty run.
    """
    from one.core.task_graph_execution_manager import execution_manager

    manager = execution_manager(session)
    info = execution_state(session, graph)
    result: dict[str, Any] = {
        "scheduled": False, "dispatched": False,
        "readyCount": info["readyCount"], "finished": info["finished"],
        "executionState": info["executionState"],
    }
    if not execute:
        result["reason"] = "execute_false"
        return result
    if previous is not None and manager.apply_replan(previous, graph):
        result["scheduled"] = True
        result["executionState"] = "running"
        return result
    if result["readyCount"] == 0:
        result["reason"] = "no_ready_tasks"
        return result
    # New work: let the manager start a run and report whether it dispatched.
    ready_ids = [task_id for task_id, item in derived_states(graph).items()
                 if item["derived"] == "ready"]
    baseline = {attempt.attempt_id for task_id in ready_ids
                for attempt in graph.attempts_for(task_id)}
    target = ready_ids[0]
    outcome = await manager.start(
        graph, target_task_id=target, baseline=baseline, await_dispatch=True,
    )
    result.update({
        "scheduled": bool(outcome.get("scheduled")),
        "dispatched": bool(outcome.get("dispatched")),
    })
    if outcome.get("reason"):
        result["reason"] = outcome["reason"]
    # Recompute after the bounded wait: the run may still be progressing.
    final = execution_state(session, graph)
    result["executionState"] = final["executionState"]
    result["finished"] = final["finished"]
    return result


async def resume_task(
    session: Any,
    graph_id: str,
    task_id: str,
    *,
    resume_id: str | None = None,
) -> dict[str, Any]:
    """Explicitly resume a safely-interrupted/failed logical task.

    Refuses ``external_state == "unknown"`` (never auto-resumed); the same
    ``resumeId`` is idempotent, and the next dispatch creates a new attempt.

    The response separates the three stages truthfully (T050/T067): ``accepted``
    means the request was validated and persisted, ``scheduled`` means an
    execution run owns the graph, and ``dispatched`` means a brand-new
    ``TaskAttempt`` was actually created for *this* task.  A dispatch of another
    task, the end of a run without dispatch and the mere presence of a live
    executor never produce ``dispatched: true``.
    """
    if not isinstance(graph_id, str) or not graph_id:
        raise ValueError("graph_id must be a non-empty string")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    if resume_id is not None and (not isinstance(resume_id, str) or not resume_id or len(resume_id) > 128):
        raise ValueError("resume_id must be a non-empty string of at most 128 chars")
    store = _store(session)
    if store is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    from one.core.task_graph_execution_manager import execution_manager

    manager = execution_manager(session)
    if resume_id is not None:
        existing = store.get_resume(graph_id, resume_id)
        if existing is not None:
            if existing["taskId"] != task_id:
                raise ValueError(
                    f"resumeId {resume_id} is already bound to task {existing['taskId']}"
                )
            return {
                "accepted": True, "idempotent": True, "graphId": graph_id,
                "taskId": existing["taskId"], "resumeId": resume_id,
                "reason": "already_recorded", "willDispatch": False,
                "scheduled": manager.is_running(graph_id), "dispatched": False,
            }
    live_graph = manager.active_graph(graph_id)
    target_live = live_graph is not None
    graph = live_graph if target_live else store.load_graph(graph_id)
    if graph is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    if task_id not in graph.task_map:
        raise KeyError(f"Unknown task_id: {task_id}")

    scheduler = GraphScheduler()
    previous_attempt = graph.latest_attempt_for(task_id)
    baseline = {attempt.attempt_id for attempt in graph.attempts_for(task_id)}
    outcome = scheduler.resume_task(graph, task_id, resume_id=resume_id)
    if not outcome.get("applied"):
        return {
            "accepted": False, "idempotent": bool(outcome.get("idempotent")),
            "graphId": graph_id, "taskId": task_id, "resumeId": resume_id,
            "reason": outcome.get("reason", "not_resumable"),
            "status": outcome.get("status"),
            "willDispatch": False, "scheduled": False, "dispatched": False,
        }
    previous_attempt_id = previous_attempt.attempt_id if previous_attempt is not None else ""
    # P9-003 / T071: the idempotency key and the resumed snapshot are committed
    # together on every resume path, including a live executor.
    if resume_id is not None:
        stored = store.resume_and_save(
            resume_id, graph_id, task_id, previous_attempt_id, graph,
        )
        if stored.get("idempotent") and not stored.get("repaired"):
            return {
                "accepted": True, "idempotent": True, "graphId": graph_id,
                "taskId": task_id, "resumeId": resume_id,
                "reason": "already_recorded", "status": graph.task(task_id).status.value,
                "willDispatch": False, "scheduled": manager.is_running(graph_id),
                "dispatched": False,
            }
    elif target_live:
        executor = manager.executor_for(graph_id)
        if executor is not None:
            executor._save(graph)  # noqa: SLF001
    else:
        store.save_graph(graph)

    emit = getattr(session, "_emit", None)
    if callable(emit):
        try:
            emit({"type": "task_resumed", "graphId": graph_id, "revision": graph.revision,
                  "taskId": task_id, "resumeId": resume_id,
                  "previousAttemptId": previous_attempt_id or None})
        except Exception:
            pass

    try:
        outcome_run = await manager.start(
            graph, target_task_id=task_id, baseline=baseline,
            resume_id=resume_id, await_dispatch=True,
        )
    except Exception as exc:  # noqa: BLE001 - resume stays accepted, never false dispatch
        outcome_run = {"scheduled": False, "dispatched": False,
                       "reason": f"execution_manager_unavailable:{exc.__class__.__name__}"}
    scheduled = bool(outcome_run.get("scheduled"))
    dispatched = bool(outcome_run.get("dispatched"))
    result = {
        "accepted": True, "idempotent": False, "graphId": graph_id, "taskId": task_id,
        "resumeId": resume_id, "status": graph.task(task_id).status.value,
        "maxAttempts": graph.task(task_id).max_attempts,
        "scheduled": scheduled, "dispatched": dispatched,
        # Legacy field kept additive: it now mirrors actual scheduling instead
        # of claiming a dispatch that may not have happened.
        "willDispatch": scheduled,
    }
    reason = outcome_run.get("reason")
    if reason:
        result["reason"] = reason
    return result


__all__ = [
    "MAX_GRAPH_PAGE_SIZE", "cancel_task", "create_task_graph", "graph_page",
    "graph_summary", "load_task_graph", "resolve_task", "resume_task", "save_task_graph",
]


async def resolve_task(
    session: Any,
    graph_id: str,
    task_id: str,
    attempt_id: str,
    decision: str,
    *,
    evidence: str = "",
    author: str = "main",
    resolution_id: str | None = None,
) -> dict[str, Any]:
    """T113/D-001: durably resolve an attempt with unknown external state.

    Records the decision (closed set) with graphId/taskId/attemptId/author/
    evidence in the graph snapshot, so the pending question is auditable.
    Never dispatches a new attempt and never consumes ``maxAttempts``;
    resuming or retrying is a separate operation.
    """
    if not isinstance(graph_id, str) or not graph_id:
        raise ValueError("graph_id must be a non-empty string")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("task_id must be a non-empty string")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise ValueError("attempt_id must be a non-empty string")
    from one.core.task_graph import RESOLUTION_DECISIONS

    if decision not in RESOLUTION_DECISIONS:
        allowed = ", ".join(sorted(RESOLUTION_DECISIONS))
        raise ValueError(f"decision must be one of: {allowed}")
    store = _store(session)
    if store is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    graph = store.load_graph(graph_id)
    if graph is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    if task_id not in graph.task_map:
        raise KeyError(f"Unknown task_id: {task_id}")
    outcome = GraphScheduler().resolve_task(
        graph, task_id, attempt_id, decision,
        author=author, evidence=evidence, resolution_id=resolution_id,
    )
    if outcome.get("applied"):
        store.save_graph(graph)
        emit = getattr(session, "_emit", None)
        if callable(emit):
            try:
                emit({
                    "type": "task_resolved", "graphId": graph_id,
                    "revision": graph.revision, "taskId": task_id,
                    "attemptId": attempt_id, "resolutionId": outcome["resolutionId"],
                    "decision": decision, "unblocks": outcome["unblocks"],
                    "author": author,
                })
            except Exception:
                pass
    return {"graphId": graph_id, **outcome}
