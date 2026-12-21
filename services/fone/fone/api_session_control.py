"""Endpointy sterowania sesją API v1.

Obsługiwane operacje (zgodnie z architekturą API v1):
    POST /v1/sessions/{id}/steer              — zakolejkuj komunikat w bieżącej turze
    POST /v1/sessions/{id}/follow-up          — zakolejkuj komunikat po bieżącej turze
    POST /v1/sessions/{id}/abort              — przerwij bieżącą turę
    GET  /v1/sessions/{id}/pending-questions  — pytania oczekujące na odpowiedź
    GET  /v1/sessions/{id}/messages           — historia wiadomości sesji

Komendy sterujące wymagają żywego workera (409, gdy go brak) — dotyczą one
aktywnej tury. Odczyt historii działa także po eksmisji: jeśli sesja ma zapisany
``session_path``, worker jest tworzony leniwie i wznawia proces z historią.
Brak workera i brak historii oznacza pustą listę bez uruchamiania ``one``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Path

from .api_sessions import SESSION_ID_PATTERN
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
    SessionControlRequest,
    SessionControlResponse,
    SessionMessagesResponse,
    SessionQuestionsResponse,
)
from .sessions import SessionNotFoundError, SessionRegistry
from .worker import (
    ControlCommandError,
    WorkerDeadError,
    WorkerNotRunningError,
    WorkerState,
)

if TYPE_CHECKING:
    from .worker import SessionWorker

logger = logging.getLogger(__name__)


def _worker_unavailable_message(exc: Exception) -> str:
    """Komunikat 409 z przyczyną zgonu procesu, gdy worker jest DEAD.

    Status pozostaje 409; kod i treść mówią jednak, że agent nie wstał, a nie że
    sesja jest zapchana (issue #58).
    """
    getter = getattr(exc, "primary_cause", None)
    cause = getter() if callable(getter) else None
    message = str(exc)
    return f"{message} (last process stderr: {cause})" if isinstance(cause, str) and cause else message


def _map_worker_error(exc: Exception) -> ApiError:
    """Przetłumacz znany wyjątek workera na błąd domenowy API."""
    if isinstance(exc, WorkerDeadError):
        return ApiError(409, CODE_WORKER_UNAVAILABLE, _worker_unavailable_message(exc))
    if isinstance(exc, WorkerNotRunningError):
        return ApiError(409, CODE_CONFLICT, str(exc))
    if isinstance(exc, TimeoutError):
        return ApiError(504, CODE_TIMEOUT, str(exc))
    if isinstance(exc, ControlCommandError):
        return ApiError(502, CODE_UPSTREAM_ERROR, str(exc))
    raise exc


#: Wyjątki workera, które mapujemy na konkretne statusy HTTP.
_WORKER_ERRORS = (WorkerNotRunningError, WorkerDeadError, TimeoutError, ControlCommandError)


async def _ensure_control_ready(worker: SessionWorker) -> None:
    """Doprowadź workera do stanu, w którym przyjmie komendę sterującą.

    ``ensure_control_ready`` akceptuje BUSY (trwająca tura), w odróżnieniu
    od ``ensure_ready``, które czeka wyłącznie na READY.
    """
    await worker.ensure_control_ready()


def build_session_control_router(
    registry: SessionRegistry,
    *,
    get_worker: Callable[[str], SessionWorker | None],
    get_or_create_worker: Callable[[str], SessionWorker],
) -> APIRouter:
    """Zbuduj router sterowania sesją.

    Args:
        registry: Rejestr sesji (walidacja istnienia).
        get_worker: Zwraca żywego workera sesji albo ``None`` (bez tworzenia).
        get_or_create_worker: Zwraca workera, tworząc go leniwie (historia).

    Returns:
        Skonfigurowany ``APIRouter`` z prefiksem ``/v1/sessions``.
    """
    router = APIRouter(prefix="/v1/sessions", tags=["session-control"])

    def _require_session(session_id: str) -> None:
        """Zgłoś 404, gdy sesja nie istnieje."""
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")

    def _require_worker(session_id: str) -> SessionWorker:
        """Zwróć workera sesji albo zgłoś 409 (brak aktywnego workera)."""
        _require_session(session_id)
        worker = get_worker(session_id)
        if worker is None:
            raise ApiError(
                409,
                CODE_CONFLICT,
                f"Session has no active worker: {session_id}",
            )
        return worker

    async def _run_control(
        session_id: str,
        command: str,
        action: Callable[[SessionWorker], Awaitable[Any]],
    ) -> dict:
        """Wykonaj komendę sterującą i ujednolić mapowanie błędów."""
        worker = _require_worker(session_id)
        try:
            await _ensure_control_ready(worker)
            await action(worker)
        except (ValueError, TypeError) as exc:
            raise ApiError(422, CODE_VALIDATION, str(exc)) from exc
        except _WORKER_ERRORS as exc:
            raise _map_worker_error(exc) from exc
        return {"session_id": session_id, "command": command, "accepted": True}

    @router.post("/{session_id}/steer", response_model=SessionControlResponse)
    async def steer(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
        body: SessionControlRequest = ...,
    ) -> dict:
        """Zakolejkuj komunikat sterujący w bieżącej turze (tylko tekst)."""
        return await _run_control(
            session_id, "steer", lambda worker: worker.steer(body.message)
        )

    @router.post("/{session_id}/follow-up", response_model=SessionControlResponse)
    async def follow_up(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
        body: SessionControlRequest = ...,
    ) -> dict:
        """Zakolejkuj follow-up po zakończeniu bieżącej tury (tylko tekst)."""
        return await _run_control(
            session_id, "follow_up", lambda worker: worker.follow_up(body.message)
        )

    @router.post("/{session_id}/abort", response_model=SessionControlResponse)
    async def abort(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
    ) -> dict:
        """Przerwij bieżącą turę sesji."""
        return await _run_control(session_id, "abort", lambda worker: worker.abort())

    @router.get(
        "/{session_id}/pending-questions",
        response_model=SessionQuestionsResponse,
    )
    async def pending_questions(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
    ) -> dict:
        """Zwróć pytania oczekujące na odpowiedź.

        Brak żywego workera oznacza brak pytań w tym procesie — zwracamy
        pustą listę bez uruchamiania ``one``.
        """
        _require_session(session_id)
        worker = get_worker(session_id)
        if worker is None or worker.state in (WorkerState.STOPPED, WorkerState.DEAD):
            return {"session_id": session_id, "questions": []}
        try:
            questions = await worker.get_pending_questions()
        except SessionNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, str(exc)) from exc
        except _WORKER_ERRORS as exc:
            raise _map_worker_error(exc) from exc
        return {"session_id": session_id, "questions": questions}

    @router.get("/{session_id}/messages", response_model=SessionMessagesResponse)
    async def messages(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
    ) -> dict:
        """Zwróć historię wiadomości sesji.

        Po eksmisji workera historia jest wznawiana z ``session_path``.
        Sesja bez historii i bez workera zwraca pustą listę bez spawnu.
        """
        info = registry.get(session_id)
        if info is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")

        worker = get_worker(session_id)
        if worker is None:
            if info.session_path is None:
                return {"session_id": session_id, "messages": []}
            try:
                worker = get_or_create_worker(session_id)
            except SessionNotFoundError as exc:
                raise ApiError(404, CODE_NOT_FOUND, str(exc)) from exc

        try:
            items = await worker.get_messages()
        except SessionNotFoundError as exc:
            raise ApiError(404, CODE_NOT_FOUND, str(exc)) from exc
        except _WORKER_ERRORS as exc:
            raise _map_worker_error(exc) from exc
        return {"session_id": session_id, "messages": items}

    return router
