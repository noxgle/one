"""Testy hardeningu HTTP: nagłówki, CORS, trusted hosts i body limit."""
from __future__ import annotations

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from fone.config import ConfigError, HttpConfig
from fone.http_hardening import install_http_hardening

_HTTP_ENVS = (
    "FONE_HOST",
    "FONE_PORT",
    "FONE_CORS_ORIGINS",
    "FONE_TRUSTED_HOSTS",
    "FONE_PROXY_HEADERS",
    "FONE_FORWARDED_ALLOW_IPS",
    "FONE_MAX_BODY_BYTES",
)


def _clear_http_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _HTTP_ENVS:
        monkeypatch.delenv(name, raising=False)


def _app(config: HttpConfig) -> FastAPI:
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    install_http_hardening(app, config)
    return app


def test_http_config_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Domyślnie bind lokalny, brak CORS i trusted hosts."""
    _clear_http_env(monkeypatch)
    assert HttpConfig.from_env() == HttpConfig()
    assert HttpConfig.from_env().host == "127.0.0.1"

    monkeypatch.setenv("FONE_HOST", "0.0.0.0")
    monkeypatch.setenv("FONE_PORT", "9000")
    monkeypatch.setenv("FONE_CORS_ORIGINS", "https://a.example, https://b.example")
    monkeypatch.setenv("FONE_TRUSTED_HOSTS", "a.example,b.example")
    monkeypatch.setenv("FONE_PROXY_HEADERS", "true")
    monkeypatch.setenv("FONE_FORWARDED_ALLOW_IPS", "10.0.0.1")
    monkeypatch.setenv("FONE_MAX_BODY_BYTES", "1024")

    cfg = HttpConfig.from_env()
    assert cfg.host == "0.0.0.0"
    assert cfg.port == 9000
    assert cfg.cors_origins == ("https://a.example", "https://b.example")
    assert cfg.trusted_hosts == ("a.example", "b.example")
    assert cfg.proxy_headers is True
    assert cfg.forwarded_allow_ips == "10.0.0.1"
    assert cfg.max_body_bytes == 1024


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FONE_PORT", "70000"),
        ("FONE_PORT", "not-a-port"),
        ("FONE_MAX_BODY_BYTES", "0"),
        ("FONE_PROXY_HEADERS", "maybe"),
    ],
)
def test_http_config_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    """Port, body limit i bool są walidowane przy starcie (bez clampowania)."""
    _clear_http_env(monkeypatch)
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=name):
        HttpConfig.from_env()


def test_security_headers_on_success_and_rejection() -> None:
    """Nagłówki bezpieczeństwa są także na odpowiedzi 413."""
    app = _app(HttpConfig(max_body_bytes=10))
    client = TestClient(app)

    ok = client.get("/health")
    assert ok.status_code == 200
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert ok.headers["referrer-policy"] == "no-referrer"
    assert ok.headers["x-frame-options"] == "DENY"

    rejected = client.post("/echo", content=b"x" * 11)
    assert rejected.status_code == 413
    assert rejected.json()["error"]["code"] == "validation"
    assert rejected.headers["x-content-type-options"] == "nosniff"


def test_body_limit_allows_exact_size() -> None:
    """Body równe limitowi przechodzi, większe jest odrzucane."""
    app = _app(HttpConfig(max_body_bytes=10))
    client = TestClient(app)

    assert client.post("/echo", content=b"x" * 10).status_code == 200
    assert client.post("/echo", content=b"x" * 11).status_code == 413


def test_cors_allow_list_and_default_deny() -> None:
    """CORS działa tylko dla skonfigurowanych originów."""
    app = _app(HttpConfig(cors_origins=("https://allowed.example",)))
    client = TestClient(app)

    preflight = client.options(
        "/health",
        headers={
            "Origin": "https://allowed.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert preflight.status_code == 200
    assert (
        preflight.headers["access-control-allow-origin"]
        == "https://allowed.example"
    )

    denied = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in denied.headers


def test_default_has_no_cors_headers() -> None:
    """Bez allow-listy żaden origin nie dostaje nagłówków CORS."""
    client = TestClient(_app(HttpConfig()))
    response = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


def test_trusted_hosts_reject_unknown_host() -> None:
    """Host spoza allow-listy dostaje 400, dozwolony przechodzi."""
    app = _app(HttpConfig(trusted_hosts=("allowed.example",)))
    client = TestClient(app, base_url="http://allowed.example")

    assert client.get("/health").status_code == 200
    rejected = client.get("/health", headers={"host": "evil.example"})
    assert rejected.status_code == 400
