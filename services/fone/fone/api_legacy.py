"""Shim legacy ``POST /prompt`` oparty o asynchroniczne joby v1.

Stary klient wysyła prompt i czeka synchronicznie na wynik. Implementacja:
- znajduje (lub tworzy) sesję o nazwie ``default``,
- zgłasza job przez ``JobManager`` (kolejka FIFO, worker per sesja),
- czeka na status terminalny do ``wait_timeout`` (domyślnie ``command_timeout``),
- zwraca stary kształt ``PromptResponse`` z pełnym transkryptem w ``events``.

Przy przekroczeniu czasu job jest best-effort abortowany, a klient dostaje
``504 timeout`` — tak jak w poprzedniej implementacji.
"""

from __future__ import annotations

import asyncio
import logging
import time

from fastapi import APIRouter

from .errors import (
    CODE_INTERNAL,
    CODE_QUEUE_FULL,
    CODE_SESSION_LIMIT,
    CODE_TIMEOUT,
    ApiError,
)
from .jobs import TERMINAL_JOB_STATUSES, Job, JobManager, JobStatus, QueueFullError
from .models import PromptRequest, PromptResponse
from .sessions import SessionLimitError, SessionRegistry

logger = logging.getLogger(__name__)

#: Nazwa sesji używanej przez legacy endpoint.
DEFAULT_SESSION_NAME = "default"

#: Interwał odpytywania statusu joba w synchronicznym shimie.
_POLL_INTERVAL = 0.05

#: Mapowanie statusów jobów v1 na słownik starego endpointu /prompt.
_LEGACY_STATUS = {
    JobStatus.SUCCEEDED: "completed",
    JobStatus.AWAITING_INPUT: "completed",
    JobStatus.FAILED: "failed",
    JobStatus.ABORTED: "aborted",
    JobStatus.TIMEOUT: "timeout",
    JobStatus.INTERRUPTED: "failed",
}


def get_or_create_default_session(registry: SessionRegistry) -> str:
    """Zwróć ID sesji ``default``, tworząc ją przy pierwszym użyciu.

    Raises:
        ApiError(409): Osiągnięto limit sesji i nie można utworzyć domyślnej.
    """
    for info in registry.list():
        if info.name == DEFAULT_SESSION_NAME:
            return info.session_id
    try:
        return registry.create(name=DEFAULT_SESSION_NAME).session_id
    except SessionLimitError as exc:
        raise ApiError(409, CODE_SESSION_LIMIT, str(exc)) from exc


def _job_to_response(job: Job, request_id: str | None = None) -> PromptResponse:
    """Zbuduj legacy ``PromptResponse`` z ukończonego joba."""
    error = job.error_message or job.error_code
    success = job.status in (JobStatus.SUCCEEDED, JobStatus.AWAITING_INPUT)
    data = {
        "id": request_id or job.job_id,
        "job_id": job.job_id,
        "session_id": job.session_id,
        "status": _LEGACY_STATUS[job.status],
        "job_status": job.status.value,
        "error": error,
        "result_text": job.result_text,
        "events": job.transcript,
        "event_count": len(job.transcript),
    }
    if job.question is not None:
        data["question"] = job.question
    return PromptResponse(
        success=success,
        data=data,
        error=error,
        events=job.transcript,
    )


async def _wait_for_job(job_manager: JobManager, job_id: str, timeout: float) -> Job:
    """Czekaj na status terminalny joba (polling z krótkim snem)."""
    deadline = time.monotonic() + timeout
    while True:
        job = job_manager.get(job_id)
        if job is None:
            raise ApiError(500, CODE_INTERNAL, f"Job vanished: {job_id}")
        if job.status in TERMINAL_JOB_STATUSES:
            # Transkrypt jest leniwy w SQLite — doładuj przed odpowiedzią.
            return job_manager.get(job_id, include_transcript=True) or job
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(job_id)
        await asyncio.sleep(min(_POLL_INTERVAL, remaining))


def build_legacy_prompt_router(
    job_manager: JobManager,
    registry: SessionRegistry,
    *,
    wait_timeout: float = 120.0,
) -> APIRouter:
    """Zbuduj router legacy ``POST /prompt``.

    Args:
        job_manager: Menedżer jobów (kolejki per sesja, workery).
        registry: Rejestr sesji (auto-create sesji ``default``).
        wait_timeout: Maksymalny czas synchronicznego oczekiwania (sekundy).

    Returns:
        Router z endpointem ``/prompt`` oznaczonym jako deprecated.
    """
    router = APIRouter(tags=["legacy"])

    @router.post("/prompt", response_model=PromptResponse, deprecated=True)
    async def prompt(req: PromptRequest) -> PromptResponse:
        """Wyślij prompt i czekaj na ukończenie (kompatybilność ze starym API)."""
        session_id = get_or_create_default_session(registry)
        try:
            job = job_manager.submit(session_id, req.message)
        except QueueFullError as exc:
            raise ApiError(409, CODE_QUEUE_FULL, str(exc)) from exc

        try:
            finished = await _wait_for_job(job_manager, job.job_id, wait_timeout)
        except TimeoutError:
            try:
                await job_manager.abort(job.job_id)
            except Exception:
                logger.warning(
                    "%s: legacy abort after timeout failed",
                    job.job_id,
                    exc_info=True,
                )
            raise ApiError(
                504,
                CODE_TIMEOUT,
                f"Prompt timed out after {wait_timeout}s",
            )

        return _job_to_response(finished, req.id)

    return router
