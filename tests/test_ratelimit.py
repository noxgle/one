"""Testy rate-limitu, nagłówków limitów, /metrics i capu długości promptu."""
from __future__ import annotations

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
    DEFAULT_SCOPE,
    PROMPT_SCOPE,
    RateLimiter,
    build_metrics_router,
    classify_request,
    install_rate_limit,
)

_SESSION_ID = "a" * 32
_PROMPT_URL = f"/v1/sessions/{_SESSION_ID}/prompts"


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
    window_seconds: float = 60.0,
    keys: list[str] | None = None,
    clock: FakeClock | None = None,
) -> tuple[TestClient, RateLimiter, FakeClock]:
    """Zbuduj aplikację z limiterem, stubami endpointów i opcjonalnym auth."""
    clock = clock or FakeClock()
    limiter = RateLimiter(
        prompt_limit=prompt_limit,
        default_limit=default_limit,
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
        install_auth(app, keys_provider=lambda: keys)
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

    return TestClient(app), limiter, clock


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


def test_unauthorized_requests_are_not_rate_limited() -> None:
    client, _, _ = _client(prompt_limit=1, keys=["k1"])
    for _ in range(3):
        assert client.post(_PROMPT_URL).status_code == 401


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
