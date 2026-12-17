"""Endpointy HTTP v1 uploadu załączników — /v1/sessions/{id}/attachments.

Upload przyjmuje pole multipart ``files[]`` (1–4 pliki PNG/JPEG/WebP, każdy
≤ 10 MB). Zwrócone ``attachment_ids`` są następnie używane w polu
``attachments`` promptu; mapowanie ID→ścieżka odbywa się po stronie serwera.

Uwierzytelnianie zapewnia globalny middleware Bearer — router go nie powtarza.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, File, Path, UploadFile

from .api_sessions import SESSION_ID_PATTERN
from .attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_UPLOAD,
    AttachmentStore,
    AttachmentTooLargeError,
    TooManyAttachmentsError,
    UnsupportedAttachmentError,
)
from .errors import CODE_NOT_FOUND, CODE_VALIDATION, ApiError
from .models import AttachmentUploadResponse
from .sessions import SessionRegistry

logger = logging.getLogger(__name__)


def build_attachments_router(
    store: AttachmentStore,
    registry: SessionRegistry,
) -> APIRouter:
    """Zbuduj router uploadu załączników.

    Args:
        store: Magazyn zapisujący pliki w ``<data>/uploads/<session_id>/``.
        registry: Rejestr sesji — walidacja istnienia sesji przed zapisem.

    Returns:
        Skonfigurowany ``APIRouter`` z endpointem uploadu.
    """
    router = APIRouter(prefix="/v1/sessions", tags=["attachments"])

    @router.post(
        "/{session_id}/attachments",
        response_model=AttachmentUploadResponse,
        status_code=201,
    )
    async def upload_attachments(
        session_id: str = Path(..., pattern=SESSION_ID_PATTERN),
        files: list[UploadFile] = File(..., alias="files[]"),
    ) -> dict:
        """Zapisz załączniki przypisane do sesji.

        Args:
            session_id: ID sesji (32 znaki hex).
            files: Pliki multipart z pola ``files[]``.

        Returns:
            ``{"attachment_ids": [...], "paths": [...]}`` w kolejności wejściowej.

        Raises:
            ApiError(404): Sesja nie istnieje.
            ApiError(422): Zła liczba plików, rozmiar lub typ (nie-PNG/JPEG/WebP).
        """
        if registry.get(session_id) is None:
            raise ApiError(404, CODE_NOT_FOUND, f"Session not found: {session_id}")

        if not 1 <= len(files) <= MAX_ATTACHMENTS_PER_UPLOAD:
            raise ApiError(
                422,
                CODE_VALIDATION,
                f"Expected 1..{MAX_ATTACHMENTS_PER_UPLOAD} files, got {len(files)}",
            )

        payload: list[tuple[str, bytes]] = []
        for upload in files:
            try:
                data = await upload.read(MAX_ATTACHMENT_BYTES + 1)
            finally:
                await upload.close()
            payload.append((upload.filename or "", data))

        try:
            stored = store.save_many(session_id, payload)
        except (TooManyAttachmentsError, AttachmentTooLargeError, UnsupportedAttachmentError) as exc:
            raise ApiError(422, CODE_VALIDATION, str(exc)) from exc

        return {
            "attachment_ids": [item.attachment_id for item in stored],
            "paths": [str(item.path) for item in stored],
        }

    return router
