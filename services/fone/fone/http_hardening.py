"""Hardening HTTP: nagłówki bezpieczeństwa, CORS, trusted hosts i body limit."""
from __future__ import annotations

import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import Headers
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import HttpConfig
from .errors import CODE_VALIDATION, error_response

logger = logging.getLogger(__name__)

#: Nagłówki dokładane do każdej odpowiedzi (nie nadpisują ustawionych wyżej).
_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class _BodyTooLarge(Exception):
    """Body przekroczyło limit w trakcie strumieniowego odczytu."""


class BodySizeLimitMiddleware:
    """Odrzuca żądania większe niż ``max_bytes``.

    Najpierw sprawdzany jest ``Content-Length`` (szybka ścieżka, bez czytania
    body). Dla żądań chunked licznik działa w ``receive``, więc limit obejmuje
    także body bez zadeklarowanego rozmiaru.
    """

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max(1, int(max_bytes))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_length = Headers(scope=scope).get("content-length")
        if raw_length is not None:
            try:
                length = int(raw_length)
            except ValueError:
                await self._reject(
                    scope, receive, send, 400, "Invalid Content-Length header"
                )
                return
            if length < 0:
                await self._reject(
                    scope, receive, send, 400, "Invalid Content-Length header"
                )
                return
            if length > self.max_bytes:
                await self._reject(
                    scope,
                    receive,
                    send,
                    413,
                    f"Request body exceeds {self.max_bytes} bytes",
                )
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        async def limited_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, limited_send)
        except _BodyTooLarge:
            if response_started:
                raise
            await self._reject(
                scope,
                receive,
                send,
                413,
                f"Request body exceeds {self.max_bytes} bytes",
            )

    @staticmethod
    async def _reject(
        scope: Scope,
        receive: Receive,
        send: Send,
        status_code: int,
        message: str,
    ) -> None:
        """Wyślij ujednoliconą odpowiedź błędu bez uruchamiania aplikacji."""
        response = error_response(status_code, CODE_VALIDATION, message)
        await response(scope, receive, send)


def install_http_hardening(app: FastAPI, config: HttpConfig) -> None:
    """Zainstaluj CORS, body limit, trusted hosts i nagłówki bezpieczeństwa.

    Kolejność ``add_middleware`` jest odwrotna do wykonania: ostatnio dodane
    middleware jest najbardziej zewnętrzne, więc nagłówki bezpieczeństwa
    obejmują także odpowiedzi CORS, body-limitu i trusted-hostów.
    """
    if config.cors_origins:
        if "*" in config.cors_origins:
            logger.warning(
                "FONE_CORS_ORIGINS zawiera '*': CORS otwarty dla wszystkich originów"
            )
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(config.cors_origins),
            allow_credentials=False,
            allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
            max_age=600,
        )

    app.add_middleware(
        BodySizeLimitMiddleware, max_bytes=config.max_body_bytes
    )

    if config.trusted_hosts:
        app.add_middleware(
            TrustedHostMiddleware,
            allowed_hosts=list(config.trusted_hosts),
        )

    @app.middleware("http")
    async def _security_headers(request, call_next):
        """Dopisz nagłówki bezpieczeństwa do każdej odpowiedzi."""
        response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response
