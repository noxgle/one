"""E2E: fone + realny `one` + lokalny backend OpenAI-compatible.

Test jest oznaczony ``integration`` (domyślnie deselektowany) i uruchamia się
tylko wtedy, gdy w ``PATH`` jest `one` w wersji równej pinowi z ``Dockerfile``.
Nie wymaga zewnętrznego modelu ani poświadczeń: serwer HTTP udaje minimalny
backend llama.cpp/OpenAI i zwraca deterministyczne ``ok``.

Uruchomienie (przykład z lokalnym `one` 0.1.162):

    PATH=/path/to/one-0.1.162/bin:$PATH \\
      ./venv/bin/python -m pytest tests/test_integration_local_provider.py -q -m integration
"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_jobs import build_jobs_router
from fone.api_session_control import build_session_control_router
from fone.api_sessions import build_sessions_router
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker

pytestmark = pytest.mark.integration

_MODEL = "fake-model"
#: Okno kontekstowe udostępniane przez fake backend. `one` rezerwuje output
#: (policy `endpoint-max`), więc okno musi być na tyle duże, żeby zmieścił
#: się system prompt + tura + minimum 2048 tokenów output.
_CONTEXT_WINDOW = 32_768
_REPO_ROOT = Path(__file__).resolve().parents[1]
_DOCKERFILE = _REPO_ROOT / "Dockerfile"
_SEMVER = re.compile(r"\b(\d+\.\d+\.\d+)\b")


def _pinned_version() -> str:
    """Zwróć pin `one-agent` z Dockerfile."""
    match = re.search(
        r"^ARG\s+ONE_AGENT_VERSION=(\S+)\s*$",
        _DOCKERFILE.read_text(encoding="utf-8"),
        flags=re.MULTILINE,
    )
    assert match, "Dockerfile nie zawiera ARG ONE_AGENT_VERSION"
    return match.group(1)


def _installed_version(one: str) -> str | None:
    """Zwróć wersję `one --version` albo ``None``."""
    import subprocess

    try:
        proc = subprocess.run(
            [one, "--version"], capture_output=True, text=True, timeout=15, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = _SEMVER.search(f"{proc.stdout}\n{proc.stderr}")
    return match.group(1) if match else None


_ONE = shutil.which("one")
if _ONE is None:
    pytest.skip("brak `one` w PATH — test E2E pominięty", allow_module_level=True)
if _installed_version(_ONE) != _pinned_version():
    pytest.skip(
        f"`one` {_installed_version(_ONE)} != pin {_pinned_version()}; "
        "uruchom test z wersją z Dockerfile",
        allow_module_level=True,
    )


class _FakeBackendHandler(BaseHTTPRequestHandler):
    """Minimalny backend zgodny z OpenAI Chat Completions."""

    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: ANN002
        pass

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/props"):
            self._json({"default_generation_settings": {"n_ctx": _CONTEXT_WINDOW}})
        elif self.path.startswith("/v1/models"):
            self._json({"object": "list", "data": [{"id": _MODEL, "object": "model"}]})
        else:
            self._json({"error": "not found"}, status=404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self._json({"error": "bad json"}, status=400)
            return
        if self.path.startswith("/tokenize"):
            self._json({"tokens": [1, 2, 3]})
            return
        if self.path.startswith("/detokenize"):
            self._json({"content": "ok"})
            return
        if not self.path.startswith("/v1/chat/completions"):
            self._json({"error": "not found"}, status=404)
            return

        if payload.get("stream"):
            chunks = [
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}
                    ],
                },
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
                },
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {
                    "id": "chatcmpl-fake",
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
                },
            ]
            body = b"".join(b"data: " + json.dumps(chunk).encode() + b"\n\n" for chunk in chunks)
            body += b"data: [DONE]\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self._json(
            {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
            }
        )


@pytest.fixture()
def fake_backend() -> Iterator[int]:
    """Uruchom lokalny backend i zwróć jego port."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeBackendHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _write_one_home(home: Path, backend_port: int) -> None:
    """Skonfiguruj izolowany one-home na lokalny backend."""
    home.mkdir(parents=True, exist_ok=True)
    (home / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "llama.cpp": [
                        {
                            "id": _MODEL,
                            "reasoning": False,
                            "contextWindow": _CONTEXT_WINDOW,
                            "url": f"http://127.0.0.1:{backend_port}",
                            "toolParser": [{"type": "raw-function-call"}, {"type": "json"}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (home / "settings.json").write_text(
        json.dumps(
            {
                "defaultProvider": "llama.cpp",
                "defaultModel": _MODEL,
                "defaultThinkingLevel": "off",
                "defaultTemperature": 0.0,
                "enabledModels": [f"llama.cpp/{_MODEL}"],
                "subagents": {"enabled": False},
                "mcpServers": {},
                "tools": {"maxSteps": 5, "approval": False},
            }
        ),
        encoding="utf-8",
    )


@contextmanager
def _client(tmp_path: Path, backend_port: int) -> Iterator[tuple[TestClient, JobManager]]:
    """Aplikacja fone z realnym workerem `one` i lokalnym backendem."""
    one_home = tmp_path / "one-home"
    _write_one_home(one_home, backend_port)
    registry = SessionRegistry(tmp_path)

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            one_home,
            rpc_command=[_ONE, "--mode", "rpc"],
            command_timeout=30.0,
            accept_timeout=10.0,
            text_fetch_timeout=10.0,
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=one_home,
        worker_factory=factory,
        max_running_jobs=2,
        idle_timeout=3600.0,
    )

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_jobs_router(manager))
    app.include_router(
        build_session_control_router(
            registry,
            get_worker=manager.get_worker,
            get_or_create_worker=manager.get_or_create_worker,
        )
    )

    with TestClient(app) as client:
        yield client, manager


def _wait_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    body: dict = {}
    while time.monotonic() < deadline:
        body = client.get(f"/v1/jobs/{job_id}?include_transcript=true").json()
        if body["status"] in {"succeeded", "failed", "aborted", "interrupted", "timeout"}:
            return body
        time.sleep(0.05)
    raise AssertionError(f"job {job_id} nie zakończył się: {body}")


def test_real_one_prompt_with_local_backend(tmp_path: Path, fake_backend: int) -> None:
    """Realny `one` przechodzi przez fone do lokalnego backendu."""
    with _client(tmp_path, fake_backend) as (client, _manager):
        sid = client.post("/v1/sessions", json={"name": "one-local"}).json()["session_id"]
        first = client.post(
            f"/v1/sessions/{sid}/prompts",
            json={"message": "odpowiedz jednym slowem: ok"},
        )
        assert first.status_code == 202, first.text
        result = _wait_job(client, first.json()["job_id"])
        assert result["status"] == "succeeded", result
        assert result["result_text"] == "ok", result
        types = {event.get("type") for event in result["transcript"]}
        assert {"turn_end", "agent_end", "message_end"} <= types, types

        second = client.post(
            f"/v1/sessions/{sid}/prompts",
            json={"message": "jeszcze raz: ok"},
        )
        assert second.status_code == 202, second.text
        result2 = _wait_job(client, second.json()["job_id"])
        assert result2["status"] == "succeeded", result2
        assert result2["result_text"] == "ok", result2

        messages = client.get(f"/v1/sessions/{sid}/messages").json()["messages"]
        assert messages, "historia sesji jest pusta"
