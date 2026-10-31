"""Testy logowania strukturalnego: JSON, korelacja i redakcja."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.jobs import JobStatus
from fone.logging_conf import (JsonFormatter, RequestIdFilter, TextFormatter,
                               configure_logging, install_request_id,
                               log_context)
from fone.redact import REDACTED
from tests.test_timeouts import _make_manager, _wait_terminal


def _record(
    message: str = "hello",
    *,
    level: int = logging.INFO,
    exc_info=None,
) -> logging.LogRecord:
    """Zbuduj rekord logu z opcjonalnym tracebackiem."""
    return logging.LogRecord(
        name="test.logger",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=message,
        args=(),
        exc_info=exc_info,
    )


def test_json_formatter_emits_one_valid_json_line() -> None:
    """Każda linia to poprawny JSON z podstawowymi polami."""
    record = _record("hello %s", level=logging.WARNING)
    record.msg = "hello %s"
    record.args = ("world",)
    filtered = RequestIdFilter().filter(record)

    payload = json.loads(JsonFormatter().format(record))

    assert filtered is True
    assert payload["level"] == "WARNING"
    assert payload["logger"] == "test.logger"
    assert payload["msg"] == "hello world"
    assert payload["ts"].endswith("Z")


def test_json_formatter_redacts_message_and_traceback() -> None:
    """Sekret w treści i w tracebacku nie trafia do JSON-a."""
    try:
        raise RuntimeError("apiKey=sk-json-secret-123456789")
    except RuntimeError:
        record = _record("token: supersecret", exc_info=sys.exc_info())

    payload = json.loads(JsonFormatter().format(record))

    assert "supersecret" not in payload["msg"]
    assert REDACTED in payload["msg"]
    assert "sk-json-secret-123456789" not in payload["exc_info"]
    assert "RuntimeError" in payload["exc_info"]

    text = TextFormatter("%(message)s").format(_record("token: supersecret"))
    assert "supersecret" not in text
    assert REDACTED in text


def test_request_id_filter_prefers_explicit_extra() -> None:
    """``extra=`` nadpisuje kontekst contextvars."""
    with log_context(request_id="ctx-id", session_id="s1", job_id="j1"):
        record = _record()
        record.request_id = "explicit-id"
        RequestIdFilter().filter(record)

    assert record.request_id == "explicit-id"
    assert record.session_id == "s1"
    assert record.job_id == "j1"


def test_configure_logging_is_idempotent_and_switches_format(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Konfiguracja używa jednego handlera i przełącza formatter."""
    monkeypatch.delenv("FONE_LOG_FORMAT", raising=False)
    handler = configure_logging(level="DEBUG", fmt="text")
    assert isinstance(handler.formatter, TextFormatter)
    assert logging.getLogger().level == logging.DEBUG

    same = configure_logging(level="INFO", fmt="json")
    assert same is handler
    assert isinstance(same.formatter, JsonFormatter)
    assert logging.getLogger().level == logging.INFO


def test_request_id_middleware_honours_header_and_generates_uuid(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nagłówek klienta jest zachowany, a brak/śmieci zastępuje UUID."""
    app = FastAPI()
    logger = logging.getLogger("test.request")

    @app.get("/log")
    async def log_route() -> dict[str, str]:
        logger.info("inside request")
        return {"ok": "true"}

    install_request_id(app)
    caplog.handler.addFilter(RequestIdFilter())
    caplog.set_level(logging.INFO, logger="test.request")
    client = TestClient(app)

    response = client.get("/log", headers={"X-Request-ID": "req-123"})
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-123"
    record = next(r for r in caplog.records if r.name == "test.request")
    assert record.request_id == "req-123"

    caplog.clear()
    generated = client.get("/log", headers={"X-Request-ID": "bad header!"})
    request_id = generated.headers["x-request-id"]
    assert request_id != "bad header!"
    assert re.fullmatch(r"[0-9a-f]{32}", request_id)
    record = next(r for r in caplog.records if r.name == "test.request")
    assert record.request_id == request_id


def test_access_log_contains_request_id_and_status(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Access-log ma metodę, ścieżkę, status i request_id."""
    app = FastAPI()

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "true"}

    install_request_id(app)
    caplog.set_level(logging.INFO, logger="fone.access")

    response = TestClient(app).get("/ping", headers={"X-Request-ID": "req-access"})
    assert response.status_code == 200

    record = next(r for r in caplog.records if r.name == "fone.access")
    assert record.request_id == "req-access"
    assert "GET /ping 200" in record.getMessage()


def test_request_id_is_present_on_error_response() -> None:
    """Nagłówek wraca także przy 404."""
    app = FastAPI()
    install_request_id(app)
    response = TestClient(app).get("/missing", headers={"X-Request-ID": "req-404"})
    assert response.status_code == 404
    assert response.headers["x-request-id"] == "req-404"


def test_full_job_cycle_logs_are_filterable_by_job_id(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pełny cykl promptu ma logi z ``job_id`` i ``session_id`` (JSON)."""
    registry, manager = _make_manager(tmp_path, command_timeout=1.0)
    caplog.handler.addFilter(RequestIdFilter())
    caplog.set_level(logging.INFO, logger="fone.jobs")

    async def scenario() -> str:
        manager.start()
        try:
            sid = registry.create().session_id
            job = manager.submit(sid, "hello")
            result = await _wait_terminal(manager, job.job_id)
            assert result.status == JobStatus.SUCCEEDED, result.error_message
            return job.job_id
        finally:
            await manager.shutdown()

    job_id = asyncio.run(scenario())

    records = [
        record
        for record in caplog.records
        if getattr(record, "job_id", None) == job_id
    ]
    assert records, "brak logów z job_id"
    assert any("job started" in record.getMessage() for record in records)
    assert any("job finished" in record.getMessage() for record in records)

    for record in records:
        assert record.session_id
        payload = json.loads(JsonFormatter().format(record))
        assert payload["job_id"] == job_id
        assert payload["session_id"] == record.session_id
