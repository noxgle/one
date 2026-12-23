"""Endpointy HTTP v1 dla execution tree i Task DAG (czytają ONE przez RPC).

FONE nie przechowuje ani nie oblicza własnej kopii zależności: wszystkie
odpowiedzi pochodzą z ``one --mode rpc`` (``run_history_page`` dla
historycznych runów, ``get_task_graph``/``get_task_graph_page`` dla grafu).
Brak opcjonalnych capability zwraca jawny ``feature_unavailable`` (503), a nie
udaje pustego grafu.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import StreamingResponse

from .errors import (
    CODE_CONFLICT,
    CODE_NOT_FOUND,
    CODE_TIMEOUT,
    CODE_UPSTREAM_ERROR,
    CODE_VALIDATION,
    CODE_WORKER_UNAVAILABLE,
    ApiError,
)
from .models import (
    ExecutionTreeResponse,
    TaskCancelResponse,
    TaskGraphResponse,
    TaskResumeResponse,
)
from .sessions import SessionNotFoundError, SessionRegistry
from .worker import (
    ControlCommandError,
    GraphFeatureUnavailable,
    WorkerDeadError,
    WorkerNotRunningError,
)

if TYPE_CHECKING:
    from .jobs import JobManager
    from .worker import SessionWorker

CODE_FEATURE_UNAVAILABLE = "feature_unavailable"


def _map_error(exc: Exception) -> ApiError:
    if isinstance(exc, GraphFeatureUnavailable):
        return ApiError(503, CODE_FEATURE_UNAVAILABLE, str(exc))
    if isinstance(exc, WorkerDeadError):
        return ApiError(409, CODE_WORKER_UNAVAILABLE, str(exc))
    if isinstance(exc, WorkerNotRunningError):
        return ApiError(409, CODE_CONFLICT, str(exc))
    if isinstance(exc, TimeoutError):
        return ApiError(504, CODE_TIMEOUT, str(exc))
    if isinstance(exc, ControlCommandError):
        return ApiError(502, CODE_UPSTREAM_ERROR, str(exc))
    if isinstance(exc, (ValueError, TypeError)):
        return ApiError(422, CODE_VALIDATION, str(exc))
    raise exc


def build_graphs_router(
    registry: SessionRegistry,
    *,
    job_manager: JobManager,
    get_worker: Callable[[str], SessionWorker | None],
) -> APIRouter:
    """Zbuduj router graph API. Workery są stubowalne w testach."""
    router = APIRouter(prefix="/v1", tags=["graphs"])

    def _job(job_id: str):
        job = job_manager.job_for_graph(job_id)
        if job is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Job not found: {job_id}")
        return job

    def _worker_for_session(session_id: str) -> SessionWorker:
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")
        worker = get_worker(session_id)
        if worker is not None:
            return worker
        # Read-only/historical graph endpoints must stay usable after worker
        # eviction: lazily recreate the worker handle (no process is spawned
        # until a command actually needs it).
        try:
            return job_manager.get_or_create_worker(session_id)
        except SessionNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}") from exc

    @router.get("/jobs/{job_id}/execution-tree", response_model=ExecutionTreeResponse,
                response_model_exclude_none=True)
    async def job_execution_tree(
        job_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=100),
    ) -> dict[str, Any]:
        job = _job(job_id)
        worker = _worker_for_session(job.session_id)
        try:
            if job.one_run_id:
                data = await worker.run_history_page(job.one_run_id, offset, limit)
            else:
                data = await worker.run_tree_page(offset, limit)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        run_id = job.one_run_id or data.get("runId")
        return {**data, "job_id": job.job_id, "run_id": run_id}

    @router.get("/runs/{run_id}/execution-tree", response_model=ExecutionTreeResponse,
                response_model_exclude_none=True)
    async def run_execution_tree(
        run_id: str,
        session_id: str | None = Query(None),
        offset: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=100),
    ) -> dict[str, Any]:
        if not run_id:
            raise ApiError(422, CODE_VALIDATION, "run_id is required")
        if session_id is None:
            raise ApiError(422, CODE_VALIDATION, "session_id query parameter is required")
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")
        worker = _worker_for_session(session_id)
        try:
            data = await worker.run_history_page(run_id, offset, limit)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return {**data, "run_id": run_id}

    @router.get("/jobs/{job_id}/task-graph", response_model=TaskGraphResponse,
                response_model_exclude_none=True)
    async def job_task_graph(
        job_id: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=50),
    ) -> dict[str, Any]:
        job = _job(job_id)
        worker = _worker_for_session(job.session_id)
        try:
            data = await worker.get_task_graph_page(job.graph_id, offset, limit)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        # Keep FONE's session id in `session_id` and preserve ONE's session id
        # from the snapshot under `one_session_id` instead of overwriting it.
        return {**data, "one_session_id": data.get("session_id"), "session_id": job.session_id}

    @router.get("/runs/{run_id}/task-graph", response_model=TaskGraphResponse,
                response_model_exclude_none=True)
    async def run_task_graph(
        run_id: str,
        session_id: str | None = Query(None),
        graph_id: str | None = Query(None),
        offset: int = Query(0, ge=0),
        limit: int = Query(20, ge=1, le=50),
        revision: int | None = Query(None),
    ) -> dict[str, Any]:
        if not run_id:
            raise ApiError(422, CODE_VALIDATION, "run_id is required")
        if session_id is None:
            raise ApiError(422, CODE_VALIDATION, "session_id query parameter is required")
        worker = _worker_for_session(session_id)
        try:
            data = await worker.get_task_graph_page(graph_id, offset, limit, revision)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return {**data, "one_session_id": data.get("session_id"), "session_id": session_id}

    @router.post("/runs/{run_id}/tasks/{task_id}/cancel", response_model=TaskCancelResponse)
    async def cancel_run_task(
        run_id: str,
        task_id: str = Path(..., min_length=1),
        session_id: str | None = Query(None),
        graph_id: str | None = Query(None),
    ) -> dict[str, Any]:
        if not run_id:
            raise ApiError(422, CODE_VALIDATION, "run_id is required")
        if session_id is None:
            raise ApiError(422, CODE_VALIDATION, "session_id query parameter is required")
        if not graph_id:
            raise ApiError(422, CODE_VALIDATION, "graph_id query parameter is required")
        worker = _worker_for_session(session_id)
        try:
            result = await worker.cancel_task(graph_id, task_id)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        if isinstance(result, dict) and result.get("accepted") is False:
            raise ApiError(409, CODE_CONFLICT, f"Task is already terminal: {task_id}")
        return {**result, "run_id": run_id}

    @router.post("/runs/{run_id}/tasks/{task_id}/resume", response_model=TaskResumeResponse)
    async def resume_run_task(
        run_id: str,
        task_id: str = Path(..., min_length=1),
        session_id: str | None = Query(None),
        graph_id: str | None = Query(None),
        resume_id: str | None = Query(None),
    ) -> dict[str, Any]:
        """Delegate an explicit, idempotent task resume to ONE.

        Unknown external state is refused by ONE (``accepted: false``, HTTP 409);
        the same ``resume_id`` is idempotent.  FONE stores no graph state.
        """
        if not run_id:
            raise ApiError(422, CODE_VALIDATION, "run_id is required")
        if session_id is None:
            raise ApiError(422, CODE_VALIDATION, "session_id query parameter is required")
        if not graph_id:
            raise ApiError(422, CODE_VALIDATION, "graph_id query parameter is required")
        worker = _worker_for_session(session_id)
        try:
            result = await worker.resume_task(graph_id, task_id, resume_id)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        if isinstance(result, dict) and result.get("accepted") is False:
            reason = str(result.get("reason") or "not_resumable")
            raise ApiError(409, CODE_CONFLICT, f"Task cannot be resumed: {reason}")
        return {**result, "run_id": run_id}

    @router.get("/jobs/{job_id}/events")
    async def job_events_stream(
        request: Request,
        job_id: str,
        after_seq: int = Query(0, ge=0),
        types: str | None = Query(None, description="Comma-separated event types filter"),
        max_seconds: float = Query(30.0, ge=0.1, le=300.0),
    ) -> StreamingResponse:
        """Optional SSE stream of persisted/live job events (no worker RPC/lock).

        Replays ``job_events`` after ``after_seq`` and forwards new push events
        until the job is terminal (or ``max_seconds`` elapses). Each frame has
        an SSE ``id`` (job sequence number) and ``event`` equal to the event
        type, so a client can reconnect with ``Last-Event-ID``.
        """
        job = job_manager.job_for_graph(job_id)
        if job is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Job not found: {job_id}")
        allowed = {item.strip() for item in types.split(",") if item.strip()} if types else None
        start = after_seq
        last_event_id = request.headers.get("last-event-id")
        if last_event_id is not None and last_event_id.strip().isdigit():
            start = max(start, int(last_event_id.strip()))

        async def frames() -> AsyncIterator[str]:
            yield ": connected\n\n"
            # The stream itself subscribes first and produces ``stream_meta``
            # after the subscription (R9-004), so metadata can never be stale
            # relative to an event recorded in the connection window.
            async for seq, event in job_manager.job_event_stream(
                job_id, after_seq=start, max_seconds=max_seconds,
            ):
                if seq == "__stream_meta__":
                    meta_data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                    yield f"event: stream_meta\ndata: {meta_data}\n\n"
                    continue
                event_type = str(event.get("type") or "event")
                if allowed is not None and event_type not in allowed:
                    continue
                if await request.is_disconnected():
                    return
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {seq}\nevent: {event_type}\ndata: {data}\n\n"
            yield "event: end\ndata: {}\n\n"

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
