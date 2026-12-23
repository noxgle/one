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
    # Opcjonalne pola komend grafowych (T016–T022). Wysyłane tylko gdy ustawione;
    # model musi je serializować, bo ONE czyta graphId/taskId/runId/offset/limit/revision.
    graphId: str | None = Field(None, description="ID grafu (get_task_graph*, cancel_task).")
    taskId: str | None = Field(None, description="ID zadania (cancel_task).")
    runId: str | None = Field(None, description="ID historycznego runu (run_history_page).")
    resumeId: str | None = Field(None, description="Idempotency key jawnego resume_task.")
    offset: int | None = Field(None, description="Offset stronicowania.")
    limit: int | None = Field(None, description="Limit stronicowania.")
    revision: int | None = Field(None, description="Oczekiwana rewizja snapshotu.")
    # Opcjonalne pola polityki subagentów i mediacji pytań (sekcja 19).
    enabled: bool | None = Field(None, description="Polityka subagentów: enabled.")
    scope: str | None = Field(None, description="Zakres polityki: global|run.")
    approvalId: str | None = Field(None, description="ID zatwierdzenia (approval_resolve).")
    approved: bool | None = Field(None, description="Decyzja approval_resolve.")
    reason: str | None = Field(None, description="Powód decyzji approval_resolve.")
    epoch: int | None = Field(None, description="Epoka approval_resolve.")
    requestId: str | None = Field(None, description="ID żądania parent input.")
    cancelled: bool | None = Field(None, description="Czy odpowiedź anuluje żądanie.")
    resolution: str | None = Field(None, description="Rozstrzygnięcie parent input.")

    _OPTIONAL_GRAPH_FIELDS = (
        "graphId", "taskId", "runId", "resumeId", "offset", "limit", "revision",
        "enabled", "scope", "requestId", "cancelled", "resolution",
        "approvalId", "approved", "reason", "epoch",
    )

    def to_json_line(self) -> str:
        """Serializuj do pojedynczego wiersza JSON (pomija nieużywane pola grafowe)."""
        data = json.loads(self.model_dump_json())
        for key in self._OPTIONAL_GRAPH_FIELDS:
            if data.get(key) is None:
                data.pop(key, None)
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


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
    graphAvailable: bool | None = Field(
        None, description="Czy handshake zgłosił opcjonalne komendy grafowe; None gdy nieznane."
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
    one_run_id: str | None = None
    graph_id: str | None = None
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


# ── Graph API v1 (T022) ──────────────────────────────────────────────────


class ExecutionTreeNode(BaseModel):
    """Węzeł drzewa wykonania RunContext (DTO z ONE, bez referencji runtime)."""
    model_config = ConfigDict(extra="allow")

    nodeId: str | None = None
    parentNodeId: str | None = None
    sessionId: str | None = None
    depth: int | None = None
    state: str | None = None
    reason: str | None = None


class ExecutionTreeResponse(BaseModel):
    """Stronicowany widok execution tree dla joba albo runu."""
    job_id: str | None = None
    run_id: str | None = None
    available: bool = True
    historical: bool = False
    revision: int | None = None
    offset: int = 0
    nextOffset: int | None = None
    totalNodes: int = 0
    nodes: list[ExecutionTreeNode] = Field(default_factory=list)


class TaskGraphDependency(BaseModel):
    taskId: str
    dependsOn: str
    condition: str = "success"


class TaskGraphAttempt(BaseModel):
    model_config = ConfigDict(extra="allow")

    attemptId: str
    taskId: str | None = None
    number: int | None = None
    status: str | None = None
    runNodeId: str | None = None
    sessionId: str | None = None


class TaskGraphNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    taskId: str
    title: str | None = None
    status: str | None = None
    derived: str | None = None
    derivedReason: str | None = None
    attempts: list[TaskGraphAttempt] = Field(default_factory=list)


class TaskGraphResponse(BaseModel):
    """Read-only snapshot Task DAG z ONE (FONE nie przechowuje zależności)."""
    available: bool = True
    graphId: str | None = None
    session_id: str | None = None
    one_session_id: str | None = None
    title: str | None = None
    revision: int | None = None
    taskCount: int = 0
    dependencyCount: int = 0
    statusCounts: dict[str, int] = Field(default_factory=dict)
    offset: int = 0
    nextOffset: int | None = None
    totalTasks: int | None = None
    stale: bool = False
    tasks: list[TaskGraphNode] = Field(default_factory=list)
    dependencies: list[TaskGraphDependency] = Field(default_factory=list)
    states: dict[str, Any] = Field(default_factory=dict)


class TaskCancelResponse(BaseModel):
    """Wynik delegacji anulowania taska do ONE."""
    accepted: bool
    graphId: str
    taskId: str
    run_id: str | None = None


class TaskResumeResponse(BaseModel):
    """Wynik delegacji jawnego wznowienia taska do ONE.

    ``accepted`` = żądanie zapisane, ``scheduled`` = przebieg grafu przejął graf,
    ``dispatched`` = powstała nowa próba zadania. ONE nie deklaruje dispatchu,
    który nie nastąpił (np. przy wyłączonej polityce subagentów).
    """
    accepted: bool
    idempotent: bool = False
    graphId: str
    taskId: str
    resumeId: str | None = None
    status: str | None = None
    reason: str | None = None
    scheduled: bool = False
    dispatched: bool = False
    willDispatch: bool = False
    run_id: str | None = None


# ── Subagent policy / parent-input mediation / approvals (opcjonalne) ─────


class SubagentPolicyResponse(BaseModel):
    enabled: bool
    effectiveEnabled: bool
    processCapabilityEnabled: bool
    settingsEnabled: bool
    runEnabled: bool
    hardDisabled: bool
    pausedReason: str | None = None
    dispatchPaused: str | None = None
    source: str | None = None


class SubagentPolicyUpdateRequest(BaseModel):
    enabled: bool
    scope: str = "global"


class ParentInputRequestItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    requestId: str
    taskId: str | None = None
    attemptId: str | None = None
    graphId: str | None = None
    question: str | None = None
    reason: str | None = None
    blocking: bool | None = None
    recommendation: str | None = None
    alternatives: list[str] = Field(default_factory=list)
    sourceSessionId: str | None = None
    sourceRunNodeId: str | None = None
    parentSessionId: str | None = None
    status: str | None = None
    answer: str | None = None
    cancelled: bool | None = None
    resolution: str | None = None


class ParentInputListResponse(BaseModel):
    session_id: str
    available: bool = True
    requests: list[ParentInputRequestItem] = Field(default_factory=list)


class ParentInputAnswerRequest(BaseModel):
    answer: str = ""
    cancelled: bool = False
    resolution: str = "answered"


class ParentInputAnswerResponse(BaseModel):
    accepted: bool
    requestId: str
    idempotent: bool = False
    status: str | None = None
    resolution: str | None = None
    answeredBy: str | None = None


class ApprovalResolveRequest(BaseModel):
    approved: bool
    reason: str = ""
    epoch: int


class ApprovalResolveResponse(BaseModel):
    accepted: bool


class PendingApprovalItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    approvalId: str
    tool: str
    origin: str | None = None
    epoch: int | None = None
    sessionId: str | None = None
    taskId: str | None = None
    attemptId: str | None = None
    graphId: str | None = None
    runNodeId: str | None = None
    subagent: bool | None = None


class PendingApprovalsResponse(BaseModel):
    session_id: str
    approvals: list[PendingApprovalItem] = Field(default_factory=list)
