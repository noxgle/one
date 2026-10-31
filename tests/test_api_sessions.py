"""Testy jednostkowe API CRUD sesji v1 — /v1/sessions."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.auth import install_auth
from fone.errors import CODE_NOT_FOUND, CODE_SESSION_LIMIT, install_error_handlers
from fone.sessions import SessionLimitError, SessionRegistry
from fone.api_sessions import build_sessions_router


# ── helpers ────────────────────────────────────────────────────────────────


def make_session_app(
    max_sessions: int = 8,
    keys: list[str] | None = None,
) -> tuple[FastAPI, TestClient, SessionRegistry]:
    """Zbuduj aplikację testową z rejestr sesji i routem /v1/sessions.

    Returns:
        (app, client, registry) — klient z raise_server_exceptions=False.
    """
    td = tempfile.TemporaryDirectory()
    registry = SessionRegistry(data_dir=td.name, max_sessions=max_sessions)
    app = FastAPI()
    install_error_handlers(app)
    app.state.session_workers: dict[str, Any] = {}
    app.state._tmpdir = td  # utrzymaj przy życiu; GC czyści po teście

    if keys is not None:
        install_auth(app, keys_provider=lambda: keys)

    app.include_router(
        build_sessions_router(
            registry,
            get_worker=lambda sid: app.state.session_workers.get(sid),
        )
    )

    client = TestClient(app, raise_server_exceptions=False)
    return app, client, registry


# ── 1. create → 201 ──────────────────────────────────────────────────────


class TestCreateSession(unittest.TestCase):
    """Endpoint POST /v1/sessions — tworzenie sesji."""

    def test_create_returns_201_with_session_data(self):
        _, client, _ = make_session_app()
        r = client.post("/v1/sessions", json={"name": "test-session"})
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertEqual(len(body["session_id"]), 32)
        # uuid4 hex = 32 znaki
        int(body["session_id"], 16)
        self.assertEqual(body["state"], "idle")
        self.assertEqual(body["name"], "test-session")
        self.assertIsNotNone(body["cwd"])
        self.assertIsNotNone(body["created_at"])
        self.assertIsNotNone(body["last_used_at"])

    def test_create_without_name(self):
        _, client, _ = make_session_app()
        r = client.post("/v1/sessions", json={})
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertIsNone(body["name"])

    def test_create_creates_workspace_dir(self):
        _, client, registry = make_session_app()
        r = client.post("/v1/sessions", json={"name": "dir-test"})
        self.assertEqual(r.status_code, 201)
        body = r.json()
        cwd = Path(body["cwd"])
        assert cwd.exists()
        assert cwd.is_dir()

    def test_create_no_body(self):
        """Brak ciała żądania — domyślnie name=None."""
        _, client, _ = make_session_app()
        r = client.post("/v1/sessions")
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertIsNone(body["name"])

    def test_create_invalid_name_type(self):
        """name nie-string → 422 validation."""
        _, client, _ = make_session_app()
        r = client.post("/v1/sessions", json={"name": 123})
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], "validation")


# ── 2. get session ───────────────────────────────────────────────────────


class TestGetSession(unittest.TestCase):
    """Endpoint GET /v1/sessions/{session_id}."""

    def test_get_existing_session(self):
        _, client, registry = make_session_app()
        s = registry.create(name="get-test")
        r = client.get(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["session_id"], s.session_id)
        self.assertEqual(body["name"], "get-test")

    def test_get_nonexistent_correct_format_404(self):
        _, client, _ = make_session_app()
        fake_id = "a" * 32
        r = client.get(f"/v1/sessions/{fake_id}")
        self.assertEqual(r.status_code, 404)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], CODE_NOT_FOUND)


# ── 3. list sessions ─────────────────────────────────────────────────────


class TestListSessions(unittest.TestCase):
    """Endpoint GET /v1/sessions."""

    def test_list_returns_created_sessions_sorted(self):
        _, client, registry = make_session_app()
        s1 = registry.create(name="first")
        s2 = registry.create(name="second")
        s3 = registry.create(name="third")

        r = client.get("/v1/sessions")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("sessions", body)
        self.assertEqual(len(body["sessions"]), 3)
        # Posortowane po created_at (rosąco)
        timestamps = [s["created_at"] for s in body["sessions"]]
        self.assertEqual(timestamps, sorted(timestamps))


# ── 4. delete session ────────────────────────────────────────────────────


class TestDeleteSession(unittest.TestCase):
    """Endpoint DELETE /v1/sessions/{session_id}."""

    def test_delete_returns_204(self):
        _, client, registry = make_session_app()
        s = registry.create(name="delete-test")
        r = client.delete(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.content, b"")

    def test_delete_then_get_returns_404(self):
        _, client, registry = make_session_app()
        s = registry.create(name="delete-then-get")
        client.delete(f"/v1/sessions/{s.session_id}")
        r = client.get(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 404)

    def test_delete_nonexistent_returns_404(self):
        _, client, _ = make_session_app()
        fake_id = "b" * 32
        r = client.delete(f"/v1/sessions/{fake_id}")
        self.assertEqual(r.status_code, 404)

    def test_double_delete_second_returns_404(self):
        _, client, registry = make_session_app()
        s = registry.create(name="double-delete")
        client.delete(f"/v1/sessions/{s.session_id}")
        r = client.delete(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 404)


# ── 5. validation — session_id format ────────────────────────────────────


class TestSessionIdValidation(unittest.TestCase):
    """Walidacja formatu session_id — 32 znaki hex."""

    def test_short_id_422(self):
        _, client, _ = make_session_app()
        r = client.get("/v1/sessions/abc")
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], "validation")

    def test_uppercase_hex_422(self):
        _, client, _ = make_session_app()
        # "XYZ" — nie hex
        r = client.get("/v1/sessions/XYZxyzxyzxyzxyzxyzxyzxyzxyzxyzxyz")
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertEqual(body["error"]["code"], "validation")

    def test_uuid_with_dashes_422(self):
        _, client, _ = make_session_app()
        r = client.get("/v1/sessions/550e8400-e29b-41d4-a716-446655440000")
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertEqual(body["error"]["code"], "validation")

    def test_valid_hex_gets_200_or_404(self):
        """Poprawny format → 200 (jesli istnieje) lub 404 (jeśli nie)."""
        _, client, registry = make_session_app()
        # Nieistniejąca, ale poprawna forma → 404
        valid_id = "a" * 32
        r = client.get(f"/v1/sessions/{valid_id}")
        self.assertEqual(r.status_code, 404)


# ── 6. limit ─────────────────────────────────────────────────────────────


class TestSessionLimit(unittest.TestCase):
    """Limit sesji — SessionLimitError → 409."""

    def test_third_create_raises_409_with_max_sessions_2(self):
        _, client, registry = make_session_app(max_sessions=2)
        registry.create(name="s1")
        registry.create(name="s2")
        r = client.post("/v1/sessions", json={"name": "s3"})
        self.assertEqual(r.status_code, 409)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], CODE_SESSION_LIMIT)


# ── 7. name length validation ────────────────────────────────────────────


class TestNameValidation(unittest.TestCase):
    """Walidacja pola name — max 200 znaków."""

    def test_name_200_chars_ok(self):
        _, client, _ = make_session_app()
        name = "x" * 200
        r = client.post("/v1/sessions", json={"name": name})
        self.assertEqual(r.status_code, 201)

    def test_name_201_chars_422(self):
        _, client, _ = make_session_app()
        name = "x" * 201
        r = client.post("/v1/sessions", json={"name": name})
        self.assertEqual(r.status_code, 422)
        body = r.json()
        self.assertEqual(body["error"]["code"], "validation")


# ── 8. worker stop on delete ─────────────────────────────────────────────


class TestDeleteWithWorker(unittest.TestCase):
    """DELETE z podanym get_worker i SessionWorker."""

    def test_delete_calls_worker_stop_and_removes_session(self):
        """Gdy get_worker zwraca workera → stop() wywołany, sesja usunięta."""
        td = tempfile.TemporaryDirectory()
        registry = SessionRegistry(data_dir=td.name, max_sessions=8)
        app = FastAPI()
        install_error_handlers(app)
        app.state._tmpdir = td
        app.state.session_workers: dict[str, Any] = {}

        # AsyncMock ma stop=AsyncMock() domyślnie
        worker = AsyncMock()

        s = registry.create(name="worker-test")
        app.state.session_workers[s.session_id] = worker

        app.include_router(
            build_sessions_router(
                registry,
                get_worker=lambda sid: app.state.session_workers.get(sid),
            )
        )
        client = TestClient(app, raise_server_exceptions=False)

        r = client.delete(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 204)
        # Worker stop został wywołany
        self.assertTrue(worker.stop.called)
        # Sesja usunięta
        self.assertIsNone(registry.get(s.session_id))

    def test_delete_without_worker_still_works(self):
        """Gdy get_worker zwraca None → delete działa bez worker.stop()."""
        _, client, registry = make_session_app()
        s = registry.create(name="no-worker-delete")
        r = client.delete(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 204)
        self.assertIsNone(registry.get(s.session_id))

    def test_delete_worker_stop_raises_exception_still_204(self):
        """Gdy worker.stop() podnosi wyjątek → delete i tak zwraca 204."""
        td = tempfile.TemporaryDirectory()
        registry = SessionRegistry(data_dir=td.name, max_sessions=8)
        app = FastAPI()
        install_error_handlers(app)
        app.state._tmpdir = td
        app.state.session_workers: dict[str, Any] = {}

        async def failing_stop() -> None:
            raise RuntimeError("worker is dead")

        # Override stop to raise — replace the AsyncMock.stop
        worker = AsyncMock()
        worker.stop = failing_stop  # noqa: B010 — deliberate override for test

        s = registry.create(name="failing-worker")
        app.state.session_workers[s.session_id] = worker

        app.include_router(
            build_sessions_router(
                registry,
                get_worker=lambda sid: app.state.session_workers.get(sid),
            )
        )
        client = TestClient(app, raise_server_exceptions=False)

        r = client.delete(f"/v1/sessions/{s.session_id}")
        self.assertEqual(r.status_code, 204)
        # Sesja nadal usunięta
        self.assertIsNone(registry.get(s.session_id))


# ── 9. auth ──────────────────────────────────────────────────────────────


class TestAuthIntegration(unittest.TestCase):
    """Integracja z auth middleware — POST /v1/sessions wymaga klucza."""

    def test_post_without_auth_returns_401(self):
        _, client, _ = make_session_app(keys=["k1"])
        r = client.post("/v1/sessions", json={"name": "auth-test"})
        self.assertEqual(r.status_code, 401)
        body = r.json()
        self.assertFalse(body["success"])
        self.assertEqual(body["error"]["code"], "unauthorized")

    def test_post_with_auth_returns_201(self):
        _, client, _ = make_session_app(keys=["k1"])
        r = client.post(
            "/v1/sessions",
            json={"name": "auth-test"},
            headers={"Authorization": "Bearer k1"},
        )
        self.assertEqual(r.status_code, 201)
        body = r.json()
        self.assertEqual(body["name"], "auth-test")

    def test_get_without_auth_returns_401(self):
        _, client, _ = make_session_app(keys=["k1"])
        r = client.get("/v1/sessions")
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
