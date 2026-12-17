"""Router CRUD sesji API v1 — /v1/sessions.

Fabryka `build_sessions_router` tworzy FastAPI `APIRouter` z endpointami
do tworzenia, odczytu, listowania i usuwania sesji agenta `one`.

Endpointy:
    POST   /v1/sessions        — utwórz nową sesję
    GET    /v1/sessions        — lista wszystkich sesji
    GET    /v1/sessions/{id}   — szczegóły pojedynczej sesji
    DELETE /v1/sessions/{id}   — usuń sesję (nie kasuje workspace)
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from fastapi import APIRouter, Response
from fastapi import Path as FastAPIPath

from .errors import CODE_NOT_FOUND, CODE_SESSION_LIMIT, ApiError
from .models import SessionCreateRequest, SessionListResponse, SessionResponse
from .sessions import SessionLimitError, SessionRegistry

if TYPE_CHECKING:
    from .worker import SessionWorker

logger = logging.getLogger(__name__)

# Regex do walidacji session_id — dokładnie 32 znaki hex (uuid4().hex).
SESSION_ID_PATTERN = r"^[0-9a-f]{32}$"
_SESSION_ID_RE = re.compile(SESSION_ID_PATTERN)


def build_sessions_router(
    registry: SessionRegistry,
    *,
    get_worker: Callable[[str], SessionWorker | None] | None = None,
) -> APIRouter:
    """Fabryka routera sesji v1.

    Args:
        registry: Instancja `SessionRegistry` do zarządzania sesjami.
        get_worker: Opcjonalna funkcja zwracająca ``SessionWorker``
            po ``session_id``. Używana przy DELETE do graceful stop.

    Returns:
        Skonfigurowany ``APIRouter`` z prefiksem ``/v1/sessions``.
    """
    router = APIRouter(prefix="/v1/sessions", tags=["sessions"])

    @router.post("", response_model=SessionResponse, status_code=201)
    async def create_session(
        body: SessionCreateRequest | None = None,
    ) -> dict:
        """Utwórz nową sesję agenta.

        Args:
            body: Opcjonalny obiekt z polem ``name`` (max 200 znaków).
                Walidacja typu i długości delegowana do Pydantic.

        Returns:
            Słownik sesji zwrócony przez ``registry.create().to_dict()``.

        Raises:
            ApiError(409): Przekroczono limit sesji.
            RequestValidationError(422): Zły typ/długość pola ``name``.
        """
        name = body.name if body is not None else None

        try:
            info = registry.create(name=name)
        except SessionLimitError as exc:
            raise ApiError(409, CODE_SESSION_LIMIT, str(exc)) from exc

        return info.to_dict()

    @router.get("", response_model=SessionListResponse)
    async def list_sessions() -> dict:
        """Zwróć listę wszystkich sesji.

        Returns:
            {\"sessions\": [session.to_dict(), ...]} posortowane po created_at.
        """
        sessions = registry.list()
        return {"sessions": [s.to_dict() for s in sessions]}

    @router.get("/{session_id}", response_model=SessionResponse)
    async def get_session(
        session_id: str = FastAPIPath(..., pattern=_SESSION_ID_RE.pattern),
    ) -> dict:
        """Pobierz szczegóły pojedynczej sesji.

        Args:
            session_id: ID sesji (32 znaki hex).

        Returns:
            Słownik sesji z ``registry.get().to_dict()``.

        Raises:
            ApiError(404): Sesja nie istnieje.
            RequestValidationError(422): Zły format ID.
        """
        info = registry.get(session_id)
        if info is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")
        return info.to_dict()

    @router.delete("/{session_id}", response_model=None, status_code=204)
    async def delete_session(
        session_id: str = FastAPIPath(..., pattern=_SESSION_ID_RE.pattern),
    ) -> Response:
        """Usuń sesję z rejestru.

        Workspace na dysku NIE jest kasowany (retencja).

        Jeśli ``get_worker`` jest podany i zwraca workera,
        wywołuje ``await worker.stop()`` (niepowodzenie jest logowana
        i kontynuowana — dead worker nie blokuje delete).

        Args:
            session_id: ID sesji (32 znaki hex).

        Returns:
            204 No Content (puste ciało).

        Raises:
            ApiError(404): Sesja nie istnieje.
            RequestValidationError(422): Zły format ID.
        """
        # Weryfikacja: sesja musi istnieć → 404 jeśli nie
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")

        # Graceful stop workera (jeśli podany)
        if get_worker is not None:
            worker = get_worker(session_id)
            if worker is not None:
                try:
                    await worker.stop()  # type: ignore[union-attr]
                except Exception as exc:
                    logger.warning(
                        "%s: worker.stop() raised during delete: %s",
                        session_id,
                        exc,
                    )

        registry.remove(session_id)
        return Response(status_code=204)

    return router
