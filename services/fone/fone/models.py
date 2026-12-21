"""Pydantic models for RPC bridge communication."""
from __future__ import annotations

import json
import warnings
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import __version__
from .config import DEFAULT_MAX_MESSAGE_BYTES

#: Maksymalna długość treści promptu (32 KB znaków) — wspólna dla API v1 i legacy.
MAX_PROMPT_MESSAGE_LENGTH = 32768

#: Domyślny maksymalny rozmiar treści promptu w UTF-8.
MAX_PROMPT_MESSAGE_BYTES = DEFAULT_MAX_MESSAGE_BYTES
#: Wartość ustawiana przy starcie z ``AppConfig.limits.max_message_bytes``.
_message_byte_limit = MAX_PROMPT_MESSAGE_BYTES


def set_max_message_bytes(limit: int) -> None:
    """Ustaw limit bajtów promptu z konfiguracji startowej.

    Wydzielone od stałej modułowej, żeby konfiguracja env > ``config.json``
    była stosowana po wczytaniu pliku, a nie przy imporcie modułu.
    """
    global _message_byte_limit
    _message_byte_limit = max(1, int(limit))


def get_max_message_bytes() -> int:
    """Zwróć aktualny limit bajtów treści promptu."""
    return _message_byte_limit


def validate_message_bytes(value: str, max_bytes: int | None = None) -> str:
    """Sprawdź rozmiar treści promptu w bajtach UTF-8.

    ``max_length`` Pydantic liczy znaki, więc tekst złożony z wielobajtowych
    znaków mógłby przekroczyć limit bajtów. Ta walidacja domyka lukę.

    Args:
        value: Treść promptu.
        max_bytes: Opcjonalny limit (domyślnie wartość z konfiguracji).

    Raises:
        ValueError: Gdy treść przekracza limit bajtów.
    """
    limit = get_max_message_bytes() if max_bytes is None else max_bytes
    size = len(value.encode("utf-8"))
    if size > limit:
        raise ValueError(f"message exceeds {limit} bytes (got {size})")
    return value


class RpcCommand(BaseModel):
    """Komenda wysyłana do `one --mode rpc` przez stdin."""
    id: str = Field(..., description="Unikalny identyfikator korelacji.")
    type: str = Field(..., description="Typ komendy: prompt, steer, follow_up, abort, wait_for_idle, answer_question, get_pending_questions.")
    message: str | None = Field(None, description="Treść promptu (tylko dla type=prompt).")
    tool: str | None = Field(None, description="Nazwa narzędzia (dla follow_up/steer).")
    tool_input: dict[str, Any] | None = Field(None, description="Argumenty narzędzia (dla follow_up/steer).")
    question_id: str | None = Field(None, description="ID pytania do odpowiedzi (dla answer_question).")
    answer: str | None = Field(None, description="Odpowiedź użytkownika (dla answer_question).")
    attachments: list[str] | None = Field(None, description="Ścieżki do załączników obrazów (dla prompt).")

    def to_json_line(self) -> str:
        """Serializuj do pojedynczego wiersza JSON."""
        return self.model_dump_json()


class RpcResponse(BaseModel):
    """Ramka odpowiedzi od `one --mode rpc` niosąca korelację `id`."""
    id: str | None = Field(None, description="ID korelacji z komendą (str lub None).")
    type: str = Field(default="response", description="Typ ramki — 'response'.")
    command: str = Field(..., description="Nazwa polecenia (np. prompt, abort).")
    success: bool = Field(..., description="Czy polecenie zakończyło się sukcesem.")
    data: Any | None = Field(None, description="Dane odpowiedzi (typu Any).")
    error: str | None = Field(None, description="Komunikat błędu, jeśli success=False.")


class PromptErrorEvent(BaseModel):
    """Asynchroniczny błąd promptu od `one --mode rpc`."""
    type: str = Field(default="prompt_error", description="Typ ramki — 'prompt_error'.")
    request_id: str | None = Field(None, alias="requestId", description="ID requesta, który zwrócił błąd.")
    error: str | None = Field(None, description="Komunikat błędu.")

    model_config = ConfigDict(populate_by_name=True)


class SessionEvent(BaseModel):
    """Zdarzenie sesji od `one --mode rpc` (bez pola `id`)."""
    type: str = Field(..., description="Typ zdarzenia sesji.")
    request_id: str | None = Field(None, alias="requestId", description="Opcjonalne ID requesta.")
    turn_id: str | None = Field(None, alias="turnId", description="Opcjonalne ID turnu.")
    model_config = ConfigDict(extra='allow', populate_by_name=True)

    @classmethod
    def from_json_line(cls, line: str) -> SessionEvent:
        """Dezerializuj z pojedynczego wiersza JSON (zachowanie kompatybilne)."""
        raw = json.loads(line)
        return cls(**raw)


# Deprecated alias — zachowany dla kompatybilności z rpc_bridge.py.
class RpcEvent(SessionEvent):
    """[DEPRECATED] Alias do SessionEvent — stary model z wymaganym `id` jest wadliwy.

    Użyj SessionEvent zamiast RpcEvent.
    """

    def __init__(self, /, **data: Any) -> None:  # noqa: ANN401
        warnings.warn(
            "RpcEvent jest przestarzały; użyj SessionEvent zamiast.",
            DeprecationWarning,
            stacklevel=2,
        )
        super().__init__(**data)


def parse_rpc_line(line: str) -> RpcResponse | PromptErrorEvent | SessionEvent:
    """Parsuj jeden wiersz JSON ze stdout `one --mode rpc`.

    Routing po polu ``type``:
      - ``"response"``        → RpcResponse
      - ``"prompt_error"``    → PromptErrorEvent
      - wszystko inne         → SessionEvent (lenient)

    Raises:
        json.JSONDecodeError: Linia nie jest poprawnym JSON-em.
        ValueError: JSON jest poprawny, ale nie jest obiektem (np. lista,
            liczba albo ``null``).
    """
    raw = json.loads(line)
    if not isinstance(raw, dict):
        raise ValueError("RPC line must be a JSON object")
    typ = raw.get("type")

    if typ == "response":
        return RpcResponse(**raw)
    if typ == "prompt_error":
        return PromptErrorEvent(**raw)
    # SessionEvent — extra='allow' przyjmuje dowolne pola
    return SessionEvent(**raw)


class PromptRequest(BaseModel):
    """Żądanie HTTP do endpointu /prompt."""
    message: str = Field(..., max_length=MAX_PROMPT_MESSAGE_LENGTH, description="Treść promptu do wysłania do agenta.")
    id: str | None = Field(None, description="Niestandardowy ID. Generowany automatycznie, jeśli brak.")

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        """Dopilnuj limitu bajtów UTF-8 (nie tylko liczby znaków)."""
        return validate_message_bytes(value)


class PromptRequestStream(BaseModel):
    """Żądanie HTTP do endpointu /prompt/stream."""
    message: str = Field(..., max_length=MAX_PROMPT_MESSAGE_LENGTH, description="Treść promptu do wysłania do agenta.")
    id: str | None = Field(None, description="Niestandardowy ID. Generowany automatycznie, jeśli brak.")

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        """Dopilnuj limitu bajtów UTF-8 (nie tylko liczby znaków)."""
        return validate_message_bytes(value)


class AbortRequest(BaseModel):
    """Żądanie HTTP do endpointu /abort."""
    id: str = Field(..., description="ID sesji do przerwania.")


class PromptResponse(BaseModel):
    """Odpowiedź z endpointu /prompt."""
    success: bool = Field(..., description="Czy polecenie zakończyło się sukcesem.")
    data: dict[str, Any] = Field(default_factory=dict, description="Dane odpowiedzi (treść, zdarzenia, itp.).")
    error: str | None = Field(None, description="Komunikat błędu, jeśli success=False.")
    events: list[dict[str, Any]] = Field(default_factory=list, description="Lista wszystkich zdarzeń z sesji.")


class ProtocolStatus(BaseModel):
    """Stan handshake'u protokołu RPC (T043) — addytywne pole `/status`.

    Model jest tylko DTO raportowania: żaden jego stan nie blokuje workera ani
    nie wpływa na `/ready`. Pola są opcjonalne, bo odpowiedź `get_protocol_info`
    może nigdy nie nadejść (build ONE bez komendy, timeout, brak `data`).
    """

    state: str = Field(
        ...,
        description="Werdykt handshake'u: ok|mismatch|unsupported|not_queried|disabled.",
    )
    foneProtocolVersion: int = Field(..., description="Wersja protokołu, którą mówi fone.")
    oneProtocolVersion: int | None = Field(
        None, description="Wersja protokołu zgłoszona przez one; None gdy nieznana."
    )
    minProtocolVersion: int | None = Field(None, description="Dolny zakres one; None gdy brak pola.")
    maxProtocolVersion: int | None = Field(None, description="Górny zakres one; None gdy brak pola.")
    oneVersion: str | None = Field(None, description="Release aplikacji one (nie wersja protokołu).")
    capabilityCount: int | None = Field(
        None, description="Liczba zadeklarowanych capabilities; None gdy brak odpowiedzi."
    )
    missingCommands: list[str] = Field(
        default_factory=list, description="Komendy wymagane przez fone, których nie zadeklarowano."
    )
    error: str | None = Field(
        None, description="Zredagowany, ograniczony długością komunikat wyjaśniający werdykt."
    )


class StatusResponse(BaseModel):
    """Odpowiedź z endpointu /status."""
    running: bool = Field(..., description="Czy proces `one` jest uruchomiony.")
    pid: int | None = Field(None, description="PID procesu `one`.")
    active_sessions: int = Field(default=0, description="Liczba aktywnych sesji (oczekujących na odpowiedź).")
    queue_size: int = Field(default=0, description="Liczba zadań w kolejce oczekujących.")
    active_tasks: int = Field(default=0, description="Liczba zadań właśnie wykonywanych.")
    max_concurrent: int = Field(default=1, description="Maksymalna liczba jednoczesnych zadań z config.json.")
    protocol: ProtocolStatus | None = Field(
        default=None,
        description=(
            "Stan handshake'u protokołu RPC (T043): werdykt (`ok|mismatch|unsupported|"
            "not_queried|disabled`), wersja protokołu fone i `one`, liczba zadeklarowanych "
            "capabilities, brakujące komendy i zredagowany komunikat. Nigdy nie blokuje "
            "workera; pole nie było obecne w 1.0.2 (addytywne)."
        ),
    )


class QuestionRequest(BaseModel):
    """Żądanie HTTP do dostarczenia odpowiedzi na pytanie agenta."""
    question_id: str = Field(..., description="ID pytania otrzymanego ze zdarzenia `question`.")
    answer: str = Field(..., description="Odpowiedź użytkownika.")


class HealthResponse(BaseModel):
    """Odpowiedź z endpointu /health (liveness)."""
    status: str = Field(default="ok", description="Stan procesu HTTP: ok.")
    version: str = Field(default=__version__, description="Wersja bridge.")


class ReadyResponse(BaseModel):
    """Odpowiedź z endpointu /ready (readiness)."""
    ready: bool = Field(..., description="Czy usługa gotowa przyjmować ruch.")
    checks: dict[str, bool | None] = Field(
        default_factory=dict,
        description=(
            "Wyniki checków: db, process_pool, model_reachable. Klucz `dead_workers` "
            "pojawia się tylko przy awarii workera sesji (addytywne, issue #58)."
        ),
    )
    reasons: list[str] = Field(
        default_factory=list, description="Czytelne powody degradacji."
    )
    version: str = Field(default=__version__, description="Wersja bridge.")


# ── Session API v1 models ────────────────────────────────────────────────


class SessionCreateRequest(BaseModel):
    """Żądanie HTTP do endpointu POST /v1/sessions."""
    name: str | None = Field(None, max_length=200, description="Opcjonalna nazwa sesji (max 200 znaków).")


class SessionResponse(BaseModel):
    """Odpowiedź z endpointów sesji — pojedyncza sesja."""
    session_id: str = Field(..., description="Unikalny identyfikator sesji (hex, 32 znaki).")
    name: str | None = Field(None, description="Nazwa sesji lub None.")
    cwd: str = Field(..., description="Ścieżka katalogu workspace.")
    session_path: str | None = Field(None, description="Ścieżka pliku sesji `one` lub None.")
    created_at: float = Field(..., description="Timestamp utworzenia (Unix epoch).")
    last_used_at: float = Field(..., description="Timestamp ostatniego użycia (Unix epoch).")
    state: str = Field(..., description="Stan sesji: idle, running, evicted.")


class SessionListResponse(BaseModel):
    """Odpowiedź z endpointu GET /v1/sessions — lista sesji."""
    sessions: list[SessionResponse] = Field(..., description="Posortowana lista sesji.")


class SessionControlRequest(BaseModel):
    """Żądanie sterowania sesją (steer / follow-up) — wyłącznie tekst."""
    message: str = Field(
        ...,
        min_length=1,
        max_length=MAX_PROMPT_MESSAGE_LENGTH,
        description="Treść komunikatu sterującego (bez załączników).",
    )

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        """Dopilnuj limitu bajtów UTF-8 (nie tylko liczby znaków)."""
        return validate_message_bytes(value)


class SessionControlResponse(BaseModel):
    """Potwierdzenie przyjęcia komendy sterującej."""
    session_id: str = Field(..., description="ID sesji.")
    command: str = Field(..., description="Komenda: steer, follow_up albo abort.")
    accepted: bool = Field(default=True, description="Czy komenda została przekazana workerowi.")


class SessionMessagesResponse(BaseModel):
    """Historia wiadomości sesji."""
    session_id: str = Field(..., description="ID sesji.")
    messages: list[dict[str, Any]] = Field(
        default_factory=list, description="Wiadomości sesji w formacie `one`."
    )


class SessionQuestionsResponse(BaseModel):
    """Pytania sesji oczekujące na odpowiedź."""
    session_id: str = Field(..., description="ID sesji.")
    questions: list[Any] = Field(
        default_factory=list, description="Pytania zwrócone przez `get_pending_questions`."
    )


# ── Prompt jobs API v1 ────────────────────────────────────────────────────


class PromptJobRequest(BaseModel):
    """Żądanie utworzenia asynchronicznego joba promptu."""
    message: str = Field(..., min_length=1, max_length=MAX_PROMPT_MESSAGE_LENGTH)
    attachments: list[str] | None = Field(None, max_length=4)

    @field_validator("message")
    @classmethod
    def _validate_message_bytes(cls, value: str) -> str:
        """Dopilnuj limitu bajtów UTF-8 (nie tylko liczby znaków)."""
        return validate_message_bytes(value)


class JobError(BaseModel):
    """Błąd zakończonego joba."""
    code: str
    message: str | None = None


class JobResponse(BaseModel):
    """Pełny stan joba zwracany przez polling."""
    job_id: str
    session_id: str
    status: str
    message: str
    result_text: str | None = None
    error: JobError | None = None
    question: str | None = None
    events_count: int
    transcript_truncated: bool = False
    created_at: float
    started_at: float | None = None
    finished_at: float | None = None
    transcript: list[dict[str, Any]] | None = None


class JobListResponse(BaseModel):
    """Lista jobów."""
    jobs: list[JobResponse]


class JobSubmitResponse(BaseModel):
    """Skrócona odpowiedź po przyjęciu joba."""
    job_id: str
    session_id: str
    status: str


class JobAbortResponse(BaseModel):
    """Skrócona odpowiedź po zleceniu abortu."""
    job_id: str
    status: str


# ── Attachments API v1 ───────────────────────────────────────────────────


class AttachmentUploadResponse(BaseModel):
    """Odpowiedź endpointu uploadu załączników."""
    attachment_ids: list[str] = Field(
        ..., description="ID załączników do użycia w prompt.attachments."
    )
    paths: list[str] = Field(
        ..., description="Ścieżki zapisanych plików na serwerze."
    )
