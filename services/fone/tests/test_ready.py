"""Testy liveness/readiness: /health, /ready i checki zależności."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import fone
import fone.main as main_module
from fone.errors import CODE_WORKER_UNAVAILABLE
from fone.jobs import InMemoryJobStore, Job, JobManager, JobStatus
from fone.sessions import SessionRegistry
from fone.store import SQLiteStore
from fone.worker import WorkerState


def _fake_bridge(running: bool = True) -> SimpleNamespace:
    """Minimalny zamiennik RpcBridgeManager dla checku procesu."""
    return SimpleNamespace(bridge=SimpleNamespace(_running=running))


def _fake_model(reachable: bool | None) -> dict[str, object]:
    """Minimalny wynik ``JobManager.model_health()``."""
    return {
        "reachable": reachable,
        "last_success_at": None,
        "last_failure_at": None,
    }


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Klient głównej aplikacji bez uruchamiania lifespan."""
    monkeypatch.delenv("FONE_API_KEYS", raising=False)
    return TestClient(main_module.app, raise_server_exceptions=False)


def test_health_is_liveness_and_public(client: TestClient) -> None:
    """/health odpowiada 200 i nie zależy od procesu `one`."""
    response = client.get("/health")
    assert response.status_code == 200
    # Wersja jest single-source (`fone/__init__.py`) — bez literalnego pinu.
    assert response.json() == {"status": "ok", "version": fone.__version__}

    head = client.head("/health")
    assert head.status_code == 200


def test_ready_ok_when_db_and_process_pool_are_healthy(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/ready 200, gdy baza i proces `one` działają (model: brak dowodów)."""
    monkeypatch.setattr(main_module.store, "ping", lambda: None)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(True))
    monkeypatch.setattr(
        main_module.job_manager, "model_health", lambda: _fake_model(None)
    )

    response = client.get("/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["checks"] == {"db": True, "process_pool": True}
    assert body["reasons"] == []


def test_ready_503_when_db_is_broken(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Niezapisywalna baza → 503 z ``checks.db=false`` i powodem."""
    def broken_ping() -> None:
        raise RuntimeError("attempt to write a readonly database")

    monkeypatch.setattr(main_module.store, "ping", broken_ping)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(True))
    monkeypatch.setattr(
        main_module.job_manager, "model_health", lambda: _fake_model(None)
    )

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["db"] is False
    assert body["checks"]["process_pool"] is True
    assert any("readonly" in reason for reason in body["reasons"])
    # Liveness pozostaje zielony — administracja działa bez bazy.
    assert client.get("/health").status_code == 200


def test_ready_503_when_model_is_unreachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ostatni job z błędem upstream → 503, ale /health nadal 200."""
    monkeypatch.setattr(main_module.store, "ping", lambda: None)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(True))
    monkeypatch.setattr(
        main_module.job_manager, "model_health", lambda: _fake_model(False)
    )

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["checks"]["model_reachable"] is False
    assert any("model_reachable" in reason for reason in body["reasons"])
    assert client.get("/health").status_code == 200


def test_ready_requires_auth_when_keys_are_configured(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/ready jest chroniony, gdy FONE_API_KEYS jest ustawione."""
    monkeypatch.setenv("FONE_API_KEYS", "secret-key")
    monkeypatch.setattr(main_module.store, "ping", lambda: None)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(True))
    monkeypatch.setattr(
        main_module.job_manager, "model_health", lambda: _fake_model(None)
    )

    unauthorized = client.get("/ready")
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["code"] == "unauthorized"

    authorized = client.get(
        "/ready", headers={"Authorization": "Bearer secret-key"}
    )
    assert authorized.status_code == 200


def test_sqlite_store_ping_roundtrip(tmp_path: Path) -> None:
    """``ping()`` przechodzi na sprawnej bazie i nie zostawia transakcji."""
    store = SQLiteStore(tmp_path)
    store.migrate()
    store.ping()
    assert store.schema_version() == 4


def test_model_health_tracks_last_outcome(tmp_path: Path) -> None:
    """model_health: brak dowodów → None, sukces → True, upstream → False."""
    registry = SessionRegistry(tmp_path)
    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
    )
    assert manager.model_health()["reachable"] is None

    job = Job(session_id="s1", message="hello")
    job.status = JobStatus.SUCCEEDED
    manager._record_model_outcome(job)
    assert manager.model_health()["reachable"] is True

    job.status, job.error_code = JobStatus.FAILED, "upstream_error"
    manager._record_model_outcome(job)
    assert manager.model_health()["reachable"] is False

    job.status, job.error_code = JobStatus.SUCCEEDED, None
    manager._record_model_outcome(job)
    assert manager.model_health()["reachable"] is True


def test_worker_unavailable_does_not_poison_model_health(tmp_path: Path) -> None:
    """`worker_unavailable` to awaria agenta, nie providera (issue #58).

    Bez tej reguły zepsuty plik sesji łże `model_reachable: false`, czyli
    wygląda jak awaria modelu.
    """
    registry = SessionRegistry(tmp_path)
    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
    )

    job = Job(session_id="s1", message="hello")
    job.status, job.error_code = JobStatus.FAILED, CODE_WORKER_UNAVAILABLE
    manager._record_model_outcome(job)

    assert manager.model_health()["reachable"] is None

    # Po sukcesie: martwy worker nadal nie cofa wyniku do False.
    job.status, job.error_code = JobStatus.SUCCEEDED, None
    manager._record_model_outcome(job)
    assert manager.model_health()["reachable"] is True


def test_ready_reports_dead_session_workers(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """DEAD worker w pulpie → 503 z `checks.dead_workers=false`, bez `model_reachable`.

    Poprawka podmienia martwego workera przy następnym jobie, ale stan jest
    meldowany: operator widzi awarię bez czytania logów.
    """
    monkeypatch.setattr(main_module.store, "ping", lambda: None)
    monkeypatch.setattr(main_module, "_get_bridge", lambda: _fake_bridge(True))
    monkeypatch.setattr(
        main_module.job_manager, "model_health", lambda: _fake_model(None)
    )
    monkeypatch.setattr(main_module.job_manager, "dead_worker_count", lambda: 2)

    response = client.get("/ready")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["ready"] is False
    assert body["checks"]["db"] is True
    assert body["checks"]["process_pool"] is True
    assert body["checks"]["dead_workers"] is False
    assert "model_reachable" not in body["checks"]
    assert any("dead_workers" in reason and "2" in reason for reason in body["reasons"]), body
    # Liveness bez zmian.
    assert client.get("/health").status_code == 200


def test_dead_worker_count_reads_the_worker_pool(tmp_path: Path) -> None:
    """`dead_worker_count()` liczy wyłącznie workerów w stanie DEAD."""
    registry = SessionRegistry(tmp_path)
    manager = JobManager(
        registry,
        InMemoryJobStore(),
        one_home_dir=tmp_path / "one-home",
    )
    info = registry.create("sesja")
    manager._workers[info.session_id] = SimpleNamespace(state=WorkerState.DEAD)
    manager._workers["other"] = SimpleNamespace(state=WorkerState.READY)

    assert manager.dead_worker_count() == 1
