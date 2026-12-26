"""Domena asynchronicznych jobów promptów i ich kolejka per sesja."""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from .errors import CODE_WORKER_UNAVAILABLE
from .logging_conf import log_context
from .metrics import job_duration_seconds, jobs_total
from .redact import redact_exception
from .sessions import SessionInfo, SessionNotFoundError, SessionRegistry, SessionState
from .worker import (
    ControlCommandError,
    IdleEvictor,
    JobInterruptedError,
    SessionWorker,
    WorkerDeadError,
    WorkerNotRunningError,
    WorkerState,
)

logger = logging.getLogger(__name__)


def _dead_worker_message(exc: WorkerDeadError) -> str:
    """Komunikat błędu martwego workera z realną przyczyną zgonu procesu.

    `Worker dead after N attempts` mówi tylko o liczbie prób. Ogon stderr procesu
    (zredagowany i obcięty przez most) podaje powód, którego operator inaczej
    znajdzie wyłącznie w logu `DEBUG` (issue #58). Bez ogona tekst jest identyczny
    jak wcześniej.
    """
    message = str(exc)
    cause = exc.primary_cause()
    return f"{message} (last process stderr: {cause})" if cause else message


class JobStatus(str, Enum):
    """Stan wykonywania joba promptu."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMEOUT = "timeout"
    ABORTED = "aborted"
    INTERRUPTED = "interrupted"
    AWAITING_INPUT = "awaiting_input"


TERMINAL_JOB_STATUSES = frozenset({
    JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.TIMEOUT,
    JobStatus.ABORTED, JobStatus.INTERRUPTED, JobStatus.AWAITING_INPUT,
})


@dataclass
class Job:
    """Trwały w pamięci opis pojedynczego promptu."""

    session_id: str
    message: str
    attachments: list[str] = field(default_factory=list)
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: JobStatus = JobStatus.QUEUED
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result_text: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    question: str | None = None
    transcript: list[dict[str, Any]] = field(default_factory=list)
    events_count: int = 0
    transcript_truncated: bool = False
    transcript_loaded: bool = True
    idempotency_key: str | None = None
    one_run_id: str | None = None
    graph_id: str | None = None

    def to_dict(self, include_transcript: bool = False) -> dict[str, Any]:
        """Zwróć reprezentację API, opcjonalnie z pełnym transcriptem."""
        result: dict[str, Any] = {
            "job_id": self.job_id, "session_id": self.session_id,
            "status": self.status.value, "message": self.message,
            "result_text": self.result_text,
            "error": ({"code": self.error_code, "message": self.error_message}
                      if self.error_code is not None else None),
            "question": self.question,
            "one_run_id": self.one_run_id,
            "graph_id": self.graph_id,
            "events_count": max(self.events_count, len(self.transcript)),
            "transcript_truncated": self.transcript_truncated,
            "created_at": self.created_at, "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
        if include_transcript:
            result["transcript"] = self.transcript
        return result


class JobStore(Protocol):
    """Minimalny magazyn jobów gotowy do zastąpienia przez SQLite."""
    def save(self, job: Job) -> None: ...
    def get(self, job_id: str) -> Job | None: ...
    def list(self, session_id: str | None = None, status: JobStatus | None = None,
             limit: int | None = None) -> list[Job]: ...
    def append_events(self, job_id: str, events: list[dict[str, Any]]) -> bool: ...
    def get_events(self, job_id: str) -> list[dict[str, Any]]: ...
    def flush_events(self, job_id: str) -> None: ...
    def get_by_idempotency_key(self, key: str) -> Job | None: ...
    def release_expired_idempotency_keys(self, cutoff: float) -> int: ...


class InMemoryJobStore:
    """Prosty magazyn jobów w pamięci procesu.

    Transkrypt rośnie w pamięci, ale respektuje ten sam limit bajtów co
    magazyn SQLite, żeby zachowanie API było spójne w testach i w dev.
    """

    def __init__(self, max_transcript_bytes: int = 5 * 1024 * 1024) -> None:
        self._jobs: dict[str, Job] = {}
        self._sizes: dict[str, int] = {}
        self._max_transcript_bytes = max(0, int(max_transcript_bytes))

    def save(self, job: Job) -> None:
        self._jobs[job.job_id] = job
        self._sizes.setdefault(job.job_id, 0)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def list(self, session_id: str | None = None, status: JobStatus | None = None,
             limit: int | None = None) -> list[Job]:
        jobs = [j for j in self._jobs.values()
                if (session_id is None or j.session_id == session_id)
                and (status is None or j.status == status)]
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return jobs[:limit] if limit is not None else jobs

    def append_events(self, job_id: str, events: list[dict[str, Any]]) -> bool:
        """Dopisz eventy, dopóki mieszczą się w limicie bajtów."""
        job = self._jobs.get(job_id)
        if job is None:
            raise KeyError(f"Job not found in store: {job_id}")
        if job.transcript_truncated:
            return True

        size = self._sizes.get(job_id, 0)
        added = 0
        for event in events:
            line = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            event_size = len(line.encode("utf-8"))
            if size + event_size > self._max_transcript_bytes:
                job.transcript_truncated = True
                break
            job.transcript.append(event)
            size += event_size
            added += 1
        self._sizes[job_id] = size
        if added:
            job.transcript_loaded = True
        return job.transcript_truncated

    def get_events(self, job_id: str) -> list[dict[str, Any]]:
        """Zwróć zapisany transkrypt joba."""
        job = self._jobs.get(job_id)
        return list(job.transcript) if job is not None else []

    def flush_events(self, job_id: str) -> None:
        """No-op — transkrypt w pamięci jest zawsze aktualny."""

    def get_by_idempotency_key(self, key: str) -> Job | None:
        """Znajdź job po kluczu idempotencji."""
        return next(
            (job for job in self._jobs.values() if job.idempotency_key == key),
            None,
        )

    def release_expired_idempotency_keys(self, cutoff: float) -> int:
        """Zwolnij klucze jobów starszych niż ``cutoff``; zwróć liczbę."""
        released = 0
        for job in self._jobs.values():
            if job.idempotency_key is not None and job.created_at < cutoff:
                job.idempotency_key = None
                released += 1
        return released


class QueueFullError(Exception):
    """Kolejka oczekujących promptów sesji osiągnęła limit."""


class JobNotFoundError(Exception):
    """Żądany job nie istnieje."""


class JobAlreadyFinishedError(Exception):
    """Próba przerwania terminalnego joba."""


class IdempotencyConflictError(Exception):
    """Ten sam klucz idempotencji użyty dla innego żądania."""


class JobWallclockExceeded(TimeoutError):
    """Job przekroczył twardy limit czasu tury (``job_wallclock_max``)."""


class JobManager:
    """Szereguje prompty FIFO per sesja z globalnym limitem wykonania."""
    def __init__(self, registry: SessionRegistry, store: JobStore, *, one_home_dir: Path,
                 rpc_command: list[str] | None = None,
                 worker_factory: Callable[[SessionInfo], SessionWorker] | None = None,
                 command_timeout: float = 120.0, accept_timeout: float = 10.0,
                 text_fetch_timeout: float = 10.0, max_queued_per_session: int = 10,
                 max_running_jobs: int = 8, idle_timeout: float = 900.0,
                 evictor_interval: float = 30.0,
                 event_flush_interval: float = 1.0,
                 idempotency_ttl: float = 86400.0,
                 job_wallclock_max: float = 1800.0,
                 protocol_handshake: bool = True,
                 protocol_timeout: float = 10.0,
                 time_func: Callable[[], float] | None = None) -> None:
        self.registry, self.store = registry, store
        self.one_home_dir, self.rpc_command = one_home_dir, rpc_command
        self.worker_factory = worker_factory
        self.command_timeout, self.accept_timeout = command_timeout, accept_timeout
        self.text_fetch_timeout = text_fetch_timeout
        self.job_wallclock_max = max(0.0, float(job_wallclock_max))
        self.max_queued_per_session = max(0, int(max_queued_per_session))
        self._event_flush_interval = max(0.01, float(event_flush_interval))
        self._idempotency_ttl = max(0.0, float(idempotency_ttl))
        self._protocol_handshake = bool(protocol_handshake)
        self._protocol_timeout = max(0.1, float(protocol_timeout))
        self._time = time_func or time.time
        self._semaphore = asyncio.Semaphore(max(1, int(max_running_jobs)))
        self._queues: dict[str, asyncio.Queue[Job]] = {}
        self._consumer_tasks: dict[str, asyncio.Task[None]] = {}
        self._consumer_locks: dict[str, asyncio.Lock] = {}
        self._workers: dict[str, SessionWorker] = {}
        self._evictor = IdleEvictor(lambda: list(self._workers.values()), registry=registry,
                                    idle_timeout=idle_timeout, interval=evictor_interval)
        self._started = False
        self._shutdown = False
        #: Ostatni sukces / błąd upstream — podstawa dla ``/ready``.
        self._last_model_success_at: float | None = None
        self._last_model_failure_at: float | None = None
        # Live job-event subscribers for the optional SSE stream (job-scoped).
        self._event_subscribers: dict[str, set[asyncio.Queue[tuple[int, dict[str, Any], bool]]]] = {}
        #: Persistence failures per job (an explicit gap signal, R9-006).
        self._persistence_failures: dict[str, int] = {}

    def start(self) -> None:
        """Uruchom okresową eksmisję nieaktywnych workerów."""
        if not self._started:
            self._shutdown = False
            self._evictor.start()
            self._started = True

    async def shutdown(self) -> None:
        """Anuluj konsumentów, evictor i zatrzymaj wszystkie workery."""
        if self._shutdown:
            return
        self._shutdown = True
        tasks = list(self._consumer_tasks.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._consumer_tasks.clear()
        await self._evictor.stop()
        for worker in list(self._workers.values()):
            try:
                await worker.stop()
            except Exception:
                logger.warning("worker.stop failed during shutdown", exc_info=True)
        self._started = False

    def submit(self, session_id: str, message: str, attachments: list[str] | None = None,
               *, idempotency_key: str | None = None) -> Job:
        """Dodaj job do kolejki sesji i zwróć go bez czekania na wynik.

        Gdy podano ``idempotency_key``, najpierw zwalniane są klucze starsze
        niż TTL, a powtórzone żądanie (ta sama sesja + wiadomość + załączniki)
        zwraca istniejący job bez tworzenia nowej pracy.

        Raises:
            SessionNotFoundError: Sesja nie istnieje.
            QueueFullError: Kolejka sesji osiągnęła limit.
            IdempotencyConflictError: Klucz użyty dla innego żądania.
        """
        if self.registry.get(session_id) is None:
            raise SessionNotFoundError(session_id)

        normalized_attachments = list(attachments or [])
        if idempotency_key is not None:
            self.store.release_expired_idempotency_keys(
                self._time() - self._idempotency_ttl
            )
            existing = self.store.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                if (
                    existing.session_id == session_id
                    and existing.message == message
                    and existing.attachments == normalized_attachments
                ):
                    return existing
                raise IdempotencyConflictError(
                    "Idempotency-Key reused with a different request: "
                    f"{idempotency_key}"
                )

        queued = self.store.list(session_id=session_id, status=JobStatus.QUEUED)
        if len(queued) >= self.max_queued_per_session:
            raise QueueFullError(f"Queue full for session {session_id}")
        job = Job(session_id=session_id, message=message,
                  attachments=normalized_attachments,
                  created_at=self._time(), idempotency_key=idempotency_key)
        self.store.save(job)
        queue = self._queues.setdefault(session_id, asyncio.Queue())
        queue.put_nowait(job)
        self._ensure_consumer(session_id)
        return job

    def get(self, job_id: str, *, include_transcript: bool = False) -> Job | None:
        """Zwróć job; opcjonalnie doładuj transkrypt z magazynu."""
        job = self.store.get(job_id)
        if job is not None and include_transcript and not job.transcript_loaded:
            job.transcript = self.store.get_events(job_id)
            job.transcript_loaded = True
        return job

    def list_jobs(self, session_id: str | None = None, status: JobStatus | None = None,
                  limit: int | None = None) -> list[Job]:
        return self.store.list(session_id, status, limit)

    def job_for_graph(self, job_id: str) -> Job | None:
        """Zwróć job do odczytu graph API (bez uruchamiania workera)."""
        return self.store.get(job_id)

    async def abort(self, job_id: str) -> Job:
        """Anuluj job oczekujący lub przekaż abort aktualnemu workerowi."""
        job = self.store.get(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        if job.status in TERMINAL_JOB_STATUSES:
            raise JobAlreadyFinishedError(job_id)
        if job.status == JobStatus.QUEUED:
            job.status, job.finished_at = JobStatus.ABORTED, self._time()
            self.store.save(job)
            return job
        worker = self._workers.get(job.session_id)
        if worker is not None:
            # Stan RUNNING jest ustawiany przed lazy startem workera.  Krótko
            # ustępujemy pętli zdarzeń, aby abort wysłany zaraz po 202 nie
            # przegrał wyścigu z pierwszym spawnem procesu.
            for attempt in range(100):
                try:
                    await worker.abort()
                    break
                except (WorkerNotRunningError, ControlCommandError, TimeoutError):
                    if attempt == 99 or job.status in TERMINAL_JOB_STATUSES:
                        logger.warning("%s: abort worker failed", job_id, exc_info=True)
                        break
                    await asyncio.sleep(0.01)
        return job

    def get_worker(self, session_id: str) -> SessionWorker | None:
        """Zwróć workera istniejącej sesji, na potrzeby DELETE routera."""
        return self._workers.get(session_id) if self.registry.get(session_id) is not None else None

    def queue_depths(self) -> dict[str, int]:
        """Liczba jobów oczekujących w kolejce każdej sesji (metryka)."""
        return {
            session_id: queue.qsize()
            for session_id, queue in self._queues.items()
            if queue.qsize() > 0
        }

    def dead_worker_count(self) -> int:
        """Liczba workerów sesji pozostających w pulpie w stanie ``DEAD``.

        Martwy wpis jest podmieniany przy następnym jobie tej sesji, więc liczba
        mówi o awarii do zobaczenia przez operatora, a nie o trwałym zepsuciu
        sesji. Bez RPC i bez blokowania — dla ``/ready`` i ``/metrics``.
        """
        return sum(
            1 for worker in self._workers.values() if worker.state is WorkerState.DEAD
        )

    def model_health(self) -> dict[str, Any]:
        """Best-effort status modelu na podstawie ostatnich jobów.

        Nie wykonuje żadnego wywołania RPC (readiness nie może blokować),
        tylko raportuje wynik ostatniej tury: sukces, błąd upstream albo
        ``None``, gdy od startu nie było jeszcze żadnego joba.
        """
        last_success = self._last_model_success_at
        last_failure = self._last_model_failure_at
        reachable: bool | None
        if last_failure is not None and (
            last_success is None or last_failure >= last_success
        ):
            reachable = False
        elif last_success is not None:
            reachable = True
        else:
            reachable = None
        return {
            "reachable": reachable,
            "last_success_at": last_success,
            "last_failure_at": last_failure,
        }

    def _record_model_outcome(self, job: Job) -> None:
        """Zapamiętaj wynik joba na potrzeby ``model_health()``.

        Tylko `upstream_error` jest usterką modelu. `worker_unavailable` opisuje
        agenta, który nie wstał (crash-loop, uszkodzony plik sesji) — liczenie go
        jako awarii providera każe `/ready` meldować `model_reachable: false`, gdy
        model nie ma z tym nic wspólnego (issue #58).
        """
        now = self._time()
        if job.status in (JobStatus.SUCCEEDED, JobStatus.AWAITING_INPUT):
            self._last_model_success_at = now
        elif (
            job.status == JobStatus.FAILED
            and job.error_code == "upstream_error"
        ):
            self._last_model_failure_at = now

    def get_or_create_worker(self, session_id: str) -> SessionWorker:
        """Zwróć workera sesji, tworząc go leniwie (bez startu procesu).

        Używane przez endpointy tylko-do-odczytu (np. historia wiadomości),
        które mają działać także po eksmisji workera. Metoda jest synchroniczna
        i nie ma punktów ``await`` między sprawdzeniem a zapisem, więc w jednej
        pętli zdarzeń nie ma wyścigu z ``_run_job``.

        Raises:
            SessionNotFoundError: Sesja nie istnieje (np. została usunięta).
        """
        info = self.registry.get(session_id)
        if info is None:
            raise SessionNotFoundError(session_id)
        worker = self._workers.get(session_id)
        if worker is None:
            worker = self._make_worker(info)
            self._workers[session_id] = worker
        return worker

    @staticmethod
    def _capture_references(job: Job, event: dict[str, Any]) -> None:
        """Ustaw referencje job -> one_run_id/graph_id z jawnych zdarzen ONE.

        Nigdy z session_id. Duplikat zdarzenia nie nadpisuje ustalonego mapowania.
        """
        event_type = event.get("type")
        if event_type in {"agent_start", "agent_end"} and job.one_run_id is None:
            run_id = event.get("runId")
            if isinstance(run_id, str) and run_id:
                job.one_run_id = run_id
        if isinstance(event_type, str) and event_type.startswith("task_") and job.graph_id is None:
            graph_id = event.get("graphId")
            if isinstance(graph_id, str) and graph_id:
                job.graph_id = graph_id

    def _record_event(self, job: Job, event: dict[str, Any]) -> None:
        """Dopisz pojedynczy event do magazynu (callback bridge'a).

        Błąd persystencji nie może przerwać czytania stdout procesu `one`:
        logujemy go, a job kończy się z tym, co udało się zapisać.

        Każdy event dostaje trwały, monotoniczny numer ``seq`` (``events_count``
        po inkrementacji). Numer jest dołączany do kolejki subskrybenta, żeby
        strumień SSE mógł deduplikować eventy względem już odtworzonej historii
        i nie zgubić eventu powstałego w oknie replay/live.
        """
        self._capture_references(job, event)
        job.events_count += 1
        seq = job.events_count
        # Always hand the event to the store: a truncated transcript stops
        # persisting bytes but must keep counting events, so an early return on
        # ``job.transcript_truncated`` would freeze ``events_count`` (and the
        # durable SSE sequence) as soon as the byte limit is hit.
        persisted = True
        truncated = False
        try:
            truncated = self.store.append_events(job.job_id, [event])
        except Exception:
            # Persistence failure is not silent: clients get an explicit gap
            # marker in the next ``stream_meta`` (R9-006).
            persisted = False
            self._persistence_failures[job.job_id] = self._persistence_failures.get(job.job_id, 0) + 1
            logger.warning(
                "%s: failed to persist job event", job.job_id, exc_info=True
            )
        else:
            if truncated:
                job.transcript_truncated = True
        for subscriber in list(self._event_subscribers.get(job.job_id, ())):
            try:
                subscriber.put_nowait((seq, event, persisted))
            except Exception:
                pass

    async def _flush_job_events(self, job_id: str) -> None:
        """Okresowo zapisuj bufor eventów (niezależnie od nowych zdarzeń)."""
        while True:
            await asyncio.sleep(self._event_flush_interval)
            try:
                self.store.flush_events(job_id)
            except Exception:
                logger.warning(
                    "%s: periodic event flush failed", job_id, exc_info=True
                )

    def job_events_page(self, job_id: str, after_seq: int = 0,
                        limit: int = 200) -> list[dict[str, Any]]:
        """Return persisted job events (bounded) for replay/SSE catch-up."""
        events = self.store.get_events(job_id)
        start = max(0, int(after_seq))
        return events[start:start + max(1, int(limit))]

    async def job_event_stream(self, job_id: str, *, after_seq: int = 0,
                               max_seconds: float = 30.0,
                               poll_interval: float = 0.25) -> Any:
        """Async generator of job events: metadata first, then replay + live.

        The subscriber queue is registered *before* the history read and before
        the first frame is produced, so an event recorded while the client is
        connecting cannot be lost (ADR-014/R9-004).  The first item yielded is a
        metadata snapshot computed after the subscription
        (``("__stream_meta__", meta)``); afterwards every event is yielded as
        ``(seq, event)`` with its durable sequence, and live items whose
        sequence is not above the replayed prefix are dropped (dedup, R9-006).
        """
        job = self.store.get(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        subscriber: asyncio.Queue[tuple[int, dict[str, Any], bool]] = asyncio.Queue()
        self._event_subscribers.setdefault(job_id, set()).add(subscriber)
        try:
            yield "__stream_meta__", self.job_event_stream_meta(job_id, after_seq=after_seq)
            try:
                self.store.flush_events(job_id)
            except Exception:
                pass
            last = max(0, int(after_seq))
            for index, event in enumerate(self.store.get_events(job_id), start=1):
                if index <= last:
                    continue
                last = index
                yield last, event
            deadline = asyncio.get_running_loop().time() + max(0.01, max_seconds)
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return
                try:
                    item_seq, event, persisted = await asyncio.wait_for(
                        subscriber.get(), timeout=min(poll_interval, remaining),
                    )
                except TimeoutError:
                    job = self.store.get(job_id)
                    if job is not None and job.status in TERMINAL_JOB_STATUSES:
                        try:
                            self.store.flush_events(job_id)
                        except Exception:
                            pass
                        for index, event in enumerate(
                            self.store.get_events(job_id), start=1,
                        ):
                            if index <= last:
                                continue
                            last = index
                            yield last, event
                        return
                    continue
                if item_seq <= last:
                    # Already replayed from history: deduplicate by durable seq.
                    continue
                if not persisted:
                    # A gap cannot be replayed by sequence: announce it and let
                    # the client resume after the highest produced sequence.
                    self._persistence_failures.setdefault(job_id, 0)
                    yield item_seq, event
                    last = item_seq
                    yield "__stream_meta__", self.job_event_stream_meta(job_id, after_seq=last)
                    continue
                last = item_seq
                yield last, event
        finally:
            self._event_subscribers.get(job_id, set()).discard(subscriber)
            if not self._event_subscribers.get(job_id):
                self._event_subscribers.pop(job_id, None)

    def job_event_stream_meta(self, job_id: str, *, after_seq: int = 0) -> dict[str, Any]:
        """Expose event-retention semantics for the optional SSE stream (variant A).

        The transcript is bounded: once its byte limit is hit, later events are
        delivered live but are not persisted.  A reconnect can therefore replay
        only the persisted prefix.  This metadata tells the client explicitly
        that history is truncated, where the persisted range starts and whether
        the requested ``after_seq`` falls outside it (``replayUnavailable``).
        """
        job = self.store.get(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        try:
            self.store.flush_events(job_id)
        except Exception:
            pass
        persisted = self.store.get_events(job_id)
        requested = max(0, int(after_seq))
        history_truncated = bool(job.transcript_truncated)
        # A gap exists when the requested cursor sits beyond the persisted
        # prefix while more events were recorded than are replayable.
        replay_unavailable = bool(
            history_truncated and requested > len(persisted)
        )
        failures = int(self._persistence_failures.get(job_id, 0))
        return {
            "jobId": job_id,
            "eventsCount": int(job.events_count),
            "latestProducedSeq": int(job.events_count),
            "persistedEvents": len(persisted),
            # Highest sequence that is reachable by replay; a persistence
            # failure can make it lower than the produced sequence.
            "persistedThroughSeq": len(persisted),
            "earliestSeq": 1 if persisted else None,
            "latestSeq": len(persisted) if persisted else None,
            "requestedAfterSeq": requested,
            "historyTruncated": history_truncated,
            "replayUnavailable": replay_unavailable,
            "persistenceFailures": failures,
            "persistenceGap": bool(failures) or bool(
                history_truncated and int(job.events_count) > len(persisted)
            ),
            "semantics": "replay guarantees only the persisted prefix; live events are not replayable",
        }

    def _ensure_consumer(self, session_id: str) -> None:
        task = self._consumer_tasks.get(session_id)
        if task is None or task.done():
            self._consumer_tasks[session_id] = asyncio.create_task(self._consume(session_id))

    def _remember_session_path(
        self, session_id: str, worker: SessionWorker | None
    ) -> None:
        """Zapisz ``session_path`` workera w rejestrze (best-effort).

        Wywoływane po starcie workera i w ``finally`` joba, żeby ścieżka
        pliku sesji przetrwała restart także wtedy, gdy job nie zdąży się
        zakończyć.
        """
        if worker is None or worker.session_path is None:
            return
        try:
            if self.registry.get(session_id) is None:
                return
            self.registry.set_session_path(session_id, worker.session_path)
        except SessionNotFoundError:
            pass
        except Exception:
            logger.warning(
                "%s: failed to persist session_path", session_id, exc_info=True
            )

    async def _worker_for_job(self, info: SessionInfo) -> SessionWorker:
        """Zwróć workera sesji na potrzeby joba, zastępując workera DEAD.

        Worker, który wyczerpał próby restartu, zostaje w stanie ``DEAD`` na
        zawsze: ``ensure_ready()`` zgłasza ``WorkerDeadError`` i nigdy więcej
        nie spawnuje procesu. Jeśli taki obiekt pozostaje w mapie workerów,
        każdy następny job tej sesji kończy się ``worker_unavailable``
        (``Worker dead after N attempts``) aż do restartu procesu FONE, więc
        sesja jest bezpowrotnie martwa nawet po naprawieniu jej pliku JSONL.

        Martwy wpis zostaje tu zastąpiony świeżym workerem (ten sam
        ``session_path`` z rejestru), a stary obiekt zatrzymany. Podmiana jest
        bezpieczna, bo ``_consume`` serwuje joby jednej sesji po jednym, a
        globalny semafor ogranicza liczbę jobów — w tym miejscu nie ma aktywnego
        joba tej sesji, który właśnie pracowałby na starym workerze.

        Raises:
            SessionNotFoundError: Sesja zniknęła z rejestru.
        """
        worker = self._workers.get(info.session_id)
        if worker is None:
            worker = self._make_worker(info)
            self._workers[info.session_id] = worker
            return worker
        if worker.state is not WorkerState.DEAD:
            return worker

        dead_worker = worker
        replacement = self._make_worker(info)
        self._workers[info.session_id] = replacement
        logger.info(
            "%s: dead worker replaced (restart_attempts=%d); spawning a fresh worker",
            info.session_id,
            dead_worker.restart_count,
        )
        try:
            await dead_worker.stop()
        except Exception:
            logger.warning(
                "%s: failed to stop the replaced dead worker",
                info.session_id,
                exc_info=True,
            )
        return replacement

    def _make_worker(self, info: SessionInfo) -> SessionWorker:
        if self.worker_factory is not None:
            return self.worker_factory(info)
        return SessionWorker(info.session_id, info.cwd, self.one_home_dir,
                             resume_session_path=info.session_path, rpc_command=self.rpc_command,
                             command_timeout=self.command_timeout, accept_timeout=self.accept_timeout,
                             text_fetch_timeout=self.text_fetch_timeout,
                             protocol_handshake=self._protocol_handshake,
                             protocol_timeout=self._protocol_timeout)

    async def _consume(self, session_id: str) -> None:
        lock = self._consumer_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            queue = self._queues[session_id]
            while not queue.empty():
                job = await queue.get()
                try:
                    if job.status == JobStatus.ABORTED:
                        continue
                    await self._run_job(job)
                finally:
                    queue.task_done()

    async def _run_prompt_with_wallclock(
        self,
        worker: SessionWorker,
        job: Job,
        on_event: Callable[[dict[str, Any]], None],
        on_ready: Callable[[SessionWorker], None],
    ) -> dict[str, Any]:
        """Uruchom turę promptu z twardym limitem ``job_wallclock_max``.

        ``asyncio.wait`` (zamiast ``wait_for``) pozwala odróżnić przekroczenie
        wallclocku od timeoutów protokołu RPC rzucanych przez bridge i nadać
        każdemu z nich właściwy komunikat. Po przekroczeniu limitu task jest
        anulowany (co zwalnia lock workera), a proces dostaje best-effort abort.
        """
        prompt_task = asyncio.create_task(
            worker.run_prompt(
                job.job_id,
                job.message,
                job.attachments or None,
                on_event=on_event,
                on_ready=on_ready,
            )
        )
        try:
            if self.job_wallclock_max <= 0:
                return await prompt_task
            done, _ = await asyncio.wait(
                {prompt_task}, timeout=self.job_wallclock_max
            )
            if prompt_task in done:
                return prompt_task.result()
            prompt_task.cancel()
            try:
                await prompt_task
            except asyncio.CancelledError:
                pass
            worker.abort_nowait()
            raise JobWallclockExceeded(
                f"Job exceeded wallclock limit ({self.job_wallclock_max:g}s)"
            )
        finally:
            if not prompt_task.done():
                prompt_task.cancel()
            try:
                await prompt_task
            except asyncio.CancelledError:
                pass
            except Exception:
                # Wynik błędu obsługuje _run_job; tutaj tylko domykamy task.
                pass

    async def _run_job(self, job: Job) -> None:
        """Uruchom job z kontekstem logowania (``session_id`` + ``job_id``)."""
        with log_context(session_id=job.session_id, job_id=job.job_id):
            await self._run_job_inner(job)

    async def _run_job_inner(self, job: Job) -> None:
        async with self._semaphore:
            # SQLite returns a separate Job to abort(). Check the stored status
            # after both the session queue and the global slot wait.
            current = self.store.get(job.job_id)
            if current is None or current.status != JobStatus.QUEUED:
                return
            job.status, job.started_at = JobStatus.RUNNING, self._time()
            self.store.save(job)
            logger.info("%s: job started", job.job_id)
            flush_task = asyncio.create_task(self._flush_job_events(job.job_id))
            worker: SessionWorker | None = None
            try:
                info = self.registry.get(job.session_id)
                if info is None:
                    raise JobInterruptedError(job.session_id, job.job_id, SessionNotFoundError(job.session_id))
                worker = await self._worker_for_job(info)
                self.registry.set_state(job.session_id, SessionState.RUNNING)

                def record_event(event: dict[str, Any]) -> None:
                    """Zapisuj eventy na bieżąco (także przed końcem joba)."""
                    self._record_event(job, event)

                def remember_session_path(started: SessionWorker) -> None:
                    """Zapisz ścieżkę sesji, zanim tura stanie się długa."""
                    self._remember_session_path(job.session_id, started)

                result = await self._run_prompt_with_wallclock(
                    worker, job, record_event, remember_session_path
                )
                events = result.get("events", [])
                events = events if isinstance(events, list) else []
                # InMemory appenduje eventy na bieżąco; SQLite trzyma je w DB.
                # Pełna lista z bridge'a to bezpieczny fallback (np. brak callbacku).
                if not job.transcript and events:
                    job.transcript = events
                job.events_count = max(
                    job.events_count, int(result.get("event_count", len(events)))
                )
                if result.get("status") == "completed":
                    questions = await worker.get_pending_questions()
                    if questions:
                        job.status = JobStatus.AWAITING_INPUT
                        item = questions[0]
                        if isinstance(item, dict):
                            value = item.get("question") or item.get("text") or item.get("message")
                        else:
                            value = item
                        job.question = str(value)[:500]
                    else:
                        job.status, job.result_text = JobStatus.SUCCEEDED, result.get("result_text")
                elif result.get("status") == "aborted":
                    job.status = JobStatus.ABORTED
                elif result.get("status") == "timeout":
                    job.status, job.error_code = JobStatus.TIMEOUT, "timeout"
                else:
                    job.status, job.error_code = JobStatus.FAILED, "upstream_error"
                    job.error_message = result.get("error")
            except JobInterruptedError as exc:
                job.status, job.error_code, job.error_message = JobStatus.INTERRUPTED, "interrupted", str(exc)
            except WorkerDeadError as exc:
                job.status, job.error_code = JobStatus.FAILED, CODE_WORKER_UNAVAILABLE
                job.error_message = _dead_worker_message(exc)
            except TimeoutError as exc:
                job.status, job.error_code, job.error_message = JobStatus.TIMEOUT, "timeout", str(exc)
            except Exception as exc:
                logger.error(
                    "%s: unexpected job error\n%s",
                    job.job_id,
                    redact_exception(exc),
                )
                job.status, job.error_code, job.error_message = JobStatus.FAILED, "internal", str(exc)
            finally:
                flush_task.cancel()
                try:
                    await flush_task
                except asyncio.CancelledError:
                    pass
                job.finished_at = self._time()
                self._record_model_outcome(job)
                duration = (
                    max(0.0, job.finished_at - job.started_at)
                    if job.started_at is not None
                    else 0.0
                )
                jobs_total.inc(status=job.status.value)
                job_duration_seconds.observe(duration)
                self.store.save(job)
                logger.info(
                    "%s: job finished status=%s",
                    job.job_id,
                    job.status.value,
                )
                self._remember_session_path(job.session_id, worker)
                if self.registry.get(job.session_id) is not None:
                    try:
                        self.registry.set_state(job.session_id, SessionState.IDLE)
                    except SessionNotFoundError:
                        pass
