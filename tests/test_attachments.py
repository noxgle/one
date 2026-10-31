"""Testy uploadu załączników i mapowania ID→ścieżka w promptach (Faza 3)."""
from __future__ import annotations

import json
import re
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_attachments import build_attachments_router
from fone.api_jobs import build_jobs_router
from fone.api_sessions import build_sessions_router
from fone.attachments import AttachmentStore
from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry
from fone.worker import SessionWorker

# ── Dane testowe ──────────────────────────────────────────────────────────

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF" + b"\x24\x00\x00\x00" + b"WEBP" + b"VP8 " + b"\x00" * 64
SVG = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
EXE = b"MZ\x90\x00" + b"\x00" * 64
_ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")


# ── Helpers ───────────────────────────────────────────────────────────────


def _client(tmp_path: Path, *extra: str, keys: list[str] | None = None) -> TestClient:
    """Zbuduj aplikację testową (sesje + upload + joby) na fake `one`."""
    registry = SessionRegistry(tmp_path)
    store = AttachmentStore(tmp_path)
    fake = Path(__file__).with_name("fake_one.py")

    def factory(info):
        return SessionWorker(
            info.session_id,
            info.cwd,
            tmp_path / "one-home",
            rpc_command=[sys.executable, str(fake), "--scenario", "happy", *extra],
        )

    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
        worker_factory=factory,
    )

    @asynccontextmanager
    async def lifespan(app):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    app.include_router(build_attachments_router(store, registry))
    app.include_router(build_jobs_router(manager, attachment_resolver=store.resolve))
    if keys is not None:
        install_auth(app, keys_provider=lambda: keys)
    return TestClient(app)


def _upload(client: TestClient, session_id: str, files: list[tuple]) -> object:
    return client.post(f"/v1/sessions/{session_id}/attachments", files=files)


def _file(name: str, data: bytes, mime: str = "image/png") -> tuple:
    return ("files[]", (name, data, mime))


def _wait(client: TestClient, job_id: str) -> dict:
    for _ in range(150):
        data = client.get(f"/v1/jobs/{job_id}").json()
        if data["status"] not in ("queued", "running"):
            return data
        time.sleep(0.02)
    raise AssertionError("job did not finish")


# ── Upload: happy path ────────────────────────────────────────────────────


def test_upload_png_returns_id_and_path(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file("a.png", PNG)])
        assert response.status_code == 201, response.text

        body = response.json()
        assert len(body["attachment_ids"]) == 1
        attachment_id = body["attachment_ids"][0]
        assert _ATTACHMENT_ID_RE.match(attachment_id)

        path = Path(body["paths"][0])
        assert path.is_file()
        assert path.read_bytes() == PNG
        assert path.suffix == ".png"
        assert path.parent == (tmp_path / "uploads" / sid).resolve()


def test_upload_jpeg_and_webp(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(
            client,
            sid,
            [_file("a.jpg", JPEG, "image/jpeg"), _file("b.webp", WEBP, "image/webp")],
        )
        assert response.status_code == 201, response.text

        body = response.json()
        assert len(body["attachment_ids"]) == 2
        paths = [Path(item) for item in body["paths"]]
        assert [p.suffix for p in paths] == [".jpg", ".webp"]
        assert all(p.is_file() for p in paths)


def test_upload_four_files_is_allowed(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file(f"{i}.png", PNG) for i in range(4)])
        assert response.status_code == 201, response.text
        assert len(response.json()["attachment_ids"]) == 4


# ── Upload: walidacja typu i rozmiaru ─────────────────────────────────────


def test_exe_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        # Spoofowany Content-Type nie może oszukać walidacji magic bytes.
        response = _upload(client, sid, [_file("evil.exe", EXE, "image/png")])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert not (tmp_path / "uploads" / sid).exists()


def test_svg_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file("evil.svg", SVG, "image/svg+xml")])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert not (tmp_path / "uploads" / sid).exists()


def test_oversized_file_is_rejected(tmp_path: Path) -> None:
    oversized = b"\x89PNG\r\n\x1a\n" + b"\x00" * (10 * 1024 * 1024)
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file("big.png", oversized)])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert not (tmp_path / "uploads" / sid).exists()


def test_more_than_four_files_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file(f"{i}.png", PNG) for i in range(5)])
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert not (tmp_path / "uploads" / sid).exists()


def test_empty_upload_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = client.post(f"/v1/sessions/{sid}/attachments", files=[])
        assert response.status_code == 422


# ── Upload: bezpieczeństwo ścieżek ────────────────────────────────────────


def test_path_traversal_filename_is_neutralized(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = _upload(client, sid, [_file("../../evil.png", PNG)])
        assert response.status_code == 201, response.text

        path = Path(response.json()["paths"][0]).resolve()
        assert path.parent == (tmp_path / "uploads" / sid).resolve()
        assert _ATTACHMENT_ID_RE.match(path.stem)
        assert not (tmp_path.parent / "evil.png").exists()
        assert not (tmp_path / "evil.png").exists()


# ── Upload: sesja i auth ──────────────────────────────────────────────────


def test_unknown_session_returns_404(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        response = _upload(client, "a" * 32, [_file("a.png", PNG)])
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"


def test_upload_requires_auth(tmp_path: Path) -> None:
    headers = {"Authorization": "Bearer k1"}
    with _client(tmp_path, keys=["k1"]) as client:
        sid = client.post("/v1/sessions", headers=headers).json()["session_id"]
        assert _upload(client, sid, [_file("a.png", PNG)]).status_code == 401
        response = client.post(
            f"/v1/sessions/{sid}/attachments",
            files=[_file("a.png", PNG)],
            headers=headers,
        )
        assert response.status_code == 201


# ── Prompt: mapowanie ID→ścieżka ──────────────────────────────────────────


def test_prompt_receives_existing_attachment_path(tmp_path: Path) -> None:
    record = tmp_path / "recorded-attachments.json"
    with _client(tmp_path, "--record-attachments", str(record)) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        upload = _upload(client, sid, [_file("a.png", PNG)])
        attachment_id = upload.json()["attachment_ids"][0]
        uploaded_path = upload.json()["paths"][0]

        response = client.post(
            f"/v1/sessions/{sid}/prompts",
            json={"message": "co widzisz?", "attachments": [attachment_id]},
        )
        assert response.status_code == 202, response.text

        result = _wait(client, response.json()["job_id"])
        assert result["status"] == "succeeded"

        recorded = json.loads(record.read_text(encoding="utf-8"))
        assert recorded == [uploaded_path]
        assert Path(recorded[0]).is_file()
        assert Path(recorded[0]).read_bytes() == PNG


def test_unknown_attachment_id_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid = client.post("/v1/sessions").json()["session_id"]
        response = client.post(
            f"/v1/sessions/{sid}/prompts",
            json={"message": "x", "attachments": ["deadbeef" * 4]},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        # Job nie może powstać przed rozstrzygnięciem załączników.
        assert client.get("/v1/jobs").json()["jobs"] == []


def test_foreign_attachment_id_is_rejected(tmp_path: Path) -> None:
    with _client(tmp_path) as client:
        sid_a = client.post("/v1/sessions").json()["session_id"]
        sid_b = client.post("/v1/sessions").json()["session_id"]
        upload = _upload(client, sid_a, [_file("a.png", PNG)])
        attachment_id = upload.json()["attachment_ids"][0]

        response = client.post(
            f"/v1/sessions/{sid_b}/prompts",
            json={"message": "x", "attachments": [attachment_id]},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation"
        assert client.get("/v1/jobs").json()["jobs"] == []
