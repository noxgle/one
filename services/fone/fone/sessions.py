"""Rejestr sesji agenta `one` z wstrzykiwalnym magazynem metadanych.

Moduł dostarcza `SessionRegistry` — rejestr metadanych sesji agenta `one`
oraz `InMemorySessionStore` jako domyślny magazyn w pamięci. Produkcyjnie
rejestr korzysta z `SQLiteSessionStore` (`fone.store`), dzięki czemu sesje
przeżywają restart i mogą być wznawiane leniwie.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol


class SessionState(str, Enum):
    """Stan pojedynczej sesji."""

    IDLE = "idle"
    RUNNING = "running"
    EVICTED = "evicted"


@dataclass
class SessionInfo:
    """Metadane sesji — serializowalne do JSON przez `to_dict()`."""

    session_id: str
    name: str | None
    cwd: Path
    session_path: str | None
    created_at: float
    last_used_at: float
    state: SessionState

    def to_dict(self) -> dict:
        """Zwraca słownik serializowalny przez `json.dumps`."""
        return {
            "session_id": self.session_id,
            "name": self.name,
            "cwd": str(self.cwd),
            "session_path": self.session_path,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "state": self.state.value,
        }


class SessionLimitError(Exception):
    """Rzucany, gdy liczba sesji osiągnie `max_sessions`.

    Atrybut `max_sessions` zawiera dopuszczalną maksymalną liczbę sesji.
    """

    def __init__(self, max_sessions: int, message: str | None = None) -> None:
        self.max_sessions = max_sessions
        if message is None:
            message = f"Session limit reached (max {max_sessions})"
        super().__init__(message)


class SessionNotFoundError(Exception):
    """Rzucany, gdy żądana sesja nie istnieje w rejestrze."""

    def __init__(self, session_id: str, message: str | None = None) -> None:
        self.session_id = session_id
        if message is None:
            message = f"Session not found: {session_id}"
        super().__init__(message)


class SessionStore(Protocol):
    """Minimalny interfejs magazynu sesji.

    Implementacje: `InMemorySessionStore` (domyślna) oraz
    `fone.store.SQLiteSessionStore` (produkcyjna, trwała).
    """

    def save(self, info: SessionInfo) -> None: ...  # noqa: E704

    def get(self, session_id: str) -> SessionInfo | None: ...  # noqa: E704

    def list(self) -> list[SessionInfo]: ...  # noqa: E704

    def delete(self, session_id: str) -> bool: ...  # noqa: E704


class InMemorySessionStore:
    """Domyślna implementacja `SessionStore` — słownik w pamięci."""

    def __init__(self) -> None:
        self._store: dict[str, SessionInfo] = {}

    def save(self, info: SessionInfo) -> None:
        self._store[info.session_id] = info

    def get(self, session_id: str) -> SessionInfo | None:
        return self._store.get(session_id)

    def list(self) -> list[SessionInfo]:
        return list(self._store.values())

    def delete(self, session_id: str) -> bool:
        try:
            del self._store[session_id]
            return True
        except KeyError:
            return False


class SessionRegistry:
    """Rejestr sesji agenta `one`.

    Zarządza tworzeniem, odczytem, aktualizacją i usuwaniem wpisów sesji.
    Domyślnie używa `InMemorySessionStore`; produkcyjnie podmieniany na
    `SQLiteSessionStore`, dzięki czemu metadane przetrwają restart.

    Przykład:

        >>> from pathlib import Path
        >>> import tempfile
        >>> with tempfile.TemporaryDirectory() as td:
        ...     reg = SessionRegistry(data_dir=td, max_sessions=2)
        ...     s1 = reg.create("sesja1")
        ...     s1.state is SessionState.IDLE
        True
    """

    def __init__(
        self,
        data_dir: Path | str = Path("data"),
        max_sessions: int = 4,
        store: SessionStore | None = None,
        time_func: Callable[[], float] | None = None,
    ) -> None:
        """Inicjalizacja rejestru sesji.

        Args:
            data_dir: Katalog bazowy, pod którym tworzone są
                katalogi workspace'ów sesji.
            max_sessions: Maksymalna liczba sesji. Przekroczenie
                powoduje `SessionLimitError`.
            store: Wstrzykiwalny magazyn sesji (domyślnie
                `InMemorySessionStore`).
            time_func: Funkcja zwracająca aktualny timestamp
                (do testów; domyślnie `time.time`).
        """
        self.data_dir = Path(data_dir)
        self.max_sessions = max_sessions
        self._store = store if store is not None else InMemorySessionStore()
        self._time = time_func if time_func is not None else time.time

    def create(self, name: str | None = None) -> SessionInfo:
        """Tworzy nową sesję i zwraca jej metadane.

        Podnosi ``SessionLimitError``, gdy liczba istniejących wpisów
        osiąga ``max_sessions``.

        Args:
            name: Opcjonalna nazwa sesji.

        Returns:
            Sesja w stanie ``IDLE`` z wygenerowanym ``session_id``.

        Raises:
            SessionLimitError: Gdy limit sesji został osiągnięty.
        """
        if len(self._store.list()) >= self.max_sessions:
            raise SessionLimitError(self.max_sessions)

        session_id = uuid.uuid4().hex
        workspace_dir = self.data_dir / "workspaces" / session_id
        workspace_dir.mkdir(parents=True, exist_ok=True)

        now = self._time()
        info = SessionInfo(
            session_id=session_id,
            name=name,
            cwd=workspace_dir,
            session_path=None,
            created_at=now,
            last_used_at=now,
            state=SessionState.IDLE,
        )
        self._store.save(info)
        return info

    def get(self, session_id: str) -> SessionInfo | None:
        """Zwraca metadane sesji albo ``None``, gdy nie istnieje."""
        return self._store.get(session_id)

    def list(self) -> list[SessionInfo]:
        """Zwraca listę wszystkich sesji, posortowaną rosnąco po ``created_at``."""
        return sorted(self._store.list(), key=lambda s: s.created_at)

    def state_counts(self) -> dict[str, int]:
        """Liczba sesji wg stanu (do metryki ``fone_sessions``)."""
        counts: dict[str, int] = {}
        for info in self._store.list():
            state = info.state.value
            counts[state] = counts.get(state, 0) + 1
        return counts

    def remove(self, session_id: str) -> bool:
        """Usuwa wpis sesji ze store.

        **Uwaga:** metoda NIE usuwa katalogów workspace — jest to
        świadoma decyzja; kasowanie plików wymaga osobnej metody CRUD.
        W wariancie SQLite kaskadowo usuwane są też joby i transkrypty
        powiązane z sesją.

        Args:
            session_id: ID sesji do usunięcia.

        Returns:
            ``True``, gdy wpis został usunięty; ``False``, gdy nie
            istniał.
        """
        return self._store.delete(session_id)

    def touch(self, session_id: str) -> SessionInfo:
        """Aktualizuje ``last_used_at`` na ``time_func()``.

        Raises:
            SessionNotFoundError: Gdy sesja nie istnieje.
        """
        info = self._store.get(session_id)
        if info is None:
            raise SessionNotFoundError(session_id)
        info.last_used_at = self._time()
        self._store.save(info)
        return info

    def set_state(
        self, session_id: str, state: SessionState
    ) -> SessionInfo:
        """Zmienia stan sesji.

        Raises:
            SessionNotFoundError: Gdy sesja nie istnieje.
        """
        info = self._store.get(session_id)
        if info is None:
            raise SessionNotFoundError(session_id)
        info.state = state
        self._store.save(info)
        return info

    def set_session_path(
        self, session_id: str, session_path: str | None
    ) -> SessionInfo:
        """Zapisuje ścieżkę pliku sesji `one` lub ``None``.

        Raises:
            SessionNotFoundError: Gdy sesja nie istnieje.
        """
        info = self._store.get(session_id)
        if info is None:
            raise SessionNotFoundError(session_id)
        info.session_path = session_path
        self._store.save(info)
        return info

    def evict(
        self, session_id: str, session_path: str | None = None
    ) -> SessionInfo:
        """Oznacz sesję jako ``EVICTED``, opcjonalnie zapisując ``session_path``.

        Raises:
            SessionNotFoundError: Gdy sesja nie istnieje.
        """
        info = self._store.get(session_id)
        if info is None:
            raise SessionNotFoundError(session_id)
        info.state = SessionState.EVICTED
        if session_path is not None:
            info.session_path = session_path
        self._store.save(info)
        return info
