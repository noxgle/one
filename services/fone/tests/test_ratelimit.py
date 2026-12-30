"""Testy rate-limitu, nagłówków limitów, /metrics i capu długości promptu."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.models import (
    MAX_PROMPT_MESSAGE_LENGTH,
    PromptJobRequest,
    PromptRequest,
    PromptRequestStream,
)
from fone.ratelimit import (
    AUTH_SCOPE,
    DEFAULT_SCOPE,
    PROMPT_SCOPE,
    RateLimiter,
    auth_failure_guard,
    build_metrics_router,
    classify_request,
    client_identity,
    install_rate_limit,
)

_SESSION_ID = "a" * 32
_PROMPT_URL = f"/v1/sessions/{_SESSION_ID}/prompts"
#: Adres klienta, który `TestClient` podstawia domyślnie — testy budżetu `auth`
#: muszą go znać, żeby sprawdzić, który kubełek został użyty.
_TEST_CLIENT_HOST = "testclient"


def _fake_request(host: str | None, headers: dict[str, str] | None = None):
    """Minimalny obiekt requesta do testu `client_identity` (bez aplikacji)."""
    return SimpleNamespace(
        client=SimpleNamespace(host=host) if host is not None else None,
        headers=headers or {},
    )


class FakeClock:
    """Sterowalny zegar do testowania przesuwnego okna."""

    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _client(
    *,
    prompt_limit: int = 2,
    default_limit: int = 10,
    auth_limit: int = 30,
    window_seconds: float = 60.0,
    keys: list[str] | None = None,
    clock: FakeClock | None = None,
    client_host: str = _TEST_CLIENT_HOST,
) -> tuple[TestClient, RateLimiter, FakeClock]:
    """Zbuduj aplikację z limiterem, stubami endpointów i opcjonalnym auth.

    Wiring jest identyczny jak w `fone/main.py`: limiter instalowany przed
    auth, a auth dostaje `auth_failure_guard` (issue #71).
    """
    clock = clock or FakeClock()
    limiter = RateLimiter(
        prompt_limit=prompt_limit,
        default_limit=default_limit,
        auth_limit=auth_limit,
        window_seconds=window_seconds,
        time_func=clock,
    )

    app = FastAPI()
    install_error_handlers(app)
    # Auth musi być warstwą zewnętrzną — instalowany po rate-limicie.
    # W trybie dev provider zwraca pustą listę → tożsamością jest IP.
    keys_provider = (lambda: keys) if keys is not None else (lambda: [])
    install_rate_limit(app, limiter=limiter, keys_provider=keys_provider)
    if keys is not None:
        install_auth(app, keys_provider=lambda: keys, on_auth_failure=auth_failure_guard(limiter))
    app.include_router(build_metrics_router(limiter))

    @app.post("/v1/sessions/{session_id}/prompts")
    async def prompt(session_id: str) -> dict:
        return {"ok": True, "session_id": session_id}

    @app.post("/v1/stub")
    async def stub(body: PromptJobRequest) -> dict:
        return {"ok": True}

    @app.post("/v1/sessions")
    async def create_session() -> dict:
        return {"ok": True}

    @app.get("/v1/jobs")
    async def jobs() -> dict:
        return {"jobs": []}

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health() -> dict:
        return {"status": "healthy"}

    return TestClient(app, client=(client_host, 12345)), limiter, clock


# ── Limity i nagłówki ─────────────────────────────────────────────────────


def test_prompt_limit_returns_429_with_limit_headers() -> None:
    client, _, _ = _client(prompt_limit=2)

    first = client.post(_PROMPT_URL)
    assert first.status_code == 200
    assert first.headers["X-RateLimit-Limit"] == "2"
    assert first.headers["X-RateLimit-Remaining"] == "1"
    assert "X-RateLimit-Reset" in first.headers

    second = client.post(_PROMPT_URL)
    assert second.status_code == 200
    assert second.headers["X-RateLimit-Remaining"] == "0"

    third = client.post(_PROMPT_URL)
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limited"
    assert third.headers["X-RateLimit-Limit"] == "2"
    assert third.headers["X-RateLimit-Remaining"] == "0"
    assert int(third.headers["Retry-After"]) >= 1
    assert "X-RateLimit-Reset" in third.headers


def test_default_scope_has_separate_higher_budget() -> None:
    client, _, _ = _client(prompt_limit=2, default_limit=3)

    assert client.post(_PROMPT_URL).status_code == 200
    assert client.post(_PROMPT_URL).status_code == 200
    assert client.post(_PROMPT_URL).status_code == 429

    for _ in range(3):
        assert client.get("/v1/jobs").status_code == 200
    assert client.get("/v1/jobs").status_code == 429


def test_limit_is_per_api_key() -> None:
    headers = {"Authorization": "Bearer k1"}
    other = {"Authorization": "Bearer k2"}
    client, _, _ = _client(prompt_limit=1, keys=["k1", "k2"])

    assert client.post(_PROMPT_URL, headers=headers).status_code == 200
    assert client.post(_PROMPT_URL, headers=headers).status_code == 429
    assert client.post(_PROMPT_URL, headers=other).status_code == 200


# ── Budget odrzuconego auth (issue #71) ───────────────────────────────


def test_auth_failures_are_bounded_per_client_ip() -> None:
    """Rotacja błędnych tokenów nie może być całkowicie nielimitowana (issue #71).

    Przed poprawką 50 różnych błędnych kluczy dawało 50 x 401 i zero liczników w
    limiterze; teraz adres klienta wyczerpuje budżet `auth` i dostaje 429.
    """
    client, limiter, _ = _client(prompt_limit=1, keys=["k1"], auth_limit=3)

    codes = [
        client.post(_PROMPT_URL, headers={"Authorization": f"Bearer wrong-{i}"}).status_code
        for i in range(6)
    ]
    assert codes == [401, 401, 401, 429, 429, 429]

    blocked = client.post(_PROMPT_URL, headers={"Authorization": "Bearer wrong-999"})
    assert blocked.json()["error"]["code"] == "rate_limited"
    assert int(blocked.headers["Retry-After"]) >= 1
    assert blocked.headers["X-RateLimit-Limit"] == "3"
    assert blocked.headers["X-RateLimit-Remaining"] == "0"
    assert limiter.limit_for(AUTH_SCOPE) == 3


def test_repeated_same_wrong_key_is_also_bounded() -> None:
    """Ten sam zły klucz powtarzany w kółko też musi trafiać w limit."""
    client, _, _ = _client(keys=["k1"], auth_limit=2)

    headers = {"Authorization": "Bearer guess-same"}
    assert client.post(_PROMPT_URL, headers=headers).status_code == 401
    assert client.post(_PROMPT_URL, headers=headers).status_code == 401
    assert client.post(_PROMPT_URL, headers=headers).status_code == 429


def test_auth_budget_does_not_touch_the_valid_key_budget() -> None:
    """Budżet `auth` jest osobny: 401 nie zdejmuje nic z budżetu poprawnego klucza.

    To cel architektury warstw (auth jako warstwa zewnętrzna) — poprawka go
    zachowuje, tylko dokłada limit liczony po adresie klienta.
    """
    headers = {"Authorization": "Bearer k1"}
    client, limiter, _ = _client(prompt_limit=2, keys=["k1"], auth_limit=2)

    assert client.post(_PROMPT_URL, headers=headers).status_code == 200
    assert client.post(_PROMPT_URL, headers=headers).status_code == 200

    # Atak idzie z tego samego adresu, który ma poprawny klucz.
    for token in ("wrong-a", "wrong-b"):
        assert client.post(
            _PROMPT_URL, headers={"Authorization": f"Bearer {token}"}
        ).status_code == 401
    assert client.post(
        _PROMPT_URL, headers={"Authorization": "Bearer wrong-c"}
    ).status_code == 429

    # Budżet poprawnego klucza (`prompts`) zużyły dokładnie dwa poprawne prompty,
    # a budżet `auth` — dwa odrzucone tokeny. Kubełki się nie przenikają.
    key_bucket = (f"key:{hashlib.sha256(b'k1').hexdigest()}", PROMPT_SCOPE)
    auth_bucket = (f"ip:{_TEST_CLIENT_HOST}", AUTH_SCOPE)
    assert len(limiter._buckets[key_bucket]) == 2
    assert len(limiter._buckets[auth_bucket]) == 2


def test_auth_budget_is_per_ip_so_other_clients_are_unaffected() -> None:
    """Budżet jest liczony po adresie: ofiara ataku nie traci dostępu."""
    attacker, _, _ = _client(keys=["k1"], auth_limit=1, client_host="198.51.100.7")
    victim, _, _ = _client(keys=["k1"], auth_limit=1, client_host="203.0.113.9")

    assert attacker.get("/v1/jobs", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert attacker.get("/v1/jobs", headers={"Authorization": "Bearer nope"}).status_code == 429
    assert victim.get("/v1/jobs", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_auth_budget_slides_after_window_expiry() -> None:
    client, _, clock = _client(keys=["k1"], auth_limit=1)

    assert client.post(_PROMPT_URL).status_code == 401
    assert client.post(_PROMPT_URL).status_code == 429

    clock.advance(60.1)
    assert client.post(_PROMPT_URL).status_code == 401


def test_auth_budget_zero_keeps_previous_behavior() -> None:
    """`auth_limit=0` (`FONE_RATE_LIMIT_AUTH=0`) wyłącza limit 401 bez zmian."""
    client, _, _ = _client(keys=["k1"], auth_limit=0)

    for _ in range(5):
        response = client.post(_PROMPT_URL)
        assert response.status_code == 401
        assert "X-RateLimit-Limit" not in response.headers


def test_dev_mode_has_no_auth_budget_because_auth_is_off() -> None:
    """W trybie dev nie ma 401, więc budżet `auth` nie jest używany."""
    client, limiter, _ = _client(keys=[], auth_limit=1)

    assert client.post(
        _PROMPT_URL, headers={"Authorization": "Bearer whatever"}
    ).status_code == 200
    assert limiter.metrics_text().count('scope="auth"') == 2
    assert 'fone_rate_limit_allowed_total{scope="auth"} 0' in limiter.metrics_text()
    assert 'fone_rate_limit_rejected_total{scope="auth"} 0' in limiter.metrics_text()


def test_auth_budget_is_visible_in_metrics() -> None:
    """Metryki muszą pokazywać presję brute-force (issue #71)."""
    client, _, _ = _client(keys=["k1"], auth_limit=2)

    assert client.post(_PROMPT_URL).status_code == 401
    assert client.post(_PROMPT_URL).status_code == 401
    assert client.post(_PROMPT_URL).status_code == 429

    text = client.get("/metrics", headers={"Authorization": "Bearer k1"}).text
    assert 'fone_rate_limit_allowed_total{scope="auth"} 2' in text
    assert 'fone_rate_limit_rejected_total{scope="auth"} 1' in text


def test_public_health_probes_do_not_consume_the_auth_budget() -> None:
    """Probe `/health` nie marnują budżetu `auth` (liveness musi zostać publiczne)."""
    client, _, _ = _client(keys=["k1"], auth_limit=1)

    for _ in range(4):
        assert client.get("/health").status_code == 200
        assert client.head("/health/").status_code == 200

    # Budżet (1) jest nietknięty — pierwsze błędne auth nadal daje 401, nie 429.
    assert client.get("/v1/jobs").status_code == 401


def test_localhost_metrics_scrape_does_not_consume_the_auth_budget() -> None:
    """`/metrics` z localhosta bez klucza to dozwolony scrape, nie odrzucone auth."""
    client, _, _ = _client(keys=["k1"], auth_limit=1, client_host="127.0.0.1")

    for _ in range(3):
        assert client.get("/metrics").status_code == 200

    # Cały budżet (1) został dla naprawdę odrzuconej próby.
    headers = {"Authorization": "Bearer nope"}
    assert client.get("/v1/jobs", headers=headers).status_code == 401
    assert client.get("/v1/jobs", headers=headers).status_code == 429


def test_unauthenticated_metrics_attempt_counts_as_a_failed_auth() -> None:
    """Scrape `/metrics` bez klucza spoza localhosta to też odrzucone auth."""
    client, _, _ = _client(keys=["k1"], auth_limit=1)

    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics").status_code == 429


def test_client_identity_ignores_the_token_and_uses_the_ip() -> None:
    """`client_identity` nie zależy od tokena — w tym cały sens tego budżetu."""
    first = _fake_request("198.51.100.7")
    second = _fake_request("198.51.100.7", {"authorization": "Bearer something-else"})
    assert client_identity(first) == client_identity(second) == "ip:198.51.100.7"
    assert client_identity(_fake_request(None)) == "ip:unknown"


def test_dev_mode_ignores_bearer_for_identity() -> None:
    """Bez auth rotacja dowolnych tokenów nie może tworzyć nowych kubełków."""
    client, _, _ = _client(prompt_limit=1)
    first = client.post(_PROMPT_URL, headers={"Authorization": "Bearer arbitrary-a"})
    second = client.post(_PROMPT_URL, headers={"Authorization": "Bearer arbitrary-b"})
    assert first.status_code == 200
    assert second.status_code == 429


def test_window_slides_after_expiry() -> None:
    client, _, clock = _client(prompt_limit=1)
    assert client.post(_PROMPT_URL).status_code == 200
    assert client.post(_PROMPT_URL).status_code == 429

    clock.advance(60.1)
    assert client.post(_PROMPT_URL).status_code == 200


def test_retry_after_reflects_remaining_window() -> None:
    client, _, clock = _client(prompt_limit=1)
    assert client.post(_PROMPT_URL).status_code == 200
    clock.advance(10.0)

    response = client.post(_PROMPT_URL)
    assert response.status_code == 429
    assert int(response.headers["Retry-After"]) == 50


def test_disabled_limit_sends_no_limit_headers() -> None:
    client, _, _ = _client(prompt_limit=0, default_limit=0)
    for _ in range(5):
        response = client.post(_PROMPT_URL)
        assert response.status_code == 200
        assert "X-RateLimit-Limit" not in response.headers


# ── Wyjątki i metryki ─────────────────────────────────────────────────────


def test_health_and_metrics_are_exempt() -> None:
    client, _, _ = _client(prompt_limit=1, default_limit=1)

    for _ in range(5):
        assert client.get("/health").status_code == 200
        assert client.get("/metrics").status_code == 200

    assert client.get("/v1/jobs").status_code == 200
    assert client.get("/v1/jobs").status_code == 429


def test_metrics_exposes_allow_and_reject_counters() -> None:
    client, _, _ = _client(prompt_limit=1)

    assert client.post(_PROMPT_URL).status_code == 200
    assert client.post(_PROMPT_URL).status_code == 429

    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    text = response.text
    assert 'fone_rate_limit_allowed_total{scope="prompts"} 1' in text
    assert 'fone_rate_limit_rejected_total{scope="prompts"} 1' in text
    assert 'fone_rate_limit_allowed_total{scope="default"} 0' in text
    assert "fone_rate_limit_tracked_buckets" in text


def test_metrics_requires_auth_when_keys_configured() -> None:
    headers = {"Authorization": "Bearer k1"}
    client, _, _ = _client(keys=["k1"])
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=headers).status_code == 200


# ── Klasyfikacja i cap wiadomości ─────────────────────────────────────────


def test_classify_request_scopes() -> None:
    assert classify_request("POST", _PROMPT_URL) == PROMPT_SCOPE
    assert classify_request("POST", _PROMPT_URL + "/") == PROMPT_SCOPE
    assert classify_request("POST", "/prompt") == PROMPT_SCOPE
    assert classify_request("POST", "/prompt/stream") == PROMPT_SCOPE
    assert classify_request("GET", _PROMPT_URL) == DEFAULT_SCOPE
    assert classify_request("POST", "/v1/sessions") == DEFAULT_SCOPE


def test_message_length_cap_is_enforced() -> None:
    too_long = "x" * (MAX_PROMPT_MESSAGE_LENGTH + 1)
    for model in (PromptJobRequest, PromptRequest, PromptRequestStream):
        with pytest.raises(ValidationError):
            model(message=too_long)

    # Dokładnie 32 KB jest dozwolone.
    assert len(PromptJobRequest(message="x" * MAX_PROMPT_MESSAGE_LENGTH).message) == 32768


def test_message_length_cap_returns_422_from_http() -> None:
    client, _, _ = _client()
    response = client.post(
        "/v1/stub", json={"message": "x" * (MAX_PROMPT_MESSAGE_LENGTH + 1)}
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation"
