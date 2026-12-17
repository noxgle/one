"""Auth Bearer + error model tests (Phase 3)."""
from __future__ import annotations

import logging
import unittest
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel

from fone.auth import (
    install_auth,
    is_localhost,
    load_api_keys,
    parse_bearer,
    verify_token,
)
from fone.errors import (
    ApiError,
    CODE_CONFLICT,
    CODE_INTERNAL,
    CODE_NOT_FOUND,
    CODE_UNAUTHORIZED,
    CODE_VALIDATION,
    error_response,
    install_error_handlers,
)


# ── helpers ────────────────────────────────────────────────────────────────

class EchoBody(BaseModel):
    text: str


def make_app(keys):
    app = FastAPI()
    install_error_handlers(app)
    install_auth(app, keys_provider=lambda: keys)

    @app.api_route("/health", methods=["GET", "HEAD"])
    async def health():
        return {"status": "healthy"}

    @app.get("/protected")
    async def protected():
        return {"ok": True}

    @app.get("/metrics")
    async def metrics():
        return {"m": 1}

    @app.post("/echo")
    async def echo(body: EchoBody):
        return {"text": body.text}

    return app


# ── 1-4: basic auth / public ───────────────────────────────────────────────

class TestAuthBasic(unittest.TestCase):
    def setUp(self):
        self.app = make_app(["secret-key-1", "secret-key-2"])
        self.client = TestClient(self.app)

    # 1. brak nagłówka → 401
    def test_no_header_returns_401(self):
        r = self.client.get("/protected")
        self.assertEqual(r.status_code, 401)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], "unauthorized")

    # 3. poprawny klucz + lowercase "bearer"
    def test_valid_key_lowercase_bearer(self):
        r = self.client.get(
            "/protected", headers={"Authorization": "bearer secret-key-1"}
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])

    # 4a. /health bez klucza → 200
    def test_health_public(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)

    # 4b. /protected bez klucza → 401
    def test_protected_requires_auth(self):
        r = self.client.get("/protected")
        self.assertEqual(r.status_code, 401)

    # M1. HEAD /health → 200 (middleware + route obsługują HEAD).
    def test_head_health_public(self):
        r = self.client.head("/health")
        self.assertEqual(r.status_code, 200)

    # MN1. /health/ → 200 (TestClient follow_redirects → 200).
    def test_health_trailing_slash_public(self):
        r = self.client.get("/health/")
        self.assertEqual(r.status_code, 200)

    # Metrics z localhost bez klucza → 200.
    def test_metrics_localhost_allowed_without_key(self):
        app = make_app(["key"])
        client = TestClient(app, client=("127.0.0.1", 12345))
        r = client.get("/metrics")
        self.assertEqual(r.status_code, 200)

    # 2. wzmocniony: ciało złego klucza == ciało bez nagłówka.
    def test_wrong_key_returns_401(self):
        r_bad = self.client.get(
            "/protected", headers={"Authorization": "Bearer wrong-key"}
        )
        self.assertEqual(r_bad.status_code, 401)
        r_missing = self.client.get("/protected")
        self.assertEqual(r_bad.json(), r_missing.json())


# ── 5: verify_token hits ALL keys ──────────────────────────────────────────

class TestVerifyToken(unittest.TestCase):
    def test_all_keys_checked(self):
        keys = ["key-a", "key-b"]
        with patch("fone.auth.hmac.compare_digest") as mock:
            mock.return_value = False
            verify_token("bad-token", keys)
            self.assertEqual(mock.call_count, 2)

    def test_good_key_short_circuits_logic_but_not_iteration(self):
        """Dopiero że `verify_token` używa `|=` — iteruje przez WSZYSTKIE."""
        keys = ["key-a", "key-b", "key-c"]
        with patch("fone.auth.hmac.compare_digest") as mock:
            mock.side_effect = [False, True, False]
            result = verify_token("key-b", keys)
            self.assertTrue(result)
            self.assertEqual(mock.call_count, 3)  # wszystkie 3


# ── 6: keys never in logs ─────────────────────────────────────────────────


def test_secret_not_in_logs_on_wrong_key(caplog):
    caplog.set_level(logging.DEBUG)
    app = make_app(["correct-key"])
    client = TestClient(app, raise_server_exceptions=False)
    client.get(
        "/protected", headers={"Authorization": "Bearer super-secret-key"}
    )
    assert "super-secret-key" not in caplog.text


def test_correct_key_not_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    app = make_app(["my-secret"])
    client = TestClient(app, raise_server_exceptions=False)
    client.get(
        "/protected", headers={"Authorization": "Bearer my-secret"}
    )
    assert "my-secret" not in caplog.text


# ── 7: is_localhost ────────────────────────────────────────────────────────

class TestIsLocalhost(unittest.TestCase):
    def test_true_values(self):
        for h in ("127.0.0.1", "::1", "localhost", "localhost.localdomain"):
            self.assertTrue(is_localhost(h), h)

    def test_false_values(self):
        for h in ("192.168.1.5", "example.com", None, ""):
            self.assertFalse(is_localhost(h), h)

    def test_metrics_localhost_access(self):
        """Domyślny TestClient ma host='testserver.local', więc /metrics → 401."""
        app = make_app(["key"])
        client = TestClient(app)
        r = client.get("/metrics")
        self.assertEqual(r.status_code, 401)  # nie-localhost, brak klucza


# ── 8: dev mode (empty keys) ──────────────────────────────────────────────

class TestDevMode(unittest.TestCase):
    def test_dev_mode_no_auth(self):
        app = make_app([])
        client = TestClient(app)
        r = client.get("/protected")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])


# ── 9: error handlers ─────────────────────────────────────────────────────

class TestErrorHandlers(unittest.TestCase):
    def test_http_exception_404(self):
        app = FastAPI()
        install_error_handlers(app)

        @app.get("/gone")
        async def gone():
            raise HTTPException(status_code=404, detail="nope")

        client = TestClient(app)
        r = client.get("/gone")
        self.assertEqual(r.status_code, 404)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], CODE_NOT_FOUND)
        self.assertEqual(body["error"]["message"], "nope")

    def test_api_error_conflict(self):
        app = FastAPI()
        install_error_handlers(app)

        @app.get("/conflict")
        async def conflict():
            raise ApiError(409, CODE_CONFLICT, "koliduje")

        client = TestClient(app)
        r = client.get("/conflict")
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], CODE_CONFLICT)
        self.assertEqual(body["error"]["message"], "koliduje")


# ── 10: validation error ──────────────────────────────────────────────────

class TestValidation(unittest.TestCase):
    def test_pydantic_validation_422(self):
        app = make_app(["key"])
        client = TestClient(app, raise_server_exceptions=False)
        r = client.post(
            "/echo", json={"wrong_field": "x"}, headers={"Authorization": "Bearer key"}
        )
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], CODE_VALIDATION)


# ── 11: integration with fone.main ────────────────────────────────────────

class TestIntegrationWithMain(unittest.TestCase):
    def test_integration(self):
        import os

        monkeypatch_keys = "sekret-123"
        old = os.environ.get("FONE_API_KEYS")
        try:
            os.environ["FONE_API_KEYS"] = monkeypatch_keys
            # Ponowny import po ustawieniu env — użyj importlib.reload
            import importlib

            # zaimportuj główny app — nie używamy context managera lifespan
            # (TestClient z lifespan = RuntimeError). Importuj przez import.
            from fone.main import app as main_app

            client = TestClient(main_app, raise_server_exceptions=False)

            # /health — publiczny, 200
            r = client.get("/health")
            self.assertEqual(r.status_code, 200)

            # HEAD /health — publiczny, 200
            r = client.head("/health")
            self.assertEqual(r.status_code, 200)

            # /status — chroniony, 401
            r = client.get("/status")
            self.assertEqual(r.status_code, 401)
            self.assertEqual(r.json()["error"]["code"], CODE_UNAUTHORIZED)

            # /status z kluczem — 200
            r = client.get(
                "/status", headers={"Authorization": f"Bearer {monkeypatch_keys}"}
            )
            self.assertEqual(r.status_code, 200)
        finally:
            if old is None:
                os.environ.pop("FONE_API_KEYS", None)
            else:
                os.environ["FONE_API_KEYS"] = old
