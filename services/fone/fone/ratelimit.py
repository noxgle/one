"""Rate limiting HTTP w pamięci procesu (przesuwne okno) + metryki.

Założenia:
- Limit liczony per tożsamość: hash klucza API (gdy Bearer obecny) albo adres
  klienta (tryb dev). Surowy klucz nie jest przechowywany w pamięci.
- Trzy poziomy: ``prompts`` (kosztowne promptowanie), ``default`` (reszta) i
  ``auth`` (żądania odrzucone przez warstwę uwierzytelniania).
- Zakres ``auth`` jest liczony wyłącznie po adresie klienta (issue #71): bez
  tego budżetu rotacja błędnych tokenów Bearer była całkowicie nielimitowana i
  niewidoczna w metrykach, a budżet poprawnego klucza pozostawał nietknięty.
- ``/health`` i ``/metrics`` są zwolnione z limitu (probes/monitoring).
- Okno przesuwne: każdy wpis to timestamp żądania; stare wpisy są usuwane.
- Stan jest per-proces (przy wielu workerach uvicorna limity nie sumują się).
"""

from __future__ import annotations

import hashlib
import math
import re
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from .auth import parse_bearer
from .errors import CODE_RATE_LIMITED, error_response

PROMPT_SCOPE = "prompts"
DEFAULT_SCOPE = "default"
#: Żądania odrzucone przez auth (401/429): kubełek per adres klienta (issue #71).
AUTH_SCOPE = "auth"
SCOPES = (PROMPT_SCOPE, DEFAULT_SCOPE, AUTH_SCOPE)

_PROMPT_PATH_RE = re.compile(r"^/v1/sessions/[0-9a-f]{32}/prompts$")
_LEGACY_PROMPT_PATHS = frozenset({"/prompt", "/prompt/stream"})
_EXEMPT_PATHS = frozenset({"/health", "/metrics"})


@dataclass(frozen=True)
class RateLimitResult:
    """Wynik sprawdzenia limitu dla jednego żądania."""

    allowed: bool
    limit: int
    remaining: int
    reset_at: int
    retry_after: int


def normalize_path(path: str) -> str:
    """Usuń końcowy slash (z zachowaniem korzenia)."""
    return path.rstrip("/") or "/"


def is_exempt(method: str, path: str) -> bool:
    """Czy ścieżka jest zwolniona z rate-limitu."""
    return normalize_path(path) in _EXEMPT_PATHS


def classify_request(method: str, path: str) -> str:
    """Przypisz żądanie do zakresu limitu.

    Args:
        method: Metoda HTTP.
        path: Ścieżka żądania.

    Returns:
        ``prompts`` dla promptów (v1 i legacy), ``default`` dla reszty.
    """
    normalized = normalize_path(path)
    if method.upper() == "POST" and (
        normalized in _LEGACY_PROMPT_PATHS or _PROMPT_PATH_RE.match(normalized)
    ):
        return PROMPT_SCOPE
    return DEFAULT_SCOPE


def client_identity(request: Request) -> str:
    """Wyznacz tożsamość niezależną od tokena: adres klienta.

    Używane dla zakresu ``auth`` (issue #71): identyczność atakującego wynika z
    adresu, nie z tokena, którego właśnie zgaduje.
    """
    host = request.client.host if request.client else "unknown"
    return f"ip:{host}"


def request_identity(
    request: Request,
    keys_provider: Callable[[], Sequence[str]] | None = None,
) -> str:
    """Wyznacz tożsamość do liczenia limitu (hash klucza albo IP).

    Token jest używany jako tożsamość tylko wtedy, gdy auth jest włączony
    (``keys_provider`` zwraca niepustą listę). W trybie dev ignorujemy
    dowolny nagłówek Bearer — inaczej rotacja tokenów omijałaby limit.
    """
    token = parse_bearer(request.headers.get("authorization"))
    auth_enabled = keys_provider is None or bool(keys_provider())
    if token and auth_enabled:
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return f"key:{digest}"
    host = request.client.host if request.client else "unknown"
    return f"ip:{host}"


class RateLimiter:
    """Limiter przesuwnego okna z licznikami metryk."""

    def __init__(
        self,
        *,
        prompt_limit: int = 30,
        default_limit: int = 300,
        auth_limit: int = 30,
        window_seconds: float = 60.0,
        time_func: Callable[[], float] | None = None,
    ) -> None:
        self.prompt_limit = max(0, int(prompt_limit))
        self.default_limit = max(0, int(default_limit))
        self.auth_limit = max(0, int(auth_limit))
        self.window_seconds = max(1.0, float(window_seconds))
        self._time = time_func or time.time
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._metrics: dict[tuple[str, str], int] = {}
        self._last_sweep = self._time()

    def limit_for(self, scope: str) -> int:
        """Limit dla zakresu (0 = bez limitu)."""
        if scope == PROMPT_SCOPE:
            return self.prompt_limit
        if scope == AUTH_SCOPE:
            return self.auth_limit
        return self.default_limit

    def check(self, identity: str, scope: str) -> RateLimitResult:
        """Sprawdź i ewidencjonuj jedno żądanie.

        Args:
            identity: Wynik ``request_identity`` albo ``client_identity``.
            scope: ``prompts``, ``default`` albo ``auth``.

        Returns:
            Wynik z limitem, pozostałym budżetem i czasem resetu.
        """
        now = self._time()
        limit = self.limit_for(scope)
        bucket = self._buckets.setdefault((identity, scope), deque())

        if limit <= 0:
            self._count(scope, "allowed")
            return RateLimitResult(True, 0, 0, int(now), 0)

        cutoff = now - self.window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

        if len(bucket) >= limit:
            reset_at = bucket[0] + self.window_seconds
            self._count(scope, "rejected")
            self._maybe_sweep(now)
            return RateLimitResult(
                allowed=False,
                limit=limit,
                remaining=0,
                reset_at=int(math.ceil(reset_at)),
                retry_after=max(1, int(math.ceil(reset_at - now))),
            )

        bucket.append(now)
        reset_at = bucket[0] + self.window_seconds
        self._count(scope, "allowed")
        self._maybe_sweep(now)
        return RateLimitResult(
            allowed=True,
            limit=limit,
            remaining=limit - len(bucket),
            reset_at=int(math.ceil(reset_at)),
            retry_after=0,
        )

    def _count(self, scope: str, outcome: str) -> None:
        key = (scope, outcome)
        self._metrics[key] = self._metrics.get(key, 0) + 1

    def _maybe_sweep(self, now: float) -> None:
        """Okresowo usuwaj puste/przestarzałe kubełki (ochrona pamięci)."""
        if now - self._last_sweep < self.window_seconds:
            return
        cutoff = now - self.window_seconds
        stale = [
            key
            for key, bucket in self._buckets.items()
            if not bucket or bucket[-1] <= cutoff
        ]
        for key in stale:
            self._buckets.pop(key, None)
        self._last_sweep = now

    def metrics_text(self) -> str:
        """Zwróć metryki w formacie tekstowym Prometheusa."""
        lines = [
            "# HELP fone_rate_limit_allowed_total Liczba żądań przepuszczonych "
            "(dla zakresu auth: nieudanych prób, które nadal dostały 401).",
            "# TYPE fone_rate_limit_allowed_total counter",
        ]
        for scope in SCOPES:
            value = self._metrics.get((scope, "allowed"), 0)
            lines.append(
                f'fone_rate_limit_allowed_total{{scope="{scope}"}} {value}'
            )
        lines.extend(
            [
                "# HELP fone_rate_limit_rejected_total Liczba odrzuconych żądań (429).",
                "# TYPE fone_rate_limit_rejected_total counter",
            ]
        )
        for scope in SCOPES:
            value = self._metrics.get((scope, "rejected"), 0)
            lines.append(
                f'fone_rate_limit_rejected_total{{scope="{scope}"}} {value}'
            )
        lines.extend(
            [
                "# HELP fone_rate_limit_tracked_buckets Liczba aktywnych kubełków.",
                "# TYPE fone_rate_limit_tracked_buckets gauge",
                f"fone_rate_limit_tracked_buckets {len(self._buckets)}",
            ]
        )
        return "\n".join(lines) + "\n"


def _apply_headers(response, result: RateLimitResult) -> None:
    """Dodaj standardowe nagłówki limitu do odpowiedzi."""
    if result.limit <= 0:
        return
    response.headers["X-RateLimit-Limit"] = str(result.limit)
    response.headers["X-RateLimit-Remaining"] = str(result.remaining)
    response.headers["X-RateLimit-Reset"] = str(result.reset_at)


def auth_failure_guard(
    limiter: RateLimiter,
) -> Callable[[Request], JSONResponse | None]:
    """Zbuduj decyzję o żądaniu odrzuconym przez warstwę auth (issue #71).

    Limiter jest warstwą wewnętrzną względem auth, więc żądania z błędnym
    kluczem nigdy do niego nie docierają: bez tej funkcji 401 były całkowicie
    nielimitowane, a rotacja tokenów nie tworzyła nawet kubełka. Budżet
    ``auth`` jest liczony po adresie klienta (nie po tokenie), więc nie
    zdejmuje nic z budżetu poprawnego klucza.

    Args:
        limiter: Ten sam limiter, którego liczniki trafiają do ``/metrics``.

    Returns:
        Funkcję wywoływaną przez auth tuż przed odpowiedzią 401. Zwraca
        ``None``, gdy żądanie może nadal dostać 401, albo odpowiedź 429 z
        ``Retry-After``, gdy adres klienta wyczerpał budżet w tym oknie.
    """

    def guard(request: Request) -> JSONResponse | None:
        result = limiter.check(client_identity(request), AUTH_SCOPE)
        if result.allowed:
            return None
        response = error_response(
            429, CODE_RATE_LIMITED, "Too many failed authentication attempts"
        )
        _apply_headers(response, result)
        response.headers["Retry-After"] = str(result.retry_after)
        return response

    return guard


def install_rate_limit(
    app: FastAPI,
    limiter: RateLimiter | None = None,
    *,
    keys_provider: Callable[[], Sequence[str]] | None = None,
) -> RateLimiter:
    """Zainstaluj middleware rate-limitu.

    Ważne: wywołaj PRZED ``install_auth`` — auth ma być warstwą zewnętrzną,
    żeby odrzucone 401 nie zużywały budżetu klucza/IP. Odrzucenia auth są
    limitowane osobno: podaj wynik ``auth_failure_guard(limiter)`` jako
    ``on_auth_failure`` dla ``install_auth`` (issue #71).

    Args:
        app: Aplikacja FastAPI.
        limiter: Opcjonalny limiter (domyślnie nowy z ustawieniami standardowymi).
        keys_provider: Provider kluczy API (taki sam jak dla auth). Gdy zwraca
            puste — tożsamością jest IP klienta, a nagłówki Bearer są ignorowane.

    Returns:
        Użyty limiter (m.in. do endpointu ``/metrics``).
    """
    limiter = limiter or RateLimiter()

    @app.middleware("http")
    async def rate_limit_middleware(request: Request, call_next):
        path = request.url.path
        if is_exempt(request.method, path):
            return await call_next(request)

        scope = classify_request(request.method, path)
        identity = request_identity(request, keys_provider)
        result = limiter.check(identity, scope)

        if not result.allowed:
            response = error_response(
                429, CODE_RATE_LIMITED, "Rate limit exceeded"
            )
            response.headers["Retry-After"] = str(result.retry_after)
            response.headers["X-RateLimit-Limit"] = str(result.limit)
            response.headers["X-RateLimit-Remaining"] = "0"
            response.headers["X-RateLimit-Reset"] = str(result.reset_at)
            return response

        response = await call_next(request)
        _apply_headers(response, result)
        return response

    return limiter


def build_metrics_router(
    limiter: RateLimiter,
    *,
    extra_metrics: Callable[[], Sequence[str]] | None = None,
) -> APIRouter:
    """Router z endpointem ``/metrics`` (format Prometheusa).

    Args:
        limiter: Limiter, którego liczniki trafiają do odpowiedzi.
        extra_metrics: Opcjonalny provider dodatkowych linii metryk
            (bez końcowego newline'a); wywoływany przy każdym żądaniu,
            więc może raportować stan ustawiony w lifespan.
    """
    router = APIRouter(tags=["ops"])

    @router.get("/metrics", include_in_schema=False)
    async def metrics() -> PlainTextResponse:
        body = limiter.metrics_text()
        if extra_metrics is not None:
            extra_lines = list(extra_metrics())
            if extra_lines:
                body += "\n".join(extra_lines) + "\n"
        return PlainTextResponse(
            body,
            media_type="text/plain; version=0.0.4",
        )

    return router
