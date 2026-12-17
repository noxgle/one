"""Uwierzytelnianie Bearer + reguły ścieżek publicznych.

Decyzje:
- Brak kluczy w FONE_API_KEYS → auth WYŁĄCZONY (tryb dev, warning w logu).
- Publiczne: GET/HEAD /health (+ /health/); /metrics: bez klucza TYLKO z localhost.
- Porównanie kluczy: hmac.compare_digest wobec WSZYSTKICH kluczy (bez
  early-exit) — brak różnicowania między złym i brakującym kluczem.
- Nagłówki auth nie są nigdzie logowane.
"""
from __future__ import annotations

import hmac
import logging
from collections.abc import Callable, Sequence

from fastapi import FastAPI, Request

from .config import ENV_API_KEYS, load_api_keys
from .errors import error_response

logger = logging.getLogger(__name__)

PUBLIC_PATHS = frozenset({"/health"})
METRICS_PATH = "/metrics"
_LOCALHOSTS = frozenset({"127.0.0.1", "::1", "localhost", "localhost.localdomain"})


def parse_bearer(header: str | None) -> str | None:
    """Wyłuskaj token z 'Bearer <token>' (scheme case-insensitive)."""
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


def verify_token(token: str, keys: Sequence[str]) -> bool:
    """Stały czas: porównaj z każdym kluczem, bez early-exit."""
    ok = False
    for key in keys:
        ok |= hmac.compare_digest(token.encode("utf-8"), key.encode("utf-8"))
    return ok


def is_localhost(host: str | None) -> bool:
    """Czy host klienta jest adresem lokalnym."""
    return bool(host) and host in _LOCALHOSTS


def install_auth(
    app: FastAPI,
    keys_provider: Callable[[], Sequence[str]] | None = None,
) -> None:
    """Zainstaluj middleware Bearer (klucze czytane per-żądanie)."""
    provider = keys_provider or load_api_keys

    if not provider():
        logger.warning(
            "%s nie ustawione — uwierzytelnianie WYŁĄCZONE (tryb dev).",
            ENV_API_KEYS,
        )

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        keys = list(provider())
        if not keys:
            return await call_next(request)  # dev mode

        # Normalizacja: trailing slash nie omija reguł; GET+HEAD jak GET.
        path = request.url.path
        normalized = path.rstrip("/") or "/"
        if request.method.upper() in ("GET", "HEAD") and normalized in PUBLIC_PATHS:
            return await call_next(request)

        token = parse_bearer(request.headers.get("authorization"))
        if token is not None and verify_token(token, keys):
            return await call_next(request)

        client_host = request.client.host if request.client else None
        if normalized == METRICS_PATH and is_localhost(client_host):
            return await call_next(request)

        # Brak rozróżnienia: zły klucz == brak klucza.
        return error_response(401, "unauthorized", "Invalid or missing API key")
