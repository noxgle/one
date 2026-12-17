"""Konfiguracja logowania: JSON na stdout, korelacja request/session/job.

Logi są emitowane jako pojedyncze linie JSON (domyślnie), dzięki czemu
można je filtrować po ``request_id``, ``session_id`` i ``job_id`` bez
parsowania tekstu. Sekrety przechodzą przez ``redact`` — także w treści
wyjątków.
"""
from __future__ import annotations

import json
import logging
import re
import time
import traceback
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import ConfigError, env_str
from .metrics import http_request_duration_seconds, http_requests_total
from .redact import redact

#: Identyfikator żądania HTTP (nagłówek ``X-Request-ID`` albo UUID).
_request_id: ContextVar[str | None] = ContextVar("fone_request_id", default=None)
#: Identyfikator sesji ustawiany wokół wykonania joba.
_session_id: ContextVar[str | None] = ContextVar("fone_session_id", default=None)
#: Identyfikator joba ustawiany wokół wykonania joba.
_job_id: ContextVar[str | None] = ContextVar("fone_job_id", default=None)

#: Bezpieczny format przyjmowanego ``X-Request-ID`` (bez białych znaków).
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_FONE_HANDLER_ATTR = "_fone_handler"
_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"


class RequestIdFilter(logging.Filter):
    """Uzupełnij rekord logu o identyfikatory z contextvars.

    Wartości jawnie przekazane przez ``extra=`` mają pierwszeństwo przed
    kontekstem — pozwala to nadpisać ``job_id`` w logach spoza taska joba.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        for name, var in (
            ("request_id", _request_id),
            ("session_id", _session_id),
            ("job_id", _job_id),
        ):
            if not getattr(record, name, None):
                setattr(record, name, var.get())
        return True


class JsonFormatter(logging.Formatter):
    """Formatuj rekord logu jako jedną linię JSON."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(
                record.created, tz=UTC
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        for name in ("request_id", "session_id", "job_id"):
            value = getattr(record, name, None)
            if value:
                payload[name] = value

        if record.exc_info:
            payload["exc_info"] = redact(
                "".join(traceback.format_exception(*record.exc_info))
            )
        if record.stack_info:
            payload["stack_info"] = redact(record.stack_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """Czytelny format dla lokalnego developmentu (``FONE_LOG_FORMAT=text``)."""

    def format(self, record: logging.LogRecord) -> str:
        # Redagujemy całość, bo traceback również może zawierać sekret.
        base = redact(super().format(record))
        context = " ".join(
            f"{name}={value}"
            for name in ("request_id", "session_id", "job_id")
            if (value := getattr(record, name, None))
        )
        return f"{base} {context}" if context else base


def configure_logging(
    *,
    level: str | int | None = None,
    fmt: str | None = None,
) -> logging.Handler:
    """Skonfiguruj root logger (idempotentnie).

    Args:
        level: Poziom logowania (nazwa albo wartość liczbowa). Domyślnie
            ``FONE_LOG_LEVEL`` lub ``INFO``.
        fmt: ``json`` (domyślnie) albo ``text``; env ``FONE_LOG_FORMAT``.

    Returns:
        Handler, który obsługuje logi aplikacji (przydatne w testach).

    Raises:
        ConfigError: Nieznany poziom logowania albo format.
    """
    level_name = str(level or env_str("FONE_LOG_LEVEL", "INFO")).upper()
    numeric_level = getattr(logging, level_name, None)
    if not isinstance(numeric_level, int):
        raise ConfigError(
            f"FONE_LOG_LEVEL={level_name!r}: expected one of: "
            "DEBUG, INFO, WARNING, ERROR, CRITICAL"
        )
    fmt_name = str(fmt or env_str("FONE_LOG_FORMAT", "json")).lower()
    if fmt_name not in {"json", "text"}:
        raise ConfigError(
            f"FONE_LOG_FORMAT={fmt_name!r}: expected one of: json, text"
        )

    root = logging.getLogger()
    handler = next(
        (
            item
            for item in root.handlers
            if getattr(item, _FONE_HANDLER_ATTR, False)
        ),
        None,
    )
    if handler is None:
        handler = logging.StreamHandler()
        setattr(handler, _FONE_HANDLER_ATTR, True)
        root.addHandler(handler)

    handler.setFormatter(
        JsonFormatter() if fmt_name != "text" else TextFormatter(_TEXT_FORMAT)
    )
    if not any(isinstance(item, RequestIdFilter) for item in handler.filters):
        handler.addFilter(RequestIdFilter())
    handler.setLevel(numeric_level)
    root.setLevel(numeric_level)
    return handler


def _valid_request_id(value: str | None) -> str | None:
    """Przyjmij tylko bezpieczny ``X-Request-ID`` (ochrona przed log injection)."""
    if not value:
        return None
    candidate = value.strip()
    return candidate if _REQUEST_ID_RE.match(candidate) else None


def _route_label(scope: Scope) -> str:
    """Etykieta ``route``: szablon ścieżki, a dla 404 — surowa ścieżka."""
    route = scope.get("route")
    path = getattr(route, "path", None)
    return str(path or scope.get("path", "unknown"))


class RequestContextMiddleware:
    """Nadaj ``X-Request-ID``, ustaw kontekst logowania i zaloguj dostęp.

    Middleware jest czystym ASGI (nie ``BaseHTTPMiddleware``), więc mierzy
    pełny cykl odpowiedzi — także strumieniowanie SSE — i widzi status
    odpowiedzi bez buforowania body. Uvicorn ma wyłączony własny access-log
    w entrypoincie, żeby nie dublować wpisów.
    """

    def __init__(self, app: ASGIApp, *, logger_name: str = "fone.access") -> None:
        self.app = app
        self.logger = logging.getLogger(logger_name)

    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _valid_request_id(
            Headers(scope=scope).get("x-request-id")
        ) or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        token = _request_id.set(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            http_requests_total.inc(
                route=_route_label(scope), code=str(status_code)
            )
            http_request_duration_seconds.observe(elapsed_ms / 1000.0)
            self.logger.info(
                "%s %s %s %.1fms",
                scope.get("method", "?"),
                scope.get("path", "?"),
                status_code,
                elapsed_ms,
                extra={"request_id": request_id},
            )
            _request_id.reset(token)


def install_request_id(app: FastAPI) -> None:
    """Zainstaluj ``RequestContextMiddleware`` (najbardziej zewnętrzna warstwa).

    Nagłówek od klienta jest honorowany, jeśli przechodzi walidację; w
    przeciwnym razie generowany jest UUID. Wartość wraca w odpowiedzi, więc
    klient może skorelować swoje żądanie z logami serwera.
    """
    app.add_middleware(RequestContextMiddleware)


@contextmanager
def log_context(
    *,
    request_id: str | None = None,
    session_id: str | None = None,
    job_id: str | None = None,
) -> Iterator[None]:
    """Ustaw kontekst logowania na czas bloku (z przywróceniem po wyjściu)."""
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    if request_id is not None:
        tokens.append((_request_id, _request_id.set(request_id)))
    if session_id is not None:
        tokens.append((_session_id, _session_id.set(session_id)))
    if job_id is not None:
        tokens.append((_job_id, _job_id.set(job_id)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)
