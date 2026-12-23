"""Read/write facade over the durable Task DAG used by RPC, TUI and tools."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any

from one.core.task_graph import TaskGraph, build_graph
from one.core.task_graph_metrics import graph_diagnostics
from one.core.task_graph_scheduler import GraphScheduler
from one.core.task_graph_store import TaskGraphStore
from one.core.task_graph_validator import derived_states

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
    return {"available": True, **graph.to_summary(),
            "states": states,
            "metrics": graph_diagnostics(graph, states=states)}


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
            "nextOffset": None,
        }
    states = derived_states(graph)
    attempts_by_task: dict[str, list[dict[str, Any]]] = {}
    for attempt in graph.attempts:
        attempts_by_task.setdefault(attempt.task_id, []).append(attempt.to_dict())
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
        task_rows.append(row)
    dependencies = [dep.to_dict() for dep in graph.dependencies][:MAX_GRAPH_DEPENDENCY_PAGE]
    return {
        "available": True, **metadata, "stale": False,
        "offset": offset, "limit": limit, "totalTasks": len(graph.tasks),
        "nextOffset": offset + limit if offset + limit < len(graph.tasks) else None,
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
) -> TaskGraph:
    if not isinstance(tasks, list) or not tasks:
        raise ValueError("tasks must be a non-empty list")
    graph = build_graph(
        str(getattr(session, "session_id", "") or "session"),
        tasks, title=title, graph_id=graph_id, dependencies=dependencies,
    )
    store = _store(session, create=True)
    if store is not None:
        store.save_graph(graph)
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

    The response separates the three stages truthfully (T050): ``accepted`` means
    the request was validated and persisted, ``scheduled`` means an execution
    run owns the graph, and ``dispatched`` means a brand-new ``TaskAttempt`` was
    actually created for this task.  A resume never claims a dispatch that did
    not happen.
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
    if resume_id is not None:
        existing = store.get_resume(graph_id, resume_id)
        if existing is not None:
            if existing["taskId"] != task_id:
                raise ValueError(
                    f"resumeId {resume_id} is already bound to task {existing['taskId']}"
                )
            from one.core.task_graph_execution_manager import execution_manager

            running = execution_manager(session).is_running(graph_id)
            return {
                "accepted": True, "idempotent": True, "graphId": graph_id,
                "taskId": existing["taskId"], "resumeId": resume_id,
                "reason": "already_recorded", "willDispatch": False,
                "scheduled": running, "dispatched": False,
            }
    executor = getattr(session, "_task_graph_executor", None)
    live_graph = getattr(executor, "graph", None) if executor is not None else None
    target_live = live_graph is not None and live_graph.graph_id == graph_id
    graph = live_graph if target_live else store.load_graph(graph_id)
    if graph is None:
        raise KeyError(f"Unknown graph_id: {graph_id}")
    if task_id not in graph.task_map:
        raise KeyError(f"Unknown task_id: {task_id}")
    from one.core.task_graph_execution_manager import execution_manager

    manager = execution_manager(session)
    scheduler = GraphScheduler()
    previous_attempt = graph.latest_attempt_for(task_id)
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
    if target_live:
        executor._save(graph)  # noqa: SLF001
        emit = getattr(executor, "_emit_event", None)
        if callable(emit):
            emit("task_resumed", graph, task_id,
                 previousAttemptId=previous_attempt_id or None,
                 resumeId=resume_id)
    else:
        # Non-live resume: announce the accepted resume on the session channel
        # (the new run emits its own task_* lifecycle events).
        emit = getattr(session, "_emit", None)
        if callable(emit):
            try:
                emit({"type": "task_resumed", "graphId": graph_id, "revision": graph.revision,
                      "taskId": task_id, "resumeId": resume_id,
                      "previousAttemptId": previous_attempt_id or None})
            except Exception:
                pass
    if not target_live and resume_id is not None:
        # P9-003: the idempotency key and the resumed snapshot commit together.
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
    else:
        store.save_graph(graph)

    # P9-001 / ADR-007: the persisted graph is not execution.  Ask the
    # session-owned manager to start (or reuse) a real run and report whether
    # the resumed task actually received a new attempt.
    if resume_id is not None and not target_live:
        # The graph object must match what was persisted (revision included).
        persisted = store.load_graph(graph_id)
        if persisted is not None:
            graph = persisted
    outcome_run: dict[str, Any] = {"scheduled": False, "dispatched": False}
    if resume_id is None or target_live:
        # Live executor keeps polling the same graph object; no new run needed.
        outcome_run = {
            "scheduled": True if target_live else manager.is_running(graph_id),
            "dispatched": bool(target_live),
        }
    try:
        from one.core.task_graph_execution_manager import execution_manager

        manager = execution_manager(session)
        if not target_live:
            outcome_run = await manager.start(graph, await_dispatch=True)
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
    "graph_summary", "load_task_graph", "resume_task", "save_task_graph",
]
