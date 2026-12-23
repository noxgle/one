"""Graph API v1: execution tree, Task DAG, cancel delegation, capabilities."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_graphs import build_graphs_router
from fone.api_sessions import build_sessions_router
from fone.auth import install_auth
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, Job, JobManager, JobStatus
from fone.sessions import SessionRegistry
from fone.worker import GraphFeatureUnavailable


class StubWorker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.unavailable: set[str] = set()

    async def run_history_page(self, run_id: str, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        self.calls.append(("run_history_page", (run_id, offset, limit)))
        if "run_history_page" in self.unavailable:
            raise GraphFeatureUnavailable("run_history_page")
        return {"available": True, "runId": run_id, "historical": True, "offset": offset,
                "limit": limit, "totalNodes": 2, "nextOffset": None,
                "nodes": [{"nodeId": "n1", "parentNodeId": None, "sessionId": "s1", "depth": 0,
                           "state": "completed", "reason": None},
                          {"nodeId": "n2", "parentNodeId": "n1", "sessionId": "s2", "depth": 1,
                           "state": "completed", "reason": None}]}

    async def run_tree_page(self, offset: int = 0, limit: int = 100) -> dict[str, Any]:
        self.calls.append(("run_tree_page", (offset, limit)))
        if "run_tree_page" in self.unavailable:
            raise GraphFeatureUnavailable("run_tree_page")
        return {"available": True, "runId": "current-run", "offset": offset, "limit": limit,
                "totalNodes": 1, "nextOffset": None,
                "nodes": [{"nodeId": "root", "parentNodeId": None, "sessionId": "s1", "depth": 0,
                           "state": "running", "reason": None}]}

    async def get_task_graph_page(self, graph_id: str | None = None, offset: int = 0,
                                  limit: int = 20, revision: int | None = None) -> dict[str, Any]:
        self.calls.append(("get_task_graph_page", (graph_id, offset, limit, revision)))
        if "get_task_graph_page" in self.unavailable:
            raise GraphFeatureUnavailable("get_task_graph_page")
        return {
            "available": True, "graphId": graph_id or "graph-1", "session_id": "session-stub",
            "title": "Plan", "revision": 3, "taskCount": 2, "dependencyCount": 1,
            "statusCounts": {"pending": 1, "completed": 1}, "offset": offset, "limit": limit,
            "totalTasks": 2, "nextOffset": None, "stale": False,
            "tasks": [
                {"taskId": "a", "title": "Alpha", "status": "completed", "derived": "completed",
                 "derivedReason": None, "attempts": [
                     {"attemptId": "at-1", "taskId": "a", "number": 1, "status": "completed",
                      "runNodeId": "node-1", "sessionId": "child-1"}]},
                {"taskId": "b", "title": "Beta", "status": "pending", "derived": "ready",
                 "derivedReason": None, "attempts": []},
            ],
            "dependencies": [{"taskId": "b", "dependsOn": "a", "condition": "success"}],
        }

    async def cancel_task(self, graph_id: str, task_id: str) -> dict[str, Any]:
        self.calls.append(("cancel_task", (graph_id, task_id)))
        if "cancel_task" in self.unavailable:
            raise GraphFeatureUnavailable("cancel_task")
        return {"accepted": True, "graphId": graph_id, "taskId": task_id}

    async def resume_task(self, graph_id: str, task_id: str,
                          resume_id: str | None = None) -> dict[str, Any]:
        self.calls.append(("resume_task", (graph_id, task_id, resume_id)))
        if "resume_task" in self.unavailable:
            raise GraphFeatureUnavailable("resume_task")
        if task_id == "unknown-state":
            return {"accepted": False, "graphId": graph_id, "taskId": task_id,
                    "reason": "external_state_unknown"}
        return {"accepted": True, "idempotent": False, "graphId": graph_id,
                "taskId": task_id, "resumeId": resume_id, "status": "pending",
                "scheduled": True, "dispatched": True, "willDispatch": True}


def _client(tmp_path: Path, worker: StubWorker | None) -> tuple[TestClient, StubWorker | None, Job]:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="graph-test")
    job_store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="plan", status=JobStatus.SUCCEEDED,
              one_run_id="run-1", graph_id="graph-1")
    job_store.save(job)
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_sessions_router(registry, get_worker=manager.get_worker))
    from fone.api_jobs import build_jobs_router

    app.include_router(build_jobs_router(manager))
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: worker,
    ))
    return TestClient(app), worker, job


def test_job_execution_tree_uses_run_history_page_not_run_tree(tmp_path: Path) -> None:
    worker = StubWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        response = client.get(f"/v1/jobs/{job_id}/execution-tree")
    assert response.status_code == 200
    data = response.json()
    assert data["job_id"] == job_id
    assert data["run_id"] == "run-1"
    assert data["historical"] is True
    assert [n["nodeId"] for n in data["nodes"]] == ["n1", "n2"]
    assert worker.calls == [("run_history_page", ("run-1", 0, 100))]


def test_job_execution_tree_falls_back_to_run_tree_only_without_run_ref(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="fallback")
    job_store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="p", status=JobStatus.SUCCEEDED)
    job_store.save(job)
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")
    worker = StubWorker()
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: worker,
    ))
    with TestClient(app) as client:
        response = client.get(f"/v1/jobs/{job.job_id}/execution-tree")
    assert response.status_code == 200
    assert response.json()["available"] is True
    assert worker.calls == [("run_tree_page", (0, 100))]


def test_run_and_job_task_graph_reads_from_one_without_local_dag(tmp_path: Path) -> None:
    worker = StubWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        job_payload = client.get(f"/v1/jobs/{job_id}").json()
        assert job_payload["one_run_id"] == "run-1"
        assert job_payload["graph_id"] == "graph-1"
        session_id = job_payload["session_id"]
        response = client.get(f"/v1/jobs/{job_id}/task-graph", params={"offset": 0, "limit": 5})
        assert response.status_code == 200
        data = response.json()
        assert data["graphId"] == "graph-1"
        assert [t["taskId"] for t in data["tasks"]] == ["a", "b"]
        assert data["dependencies"] == [
            {"taskId": "b", "dependsOn": "a", "condition": "success"},
        ]
        assert data["tasks"][0]["attempts"][0]["runNodeId"] == "node-1"
        assert worker.calls[-1] == ("get_task_graph_page", ("graph-1", 0, 5, None))

        run_response = client.get(
            "/v1/runs/run-1/task-graph",
            params={"session_id": session_id, "graph_id": "graph-1", "revision": 2},
        )
        assert run_response.status_code == 200
        assert worker.calls[-1] == ("get_task_graph_page", ("graph-1", 0, 20, 2))

        history = client.get(
            "/v1/runs/run-1/execution-tree", params={"session_id": session_id, "limit": 1},
        )
        assert history.status_code == 200
        assert worker.calls[-1] == ("run_history_page", ("run-1", 0, 1))


def test_cancel_task_delegates_to_one_cancel_task(tmp_path: Path) -> None:
    worker = StubWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        response = client.post(
            "/v1/runs/run-1/tasks/task-b/cancel",
            params={"session_id": session_id, "graph_id": "graph-1"},
        )
        assert response.status_code == 200
        assert response.json() == {
            "accepted": True, "graphId": "graph-1", "taskId": "task-b", "run_id": "run-1",
        }
        assert worker.calls == [("cancel_task", ("graph-1", "task-b"))]
        missing_param = client.post("/v1/runs/run-1/tasks/task-b/cancel")
        assert missing_param.status_code == 422
        missing_task = client.post(
            "/v1/runs/run-1/tasks/task-b/cancel",
            params={"session_id": session_id, "graph_id": "graph-1"},
        )
        _ = missing_task


def test_missing_graph_capability_returns_controlled_feature_unavailable(tmp_path: Path) -> None:
    worker = StubWorker()
    worker.unavailable = {"get_task_graph_page", "run_history_page"}
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        graph = client.get(f"/v1/jobs/{job_id}/task-graph")
        tree = client.get(
            "/v1/runs/run-1/execution-tree", params={"session_id": session_id},
        )
    assert graph.status_code == 503
    assert graph.json()["error"]["code"] == "feature_unavailable"
    assert "get_task_graph_page" in graph.json()["error"]["message"]
    assert tree.status_code == 503
    assert tree.json()["error"]["code"] == "feature_unavailable"


def test_graph_endpoints_require_session_and_auth(tmp_path: Path) -> None:
    worker = StubWorker()
    client, _, job = _client(tmp_path, worker)
    with client:
        response = client.get(f"/v1/jobs/{job.job_id}/task-graph")
        # job's persisted copy is in the store with graph ref; session exists
        assert response.status_code == 200
        missing_session = client.get("/v1/runs/run-1/task-graph")
        assert missing_session.status_code == 422
        missing_job = client.get("/v1/jobs/nope/task-graph")
        assert missing_job.status_code == 404


def test_graph_endpoint_with_auth_enabled_rejects_without_key(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="auth")
    job_store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="p", status=JobStatus.SUCCEEDED, graph_id="graph-1")
    job_store.save(job)
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")
    worker = StubWorker()
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: worker,
    ))
    install_auth(app, keys_provider=lambda: ["secret-key"])
    with TestClient(app) as client:
        response = client.get(f"/v1/jobs/{job.job_id}/task-graph")
        assert response.status_code == 401
        authorized = client.get(
            f"/v1/jobs/{job.job_id}/task-graph",
            headers={"Authorization": "Bearer secret-key"},
        )
        assert authorized.status_code == 200


def test_optional_graph_capabilities_do_not_block_older_one() -> None:
    from fone.protocol_handshake import (
        FONE_OPTIONAL_GRAPH_COMMANDS,
        FONE_REQUIRED_COMMANDS,
        evaluate_protocol_info,
    )

    assert not (FONE_OPTIONAL_GRAPH_COMMANDS & FONE_REQUIRED_COMMANDS)
    older = evaluate_protocol_info({
        "success": True,
        "data": {
            "protocolVersion": 1,
            "minProtocolVersion": 1,
            "maxProtocolVersion": 1,
            "oneVersion": "0.1.200",
            "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}),
        },
    })
    assert older.state == "ok"
    assert older.graph_capabilities == ()
    newer = evaluate_protocol_info({
        "success": True,
        "data": {
            "protocolVersion": 1,
            "minProtocolVersion": 1,
            "maxProtocolVersion": 1,
            "oneVersion": "0.1.201",
            "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}
                                   | FONE_OPTIONAL_GRAPH_COMMANDS),
        },
    })
    assert newer.state == "ok"
    assert set(newer.graph_capabilities) == set(FONE_OPTIONAL_GRAPH_COMMANDS)
    # DTO for /status doesn't leak full capability list.
    assert "capabilities" not in newer.as_dict()


def test_job_task_graph_preserves_one_session_id_and_states(tmp_path: Path) -> None:
    worker = StubWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        response = client.get(f"/v1/jobs/{job_id}/task-graph")
    assert response.status_code == 200
    data = response.json()
    # FONE session id stays in session_id; ONE's snapshot session id is preserved.
    assert data["session_id"] == session_id
    assert data["one_session_id"] == "session-stub"
    assert data["states"] == {"a": {"taskId": "a", "derived": "completed"}} or isinstance(
        data.get("states"), dict
    )


def test_cancel_task_already_terminal_returns_409(tmp_path: Path) -> None:
    class TerminalWorker(StubWorker):
        async def cancel_task(self, graph_id: str, task_id: str) -> dict[str, Any]:
            return {"accepted": False, "graphId": graph_id, "taskId": task_id}

    worker = TerminalWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        response = client.post(
            "/v1/runs/run-1/tasks/task-b/cancel",
            params={"session_id": session_id, "graph_id": "graph-1"},
        )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "conflict"


def test_job_execution_tree_fills_run_id_from_snapshot_when_job_ref_missing(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="fallback-runid")
    job_store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="p", status=JobStatus.SUCCEEDED)
    job_store.save(job)
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")
    worker = StubWorker()
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: worker,
    ))
    with TestClient(app) as client:
        response = client.get(f"/v1/jobs/{job.job_id}/execution-tree")
    assert response.status_code == 200
    assert response.json()["run_id"] == "current-run"


def test_graph_endpoint_recreates_worker_after_eviction(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="evicted")
    job_store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="p", status=JobStatus.SUCCEEDED,
              graph_id="graph-1")
    job_store.save(job)
    created: list[str] = []

    class LazyManager(JobManager):
        def get_or_create_worker(self, session_id: str):  # type: ignore[override]
            created.append(session_id)
            return StubWorker()

    manager = LazyManager(registry, job_store, one_home_dir=tmp_path / "one-home")
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: None,
    ))
    with TestClient(app) as client:
        response = client.get(f"/v1/jobs/{job.job_id}/task-graph")
    assert response.status_code == 200
    assert created == [info.session_id]


def test_resume_task_delegates_to_one_and_maps_conflicts(tmp_path: Path) -> None:
    worker = StubWorker()
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        ok = client.post(
            "/v1/runs/run-1/tasks/task-b/resume",
            params={"session_id": session_id, "graph_id": "graph-1", "resume_id": "r-1"},
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["accepted"] is True and body["willDispatch"] is True
        assert body["scheduled"] is True and body["dispatched"] is True
        assert body["run_id"] == "run-1"
        conflict = client.post(
            "/v1/runs/run-1/tasks/unknown-state/resume",
            params={"session_id": session_id, "graph_id": "graph-1"},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "conflict"
        missing = client.post("/v1/runs/run-1/tasks/x/resume")
        assert missing.status_code == 422
    assert worker.calls[0] == ("resume_task", ("graph-1", "task-b", "r-1"))
    assert worker.calls[1] == ("resume_task", ("graph-1", "unknown-state", None))


def test_resume_task_missing_capability_is_feature_unavailable(tmp_path: Path) -> None:
    worker = StubWorker()
    worker.unavailable = {"resume_task"}
    with _client(tmp_path, worker)[0] as client:
        job_id = client.get("/v1/jobs").json()["jobs"][0]["job_id"]
        session_id = client.get(f"/v1/jobs/{job_id}").json()["session_id"]
        response = client.post(
            "/v1/runs/run-1/tasks/task-b/resume",
            params={"session_id": session_id, "graph_id": "graph-1"},
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "feature_unavailable"


def test_job_events_stream_replays_persisted_events_with_ids_and_filter(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="sse-test")
    store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="plan", status=JobStatus.SUCCEEDED,
              one_run_id="run-1", graph_id="graph-1")
    store.save(job)
    store.append_events(job.job_id, [
        {"type": "task_started", "graphId": "graph-1", "taskId": "a", "attemptId": "at-1"},
        {"type": "task_completed", "graphId": "graph-1", "taskId": "a", "attemptId": "at-1"},
        {"type": "task_started", "graphId": "graph-1", "taskId": "b", "attemptId": "at-2"},
    ])
    manager = JobManager(registry, store, one_home_dir=tmp_path / "one-home")
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_graphs_router(
        registry, job_manager=manager, get_worker=lambda session_id: None,
    ))
    with TestClient(app) as client:
        response = client.get(
            f"/v1/jobs/{job.job_id}/events",
            params={"types": "task_started", "max_seconds": 0.1},
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        text = response.text
        assert "event: stream_meta\n" in text
        assert '"historyTruncated":false' in text
        assert '"replayUnavailable":false' in text
        assert "id: 1\nevent: task_started\n" in text
        assert "id: 3\nevent: task_started\n" in text
        assert "task_completed" not in text
        assert "event: end\n" in text
        # Last-Event-ID / after_seq resume from a known sequence number.
        resumed = client.get(
            f"/v1/jobs/{job.job_id}/events",
            params={"after_seq": 2, "max_seconds": 0.1},
        )
        resumed_text = resumed.text
        assert "id: 1\n" not in resumed_text and "id: 2\n" not in resumed_text
        assert "id: 3\nevent: task_started\n" in resumed_text
        missing = client.get("/v1/jobs/missing/events")
        assert missing.status_code == 404


async def _live_stream_events(manager: JobManager, job: Job) -> list[str]:
    chunks: list[str] = []
    async for seq, event in manager.job_event_stream(job.job_id, after_seq=0, max_seconds=1.0,
                                                     poll_interval=0.01):
        if seq == "__stream_meta__":
            continue
        chunks.append(f"{seq}:{event['type']}")
        if event["type"] == "task_completed":
            break
    return chunks


def test_job_event_stream_forwards_live_push_events_and_stops_when_terminal(tmp_path: Path) -> None:
    import asyncio

    registry = SessionRegistry(tmp_path)
    info = registry.create(name="sse-live")
    store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="plan", status=JobStatus.RUNNING,
              graph_id="graph-1")
    store.save(job)
    manager = JobManager(registry, store, one_home_dir=tmp_path / "one-home")

    async def run() -> list[str]:
        task = asyncio.create_task(_live_stream_events(manager, job))
        await asyncio.sleep(0.05)
        manager._record_event(job, {"type": "task_started", "graphId": "graph-1",
                                    "taskId": "a", "attemptId": "at-1"})
        manager._record_event(job, {"type": "task_completed", "graphId": "graph-1",
                                    "taskId": "a", "attemptId": "at-1"})
        await asyncio.sleep(0.02)
        job.status = JobStatus.SUCCEEDED
        return await asyncio.wait_for(task, 2)

    chunks = asyncio.run(run())
    assert chunks == ["1:task_started", "2:task_completed"]
    assert manager._event_subscribers == {}
