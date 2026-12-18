"""Endpointy HTTP v1 dla asynchronicznych jobów promptów."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Header, Path, Query

from .api_sessions import SESSION_ID_PATTERN
from .attachments import AttachmentNotFoundError
from .errors import CODE_CONFLICT, CODE_NOT_FOUND, CODE_QUEUE_FULL, CODE_VALIDATION, ApiError
from .jobs import (
    IdempotencyConflictError,
    JobAlreadyFinishedError,
    JobManager,
    JobNotFoundError,
    JobStatus,
    QueueFullError,
)
from .models import (
    JobAbortResponse,
    JobListResponse,
    JobResponse,
    JobSubmitResponse,
    PromptJobRequest,
)
from .sessions import SessionNotFoundError

#: Maksymalna długość nagłówka Idempotency-Key.
MAX_IDEMPOTENCY_KEY_LENGTH = 255


def build_jobs_router(
    manager: JobManager,
    *,
    attachment_resolver: Callable[[str, list[str]], list[str]] | None = None,
) -> APIRouter:
    """Zbuduj router jobów promptów.

    Args:
        manager: Menedżer kolejek i workerów sesji.
        attachment_resolver: Opcjonalne mapowanie ID załączników na ścieżki
            (np. ``AttachmentStore.resolve``). Gdy podane, ``attachments``
            w żądaniu są interpretowane jako ID z uploadu.
    """
    router = APIRouter(tags=["jobs"])

    @router.post("/v1/sessions/{session_id}/prompts", response_model=JobSubmitResponse, status_code=202)
    async def submit(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
        body: PromptJobRequest = ...,
        idempotency_key: str | None = Header(
            None,
            alias="Idempotency-Key",
            description=(
                "Klucz idempotencji (1–255 znaków). Powtórzenie tego samego "
                "żądania w oknie retencji zwraca istniejący job."
            ),
        ),
    ) -> dict:
        key = idempotency_key.strip() if idempotency_key is not None else None
        if key is not None and (not key or len(key) > MAX_IDEMPOTENCY_KEY_LENGTH):
            raise ApiError(
                422,
                CODE_VALIDATION,
                f"Idempotency-Key must contain 1-{MAX_IDEMPOTENCY_KEY_LENGTH} characters",
            )

        # Nieznana sesja → 404 jeszcze przed rozwiązywaniem załączników.
        if manager.registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")

        attachments = body.attachments
        if attachments and attachment_resolver is not None:
            try:
                attachments = attachment_resolver(session_id, attachments)
            except AttachmentNotFoundError as exc:
                raise ApiError(422, CODE_VALIDATION, str(exc)) from exc

        try:
            job = manager.submit(
                session_id, body.message, attachments, idempotency_key=key
            )
        except SessionNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, str(exc)) from exc
        except IdempotencyConflictError as exc:
            raise ApiError(422, CODE_VALIDATION, str(exc)) from exc
        except QueueFullError as exc:
            raise ApiError(409, CODE_QUEUE_FULL, str(exc)) from exc
        return {"job_id": job.job_id, "session_id": job.session_id, "status": job.status.value}

    @router.get("/v1/jobs/{job_id}", response_model=JobResponse, response_model_exclude_none=True)
    async def get_job(job_id: str, include_transcript: bool = False) -> dict:
        job = manager.get(job_id, include_transcript=include_transcript)
        if job is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Job not found: {job_id}")
        return job.to_dict(include_transcript)

    @router.get("/v1/jobs", response_model=JobListResponse, response_model_exclude_none=True)
    async def list_jobs(session_id: str | None = Query(None, pattern=SESSION_ID_PATTERN),
                        status: JobStatus | None = None,
                        limit: int = Query(50, ge=1, le=200)) -> dict:
        return {"jobs": [j.to_dict() for j in manager.list_jobs(session_id, status, limit)]}

    @router.post("/v1/jobs/{job_id}/abort", response_model=JobAbortResponse, status_code=202)
    async def abort(job_id: str) -> dict:
        try:
            job = await manager.abort(job_id)
        except JobNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, str(exc)) from exc
        except JobAlreadyFinishedError as exc:
            raise ApiError(409, CODE_CONFLICT, str(exc)) from exc
        return {"job_id": job.job_id, "status": job.status.value}

    return router
