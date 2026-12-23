"""Endpointy HTTP v1 dla polityki subagentów, mediacji pytań i approval.

FONE pozostaje wyłącznie adapterem REST: nie utrzymuje własnej kopii
``SubagentPolicy``, kolejki ``request_parent_input`` ani stanu approval.
Wszystkie odczyty i zapisy idą przez opcjonalne komendy RPC ONE wykrywane w
handshake. Brak capability zwraca kontrolowany status ``feature_unavailable``
(503). Router jest oddzielony od ``api_graphs.py``: graf i execution tree
pozostają w routerze grafowym.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Path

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
    ApprovalResolveRequest,
    ApprovalResolveResponse,
    ParentInputAnswerRequest,
    ParentInputAnswerResponse,
    ParentInputListResponse,
    PendingApprovalsResponse,
    SubagentPolicyResponse,
    SubagentPolicyUpdateRequest,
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


def build_subagents_router(
    registry: SessionRegistry,
    *,
    job_manager: JobManager,
    get_worker: Callable[[str], SessionWorker | None],
) -> APIRouter:
    """Zbuduj router polityki/mediacji/approval. Workery są stubowalne."""
    router = APIRouter(prefix="/v1", tags=["subagents"])


    # ── Subagent policy / parent-input mediation / approvals (sekcja 19) ──
    def _session_worker(session_id: str) -> SessionWorker:
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")
        worker = get_worker(session_id)
        if worker is not None:
            return worker
        try:
            return job_manager.get_or_create_worker(session_id)
        except SessionNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}") from exc

    @router.get("/sessions/{session_id}/subagent-policy",
                response_model=SubagentPolicyResponse,
                response_model_exclude_none=True)
    async def get_subagent_policy(session_id: str = Path(..., min_length=1)) -> dict[str, Any]:
        worker = _session_worker(session_id)
        try:
            data = await worker.get_subagent_policy()
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return data

    @router.put("/sessions/{session_id}/subagent-policy",
                response_model=SubagentPolicyResponse,
                response_model_exclude_none=True)
    async def set_subagent_policy(
        body: SubagentPolicyUpdateRequest,
        session_id: str = Path(..., min_length=1),
    ) -> dict[str, Any]:
        worker = _session_worker(session_id)
        try:
            data = await worker.set_subagent_policy(body.enabled, scope=body.scope)
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return data

    @router.get("/sessions/{session_id}/pending-parent-inputs",
                response_model=ParentInputListResponse,
                response_model_exclude_none=True)
    async def pending_parent_inputs(
        session_id: str = Path(..., min_length=1),
    ) -> dict[str, Any]:
        worker = _session_worker(session_id)
        try:
            data = await worker.get_pending_parent_inputs()
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        requests = data.get("requests") if isinstance(data.get("requests"), list) else []
        return {"session_id": session_id, "available": True, "requests": requests}

    @router.post("/sessions/{session_id}/parent-inputs/{request_id}/answer",
                 response_model=ParentInputAnswerResponse,
                 response_model_exclude_none=True)
    async def answer_parent_input(
        body: ParentInputAnswerRequest,
        session_id: str = Path(..., min_length=1),
        request_id: str = Path(..., min_length=1),
    ) -> dict[str, Any]:
        worker = _session_worker(session_id)
        if body.resolution not in {"answered", "recommended", "blocked"}:
            raise ApiError(422, CODE_VALIDATION,
                           "resolution must be answered, recommended or blocked")
        if not body.answer and not body.cancelled and body.resolution != "blocked":
            raise ApiError(422, CODE_VALIDATION,
                           "answer, cancelled or resolution='blocked' is required")
        try:
            result = await worker.answer_parent_input(
                request_id, body.answer, cancelled=body.cancelled,
                resolution=body.resolution,
            )
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return {**result, "requestId": result.get("requestId", request_id)}

    @router.get("/sessions/{session_id}/pending-approvals",
                response_model=PendingApprovalsResponse,
                response_model_exclude_none=True)
    async def pending_approvals(
        session_id: str = Path(..., min_length=1),
    ) -> dict[str, Any]:
        worker = _session_worker(session_id)
        try:
            data = await worker.get_pending_approvals()
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        approvals = data.get("approvals") if isinstance(data.get("approvals"), list) else []
        return {"session_id": session_id, "approvals": approvals}

    @router.post("/sessions/{session_id}/approvals/{approval_id}/resolve",
                 response_model=ApprovalResolveResponse)
    async def resolve_approval(
        body: ApprovalResolveRequest,
        session_id: str = Path(..., min_length=1),
        approval_id: str = Path(..., min_length=1),
    ) -> dict[str, Any]:
        worker = _session_worker(session_id)
        try:
            result = await worker.resolve_approval(
                approval_id, body.approved, body.reason, body.epoch,
            )
        except (GraphFeatureUnavailable, WorkerDeadError, WorkerNotRunningError,
                ControlCommandError, TimeoutError) as exc:
            raise _map_error(exc) from exc
        return {"accepted": bool(result.get("accepted", True))}

    return router
