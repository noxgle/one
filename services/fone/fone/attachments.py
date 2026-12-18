"""Magazyn załączników obrazów przypisanych do sesji agenta `one`.

Załączniki są zapisywane w ``<data>/uploads/<session_id>/<attachment_id>.<ext>``.
Nazwa pliku pochodząca od klienta jest ignorowana — eliminuje to path traversal
(np. ``../``) i kolizje nazw. O typie pliku decydują magic bytes, nie nagłówek
``Content-Type`` ani rozszerzenie.

Ścieżki zwracane przez ``AttachmentStore.resolve`` są przekazywane do procesu
``one`` w polu ``attachments`` promptu. Retencja/czyszczenie starych uploadów
jest świadomie poza zakresem tego modułu (Faza 5).
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

#: Maksymalny rozmiar pojedynczego załącznika (10 MB).
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024

#: Maksymalna liczba załączników w jednym żądaniu uploadu / prompcie.
MAX_ATTACHMENTS_PER_UPLOAD = 4

#: Format ID załącznika (uuid4().hex — 32 znaki hex).
ATTACHMENT_ID_PATTERN = r"^[0-9a-f]{32}$"
_ATTACHMENT_ID_RE = re.compile(ATTACHMENT_ID_PATTERN)
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class AttachmentError(Exception):
    """Bazowy błąd domenowy magazynu załączników."""


class UnsupportedAttachmentError(AttachmentError):
    """Plik nie jest obsługiwanym obrazem (PNG/JPEG/WebP)."""


class AttachmentTooLargeError(AttachmentError):
    """Plik przekracza dopuszczalny rozmiar."""


class TooManyAttachmentsError(AttachmentError):
    """Nieprawidłowa liczba plików w żądaniu."""


class AttachmentNotFoundError(AttachmentError):
    """Załącznik nie istnieje lub nie należy do wskazanej sesji."""


@dataclass(frozen=True)
class StoredAttachment:
    """Metadane zapisanego załącznika."""

    attachment_id: str
    path: Path
    content_type: str
    size: int


def sniff_image_type(data: bytes) -> tuple[str, str] | None:
    """Rozpoznaj typ obrazu po magic bytes.

    Args:
        data: Zawartość pliku (co najmniej początek).

    Returns:
        Para ``(rozszerzenie, MIME)`` albo ``None`` dla nieobsługiwanego typu.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


class AttachmentStore:
    """Zapis i rozwiązywanie ID załączników w obrębie katalogu danych."""

    def __init__(self, data_dir: Path | str) -> None:
        self._root = Path(data_dir).resolve() / "uploads"

    @property
    def root(self) -> Path:
        """Katalog główny uploadów (``<data>/uploads``)."""
        return self._root

    def _session_dir(self, session_id: str) -> Path:
        """Zwróć katalog sesji, chroniąc się przed wyjściem poza ``root``.

        Args:
            session_id: ID sesji (32 znaki hex).

        Raises:
            AttachmentError: ID ma zły format albo wskazuje poza ``root``.
        """
        if not _SESSION_ID_RE.match(session_id):
            raise AttachmentError(f"Invalid session id: {session_id}")
        candidate = (self._root / session_id).resolve()
        if candidate != self._root and self._root not in candidate.parents:
            raise AttachmentError("Invalid attachment directory")
        return candidate

    def save_many(
        self,
        session_id: str,
        files: Sequence[tuple[str, bytes]],
    ) -> list[StoredAttachment]:
        """Zapisz partię załączników po uprzedniej walidacji wszystkich.

        Args:
            session_id: ID sesji, do której należą pliki.
            files: Sekwencja par ``(nazwa_od_klienta, zawartość)``. Nazwa jest
                ignorowana przy budowie ścieżki.

        Returns:
            Lista zapisanych załączników w kolejności wejściowej.

        Raises:
            TooManyAttachmentsError: Liczba plików poza zakresem 1..4.
            AttachmentTooLargeError: Plik większy niż 10 MB.
            UnsupportedAttachmentError: Brak magic bytes PNG/JPEG/WebP.
        """
        if not 1 <= len(files) <= MAX_ATTACHMENTS_PER_UPLOAD:
            raise TooManyAttachmentsError(
                f"Expected 1..{MAX_ATTACHMENTS_PER_UPLOAD} files, got {len(files)}"
            )

        validated: list[tuple[str, str, bytes]] = []
        for _filename, data in files:
            if len(data) > MAX_ATTACHMENT_BYTES:
                raise AttachmentTooLargeError(
                    f"Attachment exceeds {MAX_ATTACHMENT_BYTES} bytes"
                )
            detected = sniff_image_type(data)
            if detected is None:
                raise UnsupportedAttachmentError(
                    "Unsupported attachment type (allowed: PNG, JPEG, WebP)"
                )
            validated.append((detected[0], detected[1], data))

        session_dir = self._session_dir(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)

        stored: list[StoredAttachment] = []
        try:
            for ext, content_type, data in validated:
                attachment_id = uuid.uuid4().hex
                path = session_dir / f"{attachment_id}.{ext}"
                path.write_bytes(data)
                stored.append(
                    StoredAttachment(
                        attachment_id=attachment_id,
                        path=path.resolve(),
                        content_type=content_type,
                        size=len(data),
                    )
                )
        except Exception:
            # Atomowość na poziomie żądania: nie zostawiaj części plików.
            for item in stored:
                item.path.unlink(missing_ok=True)
            raise

        return stored

    def resolve(self, session_id: str, attachment_ids: Sequence[str]) -> list[str]:
        """Zamień ID załączników na istniejące ścieżki w obrębie sesji.

        Args:
            session_id: ID sesji.
            attachment_ids: ID zwrócone przez endpoint uploadu.

        Returns:
            Ścieżki bezwzględne w kolejności wejściowej.

        Raises:
            AttachmentNotFoundError: ID ma zły format, nie istnieje albo
                należy do innej sesji.
        """
        session_dir = self._session_dir(session_id)
        resolved: list[str] = []
        for attachment_id in attachment_ids:
            if not _ATTACHMENT_ID_RE.match(attachment_id):
                raise AttachmentNotFoundError(
                    f"Attachment not found: {attachment_id}"
                )
            matches = (
                list(session_dir.glob(f"{attachment_id}.*"))
                if session_dir.is_dir()
                else []
            )
            if len(matches) != 1:
                raise AttachmentNotFoundError(
                    f"Attachment not found: {attachment_id}"
                )
            candidate = matches[0].resolve()
            if candidate.parent != session_dir or not candidate.is_file():
                raise AttachmentNotFoundError(
                    f"Attachment not found: {attachment_id}"
                )
            resolved.append(str(candidate))
        return resolved
