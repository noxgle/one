"""FastAPI application — RPC bridge to `one --mode rpc`."""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from . import __version__
from .api_attachments import build_attachments_router
from .api_graphs import build_graphs_router
from .api_jobs import build_jobs_router
from .api_legacy import build_legacy_prompt_router
from .api_session_control import build_session_control_router
from .api_sessions import build_sessions_router
from .api_subagents import build_subagents_router
from .attachments import AttachmentStore
from .auth import install_auth
from .config import AppConfig, ConfigError, load_api_keys
from .errors import install_error_handlers
from .http_hardening import install_http_hardening
from .jobs import JobManager
from .logging_conf import configure_logging, install_request_id
from .metrics import metrics as metrics_registry
from .models import (
    AbortRequest,
    HealthResponse,
    PromptRequestStream,
    PromptResponse,
    ReadyResponse,
    StatusResponse,
    set_max_message_bytes,
)
from .protocol_handshake import protocol_handshake_metric_lines, protocol_handshake_status
from .ratelimit import (
    RateLimiter,
    auth_failure_guard,
    build_metrics_router,
    install_rate_limit,
)
from .redact import redact
from .rpc_bridge import RpcBridgeManager, RpcCommand
from .sessions import SessionRegistry
from .store import SQLiteJobStore, SQLiteSessionStore, SQLiteStore
from .version_gate import last_version_failure, version_gate_status

logger = logging.getLogger(__name__)

#: Konfiguracja jest walidowana przy imporcie: błąd kończy start jedną
#: czytelną linią (``SystemExit``), bez tracebacku z głębi aplikacji.
try:
    CONFIG = AppConfig.load()
except ConfigError as exc:
    raise SystemExit(f"Configuration error: {exc}") from None

MAX_CONCURRENT = CONFIG.max_concurrent_tasks
TIMEOUTS = CONFIG.timeouts
LIMITS = CONFIG.limits
HTTP = CONFIG.http
IDEMPOTENCY_TTL = CONFIG.idempotency_ttl

#: Limit bajtów promptu obowiązuje walidatory modeli (env > plik > default).
set_max_message_bytes(LIMITS.max_message_bytes)

#: JSON na stdout (``FONE_LOG_FORMAT=text`` dla czytelnego developmentu).
configure_logging(level=CONFIG.log_level, fmt=CONFIG.log_format)

#: Liczniki recovery ustawiane w lifespan i raportowane przez ``/metrics``
#: (suma w ramach życia procesu; restart procesu zeruje licznik).
_recovery_counters = {"jobs": 0}


def _startup_metrics() -> list[str]:
    """Linie Prometheusa z licznikami recovery i wersjami (stałe w tym procesie).

    Wersja FONE i wersja/pin `one` są raportowane osobno: `one` jest osobnym
    pakietem z osobnym wersjonowaniem i nie wchodzi w skład fone. Format tekstowy
    (nie OpenAPI), żeby monitoring nie rozszerzał publicznego kontraktu HTTP.
    """
    gate = version_gate_status()
    expected = gate.get("expected") or "unset"
    if not gate.get("enabled"):
        gate_state = "disabled"
    elif gate.get("actual") is None:
        gate_state = "unchecked"
    elif gate.get("ok"):
        gate_state = "ok"
    else:
        gate_state = "mismatch"
    return [
        "# HELP fone_recovered_jobs_total Liczba jobów oznaczonych jako interrupted przy starcie.",
        "# TYPE fone_recovered_jobs_total counter",
        f"fone_recovered_jobs_total {_recovery_counters['jobs']}",
        "# HELP fone_build_info Wersja fone i oczekiwana wersja procesu one (pin kompatybilności).",
        "# TYPE fone_build_info gauge",
        f'fone_build_info{{fone_version="{__version__}",one_expected_version="{expected}"}} 1',
        "# HELP fone_one_version_gate_state Stan bramy wersji procesu one: ok|mismatch|unchecked|disabled.",
        "# TYPE fone_one_version_gate_state gauge",
        f'fone_one_version_gate_state{{state="{gate_state}"}} 1',
    ]


def _dynamic_metrics() -> list[str]:
    """Gauge liczone przy scrape: kolejki sesji i stany sesji."""
    lines = [
        "# HELP fone_queue_depth Liczba jobów oczekujących w kolejce sesji.",
        "# TYPE fone_queue_depth gauge",
    ]
    for session_id, depth in sorted(job_manager.queue_depths().items()):
        lines.append(f'fone_queue_depth{{session="{session_id}"}} {depth}')

    lines.extend(
        [
            "# HELP fone_sessions Liczba sesji wg stanu.",
            "# TYPE fone_sessions gauge",
        ]
    )
    try:
        session_counts = registry.state_counts()
    except Exception:
        # /metrics nie może zwracać 500 tylko dlatego, że DB jest chwilowo
        # niedostępna — pozostałe metryki nadal są użyteczne.
        session_counts = {}
    for state, count in sorted(session_counts.items()):
        lines.append(f'fone_sessions{{state="{state}"}} {count}')

    # Workerzy sesji w stanie DEAD (issue #58): awaria do zobaczenia, podmieniana
    # przy następnym jobie tej sesji. Liczone przy scrapie — bez RPC.
    try:
        dead_workers = job_manager.dead_worker_count()
    except Exception:
        dead_workers = 0
    lines.extend(
        [
            "# HELP fone_worker_dead Liczba workerów sesji w stanie DEAD.",
            "# TYPE fone_worker_dead gauge",
        ]
    )
    lines.append(f"fone_worker_dead {dead_workers}")
    return lines


def _extra_metrics() -> list[str]:
    """Wszystkie metryki poza tymi z rate-limitera."""
    return [
        *_startup_metrics(),
        *_dynamic_metrics(),
        # Handshake protokołu (T043): stan strony `one` meldowany przy scrapie,
        # wyłącznie z zapamiętanego werdyktu — /metrics nie wykonuje RPC.
        *protocol_handshake_metric_lines(),
        *metrics_registry.render_lines(),
    ]


def _get_bridge() -> RpcBridgeManager:
    return RpcBridgeManager.get_instance(
        command_timeout=TIMEOUTS.command_timeout,
        max_concurrent_tasks=MAX_CONCURRENT,
        accept_timeout=TIMEOUTS.accept_timeout,
        text_fetch_timeout=TIMEOUTS.text_fetch_timeout,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Migracje przed startem zależnych komponentów: błąd schematu ma
    # zatrzymać aplikację, a nie ujawnić się przy pierwszym zapisie.
    schema_version = store.migrate()
    logger.info("SQLite schema ready (version=%d, path=%s)", schema_version, store.db_path)
    recovered_sessions = session_store.recover()
    logger.info("Recovered %d session(s) as evicted", recovered_sessions)
    interrupted = job_store.interrupt_active()
    _recovery_counters["jobs"] += interrupted
    if interrupted:
        logger.warning("Recovered %d interrupted job(s)", interrupted)
    expired_keys = job_store.release_expired_idempotency_keys(
        time.time() - IDEMPOTENCY_TTL
    )
    if expired_keys:
        logger.info("Released %d expired idempotency key(s)", expired_keys)
    bridge = _get_bridge()
    logger.info("Starting RPC bridge...")
    await bridge.on_startup()
    logger.info("RPC bridge started.")
    job_manager.start()
    yield
    await job_manager.shutdown()
    logger.info("Shutting down RPC bridge...")
    await bridge.on_shutdown()
    logger.info("RPC bridge stopped.")


app = FastAPI(
    title="One RPC Bridge",
    description="FastAPI proxy HTTP ↔ JSON-lines stdio for `one --mode rpc`",
    # Wersja FONE (nie wersja `one`): single-source w `fone/__init__.py`.
    version=__version__,
    lifespan=lifespan,
)

install_error_handlers(app)
# Kolejność ma znaczenie: auth instalujemy PO rate-limicie, żeby 401 nie
# zużywały budżetu (auth jest warstwą zewnętrzną).
rate_limiter = install_rate_limit(
    app,
    limiter=RateLimiter(
        prompt_limit=CONFIG.rate_limit_prompts,
        default_limit=CONFIG.rate_limit_default,
        auth_limit=CONFIG.rate_limit_auth,
        window_seconds=CONFIG.rate_limit_window,
    ),
    keys_provider=load_api_keys,
)
# Issue #71: auth jako warstwa zewnętrzna nie może być wyłączeniem z limitu —
# odrzucone 401 konsumują osobny budżet `auth` liczony po adresie klienta.
install_auth(app, on_auth_failure=auth_failure_guard(rate_limiter))
# Hardening instalujemy po auth: nagłówki bezpieczeństwa obejmują także
# odpowiedzi 401/429, a CORS obsługuje preflight przed warstwą auth.
install_http_hardening(app, HTTP)
# Request-ID jako najbardziej zewnętrzna warstwa: logi auth, rate-limitu
# i hardeningu również dostają identyfikator żądania.
install_request_id(app)


@app.get("/health", response_model=HealthResponse)
async def health():
    """Liveness: proces HTTP odpowiada (bez auth i bez zależności od `one`)."""
    return HealthResponse()


@app.head("/health", response_model=HealthResponse, include_in_schema=False)
async def health_head():
    """HEAD dla liveness (poza OpenAPI, bez duplikatu ``operationId``)."""
    return HealthResponse()


@app.get(
    "/ready",
    response_model=ReadyResponse,
    responses={503: {"model": ReadyResponse}},
)
async def ready():
    """Readiness: baza, proces `one` i best-effort status modelu.

    Checki są tanie i nie wykonują RPC; ``db`` jest sprawdzany w wątku z
    limitem 2 s, więc endpoint nigdy nie blokuje dłużej.
    """
    checks: dict[str, bool | None] = {}
    reasons: list[str] = []

    try:
        await asyncio.wait_for(asyncio.to_thread(store.ping), timeout=2.0)
        checks["db"] = True
    except Exception as exc:
        checks["db"] = False
        reasons.append(f"db: {redact(exc)}")

    bridge = _get_bridge()
    process_ok = bool(bridge.bridge._running)
    checks["process_pool"] = process_ok
    if not process_ok:
        gate_failure = last_version_failure()
        if gate_failure is not None:
            # Worker nie startuje przy niezgodnej wersji `one` (ADR-M03):
            # powód jest konkretny i zredagowany, bez tracebacku.
            reasons.append(
                f"process_pool: one version gate blocked the worker ({gate_failure.error})"
            )
        else:
            reasons.append("process_pool: one process is not running")

    model = job_manager.model_health()
    if model["reachable"] is not None:
        checks["model_reachable"] = bool(model["reachable"])
        if not model["reachable"]:
            reasons.append("model_reachable: last upstream job failed")

    # Martwi workerzy sesji (issue #58): zgłaszani osobno, bo `process_pool` mówi o
    # legacy moście, a `model_reachable` wyłącznie o providerze/modelu. Klucz
    # pojawia się tylko przy awarii — addytywne dla istniejących klientów.
    dead_workers = job_manager.dead_worker_count()
    if dead_workers:
        checks["dead_workers"] = False
        reasons.append(
            f"dead_workers: {dead_workers} session worker(s) are DEAD "
            "(replaced on the next job of that session)"
        )

    is_ready = all(checks.values())
    payload = ReadyResponse(ready=is_ready, checks=checks, reasons=reasons)
    if is_ready:
        return payload
    return JSONResponse(status_code=503, content=payload.model_dump())


@app.get("/status", response_model=StatusResponse, tags=["legacy"], deprecated=True)
async def status():
    """Status legacy mostu RPC oraz kolejki.

    Deprecated: do monitoringu używaj ``/ready`` i ``/metrics``.

    Pole ``protocol`` (addytywne, T043) melduje stan handshake'u
    ``get_protocol_info`` zapamiętany przez workerów — bez żadnego RPC i bez
    subprocessa. Niedopasowanie nie zmienia ``running`` ani nie blokuje workera.
    """
    bridge = _get_bridge()
    info = bridge.status()
    return StatusResponse(
        running=info["running"],
        pid=info["pid"],
        active_sessions=info["active_sessions"],
        queue_size=info.get("queue_size", 0),
        active_tasks=info.get("active_tasks", 0),
        max_concurrent=info.get("max_concurrent", 1),
        protocol=protocol_handshake_status(),
    )


@app.post("/prompt/stream", tags=["legacy"], deprecated=True)
async def prompt_stream(req: PromptRequestStream):
    """Wyślij prompt i otrzymaj zdarzenia przez SSE (buforowany replay).

    WARIANT A: buforowany replay — zdarzenia są wysyłane po zakończeniu
    pracy promptu (bez strumieniowania na żywo), zakończone eventem
    ``complete``; strumień na żywo celowo poza zakresem.

    Deprecated: nowi klienci powinni używać
    ``POST /v1/sessions/{id}/prompts`` + ``GET /v1/jobs/{id}``.
    """
    bridge = _get_bridge()
    cmd_id = req.id or str(uuid.uuid4())

    command = RpcCommand(
        id=cmd_id,
        type="prompt",
        message=req.message,
    )

    async def event_generator():
        # Czekaj na wolny slot w kolejce
        await bridge.bridge.queue.acquire_slot()
        try:
            async for chunk in bridge.bridge.send_command_stream(command):
                yield chunk
        finally:
            # Zwolnij slot
            bridge.bridge.queue.release_slot()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/abort", response_model=PromptResponse, tags=["legacy"], deprecated=True)
async def abort(req: AbortRequest):
    """Przerwij aktywną sesję legacy mostu.

    Deprecated: użyj ``POST /v1/sessions/{id}/abort`` lub
    ``POST /v1/jobs/{id}/abort``.
    """
    bridge = _get_bridge()

    try:
        result = await bridge.bridge.queue.enqueue(
            bridge.bridge.send_abort, req.id
        )
        return PromptResponse(
            success=True,
            data=result,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc))
    except Exception as exc:
        logger.error("Abort error: %s", redact(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ── Session registry (Faza 3) ──────────────────────────────────────────

_data_dir = CONFIG.data_dir
_max_sessions = LIMITS.max_sessions

store = SQLiteStore(_data_dir)
session_store = SQLiteSessionStore(store)
registry = SessionRegistry(
    data_dir=_data_dir,
    max_sessions=_max_sessions,
    store=session_store,
)
attachment_store = AttachmentStore(_data_dir)
job_store = SQLiteJobStore(
    store,
    session_provider=registry.get,
    max_transcript_bytes=LIMITS.max_transcript_bytes,
)


job_manager = JobManager(
    registry, job_store, one_home_dir=_data_dir / "one-home",
    rpc_command=None,
    command_timeout=TIMEOUTS.command_timeout,
    accept_timeout=TIMEOUTS.accept_timeout,
    text_fetch_timeout=TIMEOUTS.text_fetch_timeout,
    job_wallclock_max=TIMEOUTS.job_wallclock_max,
    max_queued_per_session=LIMITS.max_queued_per_session,
    max_running_jobs=LIMITS.max_running_jobs,
    idle_timeout=TIMEOUTS.idle_timeout,
    evictor_interval=TIMEOUTS.evictor_interval,
    event_flush_interval=CONFIG.event_flush_interval,
    idempotency_ttl=IDEMPOTENCY_TTL,
    protocol_handshake=TIMEOUTS.protocol_handshake,
    protocol_timeout=TIMEOUTS.protocol_timeout,
)

app.include_router(
    build_sessions_router(registry, get_worker=job_manager.get_worker)
)
app.include_router(build_attachments_router(attachment_store, registry))
app.include_router(
    build_graphs_router(
        registry,
        job_manager=job_manager,
        get_worker=job_manager.get_worker,
    )
)
app.include_router(
    build_subagents_router(
        registry,
        job_manager=job_manager,
        get_worker=job_manager.get_worker,
    )
)
app.include_router(
    build_jobs_router(job_manager, attachment_resolver=attachment_store.resolve)
)
app.include_router(
    build_session_control_router(
        registry,
        get_worker=job_manager.get_worker,
        get_or_create_worker=job_manager.get_or_create_worker,
    )
)
app.include_router(
    build_legacy_prompt_router(
        job_manager, registry, wait_timeout=TIMEOUTS.command_timeout
    )
)
app.include_router(
    build_metrics_router(rate_limiter, extra_metrics=_extra_metrics)
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        app,
        host=HTTP.host,
        port=HTTP.port,
        proxy_headers=HTTP.proxy_headers,
        forwarded_allow_ips=HTTP.forwarded_allow_ips,
        # Nie nadpisuj root loggera — uvicorn ma korzystać z JSON handlera.
        log_config=None,
        # Access-log prowadzi RequestContextMiddleware (z request_id).
        access_log=False,
    )
