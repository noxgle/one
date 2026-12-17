"""Testy redakcji sekretów w logach i komendach RPC."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.errors import install_error_handlers
from fone.models import RpcCommand
from fone.redact import (REDACTED, redact, redact_exception, redact_payload,
                         redact_rpc_line)
from fone.rpc_bridge import OneRPCBridge
from tests.test_prompt_barrier import FakeProcess, _simulate_reader


def test_redact_api_key_forms() -> None:
    """Klucze w JSON, query i nagłówkach są ukrywane."""
    assert "sk-secret123456789" not in redact(
        '{"apiKey": "sk-secret123456789"}'
    )
    assert "sk-secret123456789" not in redact("api_key=sk-secret123456789")
    assert "sk-secret123456789" not in redact(
        "Authorization: Bearer sk-secret123456789"
    )
    assert "dXNlcjpwYXNz" not in redact("Authorization: Basic dXNlcjpwYXNz")
    assert REDACTED in redact("token: supersecret")


def test_redact_sk_pattern_and_normal_text() -> None:
    """Wzorzec ``sk-...`` jest łapany także bez etykiety."""
    assert "sk-proj-abcdef1234567890" not in redact(
        "użyj sk-proj-abcdef1234567890"
    )
    assert redact("zwykły tekst bez sekretów") == "zwykły tekst bez sekretów"


def test_redact_payload_nested_and_login_message() -> None:
    """Rekurencja obejmuje zagnieżdżone słowniki, a login ukrywa message."""
    payload = {
        "type": "login",
        "message": "sam-klucz-bez-etykiety",
        "auth": {"api_key": "sk-secret123456789", "user": "alice"},
        "items": [{"token": "abc123"}],
    }
    redacted = redact_payload(payload)
    assert redacted["message"] == REDACTED
    assert redacted["auth"]["api_key"] == REDACTED
    assert redacted["auth"]["user"] == "alice"
    assert redacted["items"][0]["token"] == REDACTED


def test_redact_rpc_line_login_and_invalid_json() -> None:
    """Linia login jest redagowana; błędny JSON przechodzi przez redakcję tekstową."""
    line = json.dumps(
        {
            "id": "1",
            "type": "login",
            "message": "raw-secret",
            "apiKey": "sk-secret123456789",
        }
    )
    result = redact_rpc_line(line)
    assert "raw-secret" not in result
    assert "sk-secret123456789" not in result
    assert json.loads(result)["type"] == "login"

    assert "sk-secret123456789" not in redact_rpc_line(
        '{"apiKey": "sk-secret123456789"'
    )


def test_redact_exception_formats_traceback_without_secret() -> None:
    """Traceback wyjątku jest formatowany, ale sekret z komunikatu znika."""
    try:
        raise RuntimeError("apiKey=sk-exception-secret-123456789")
    except RuntimeError as exc:
        formatted = redact_exception(exc)

    assert "Traceback (most recent call last)" in formatted
    assert "RuntimeError" in formatted
    assert "sk-exception-secret-123456789" not in formatted
    assert REDACTED in formatted


def test_send_command_log_redacts_login_secret(caplog: pytest.LogCaptureFixture) -> None:
    """Debug log komendy login nie zawiera jawnego klucza."""
    fake = FakeProcess()
    bridge = OneRPCBridge(command_timeout=1.0)
    bridge._process = fake
    bridge._running = True
    secret = "sk-login-secret-123456789"
    command = RpcCommand(
        id="login-1",
        type="login",
        message=json.dumps({"apiKey": secret}),
    )
    fake.push_response(
        {"id": "login-1", "type": "response", "command": "login", "success": True}
    )

    async def run() -> None:
        reader = asyncio.create_task(_simulate_reader(bridge))
        try:
            with caplog.at_level(logging.DEBUG, logger="fone.rpc_bridge"):
                await bridge.send_command(command)
        finally:
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass

    asyncio.run(run())

    assert secret not in caplog.text
    assert REDACTED in caplog.text


def test_prompt_log_redacts_sk_secret(caplog: pytest.LogCaptureFixture) -> None:
    """Debug log promptu nie zawiera wzorca ``sk-...``."""
    fake = FakeProcess()
    bridge = OneRPCBridge(command_timeout=0.05, accept_timeout=0.2)
    bridge._process = fake
    bridge._running = True
    secret = "sk-prompt-secret-123456789"
    fake.push_response(
        {"id": "p1", "type": "response", "command": "prompt", "success": True}
    )

    async def run() -> None:
        reader = asyncio.create_task(_simulate_reader(bridge))
        try:
            with caplog.at_level(logging.DEBUG, logger="fone.rpc_bridge"):
                with pytest.raises(TimeoutError):
                    await bridge.run_prompt("p1", f"użyj {secret}")
        finally:
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass

    asyncio.run(run())

    assert secret not in caplog.text
    assert REDACTED in caplog.text


def test_unhandled_error_log_redacts_secret(caplog: pytest.LogCaptureFixture) -> None:
    """Handler 500 nie loguje jawnego sekretu z wyjątku."""
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError("apiKey=sk-error-secret-123456789")

    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="fone.errors"):
        response = client.get("/boom")

    assert response.status_code == 500
    assert "sk-error-secret-123456789" not in caplog.text
    assert REDACTED in caplog.text
