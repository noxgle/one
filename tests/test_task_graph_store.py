"""Tests: durable TaskGraphStore sidecar, session integration and restart recovery."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from one.core.session_manager import SessionManager
from one.core.task_graph import (
    ArtifactRef,
    TaskAttempt,
    TaskDependency,
    TaskGraph,
    TaskNode,
    TaskStatus,
    build_graph,
)
from one.core.task_graph_store import TaskGraphStore, TaskGraphStoreError


def _graph(revision: int = 1) -> TaskGraph:
    graph = build_graph("session-1", [
        {"id": "a", "title": "Alpha", "description": "Do the alpha work"},
        {"id": "b", "title": "Beta", "dependsOn": ["a"], "priority": 2},
    ], title="Plan")
    return TaskGraph.from_dict({**graph.to_dict(), "revision": revision})


def test_schema_version_and_round_trip(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    assert store.schema_version() == 12
    graph = TaskGraph(
        "g1", "s1", title="Plan", revision=4,
        tasks=(TaskNode("a", "A", description="alpha", status=TaskStatus.RUNNING), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.RUNNING, run_node_id="n1",
                              session_id="child-1",
                              artifacts=(ArtifactRef("file", "reports/out.txt", label="out",
                                                     task_id="a", attempt_id="at1"),)),),
    )
    store.save_graph(graph)
    loaded = store.load_graph()
    assert loaded is not None
    assert loaded.to_dict() == graph.to_dict()
    assert store.load_graph("missing") is None
    assert store.load_graph("g1").attempt("at1").artifacts[0].label == "out"


def test_save_replaces_stale_rows_atomically(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    first = _graph()
    store.save_graph(first)
    second = TaskGraph.from_dict({**first.to_dict(), "revision": 2,
                                  "tasks": [first.tasks[0].to_dict()],
                                  "dependencies": []})
    store.save_graph(second)
    loaded = store.load_graph()
    assert loaded is not None and len(loaded.tasks) == 1 and not loaded.dependencies
    # A failed transaction leaves the previous snapshot intact.
    broken = TaskGraph.from_dict({**second.to_dict(), "revision": 3})
    object.__setattr__(broken, "tasks", broken.tasks + (TaskNode("c", "C"),))
    broken.dependencies = (TaskDependency("c", "a"), TaskDependency("c", "inside"),)
    with pytest.raises(ValueError):
        store.save_graph(broken)
    assert store.load_graph().revision == 2


def test_list_graphs_and_redaction(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    graph = build_graph("s1", [{"id": "a", "title": "Use sk-" + "A" * 30,
                                "description": "Bearer supersecrettoken"}])
    store.save_graph(graph)
    listed = store.list_graphs()
    assert listed[0]["graphId"] == graph.graph_id
    assert listed[0]["statusCounts"] == {"pending": 1}
    data = store.path.read_bytes()
    assert b"supersecrettoken" not in data
    assert b"sk-AAAA" not in data


def test_symlink_permissions_and_invalid_path_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.tasks"
    real.write_text("x")
    link = tmp_path / "link.tasks"
    link.symlink_to(real)
    with pytest.raises(TaskGraphStoreError, match="symlink"):
        TaskGraphStore(link)
    store = TaskGraphStore(tmp_path / "private.tasks")
    assert store.path.stat().st_mode & 0o077 == 0
    os.chmod(store.path, 0o644)
    with pytest.raises(TaskGraphStoreError, match="group/world"):
        TaskGraphStore(store.path)
    with pytest.raises(TaskGraphStoreError):
        TaskGraphStore(tmp_path / "d" / "..")


def test_store_delete_removes_sidecar_and_companions(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    store.save_graph(_graph())
    store.delete()
    assert not store.path.exists()
    assert not Path(str(store.path) + "-wal").exists()


def test_restart_recovery_marks_running_interrupted_never_completed(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl.tasks"
    store = TaskGraphStore(path)
    graph = TaskGraph(
        "g1", "s1", revision=1,
        tasks=(TaskNode("a", "A", status=TaskStatus.RUNNING), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.RUNNING, run_node_id="n1"),),
    )
    store.save_graph(graph)
    reopened = TaskGraphStore(path)
    recovered = reopened.recover_interrupted()
    assert recovered is not None
    assert recovered.revision == 2
    assert recovered.task("a").status is TaskStatus.INTERRUPTED
    assert recovered.attempt("at1").status is TaskStatus.INTERRUPTED
    assert recovered.attempt("at1").external_state == "unknown"
    assert recovered.task("a").status is not TaskStatus.COMPLETED
    assert recovered.task("b").status is TaskStatus.PENDING
    # Idempotent second recovery.
    assert reopened.recover_interrupted().revision == 2


def test_session_manager_sidecar_lifecycle_and_non_discovery(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    manager = SessionManager.create(str(tmp_path), str(sessions))
    manager.append_message({"role": "user", "content": "hello"})
    manager.ensure_run_session()
    assert manager.session_file
    assert manager.task_graph_store(create=False) is None
    assert manager.task_graph_path == Path(manager.session_file + ".tasks")
    store = manager.task_graph_store()
    assert store is not None
    store.save_graph(_graph())
    assert manager.task_graph_path.name.endswith(".jsonl.tasks")
    # Session listing discovers only .jsonl transcripts, never the sidecar.
    assert len(SessionManager.list(str(tmp_path), str(sessions))) == 1
    # Reopening the session exposes recovery.
    reopened = SessionManager.open(manager.session_file, str(sessions))
    recovered = reopened.task_graph_store().recover_interrupted()
    assert recovered is not None and recovered.revision == 1
    SessionManager.delete(manager.session_file, str(sessions))
    assert not Path(manager.session_file).exists()
    assert not Path(manager.session_file + ".tasks").exists()


def test_session_delete_rejects_symlinked_task_sidecar(tmp_path: Path) -> None:
    sessions = tmp_path / "sessions"
    manager = SessionManager.create(str(tmp_path), str(sessions))
    manager.append_message({"role": "user", "content": "hello"})
    assert manager.session_file
    tasks = Path(manager.session_file + ".tasks")
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    tasks.symlink_to(outside)
    with pytest.raises(ValueError, match="task graph sidecar"):
        SessionManager.delete(manager.session_file, str(sessions))
    assert outside.exists()
    tasks.unlink()


def test_database_is_sqlite_and_schema_has_no_prompt_columns(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.tasks")
    store.save_graph(_graph())
    conn = sqlite3.connect(store.path)
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"graph_runs", "tasks", "dependencies", "attempts", "artifacts"} <= tables
    assert "prompt" not in " ".join(tables)


def test_recovery_chain_is_finished_with_derived_blocked_by_interrupted(tmp_path: Path) -> None:
    """M7: recovered failure chain is treated as finished, not as a deadlock."""
    from one.core.task_graph_scheduler import GraphScheduler
    from one.core.task_graph_validator import derived_states

    path = tmp_path / "s.jsonl.tasks"
    store = TaskGraphStore(path)
    store.save_graph(TaskGraph(
        "g1", "s1", revision=1,
        tasks=(TaskNode("a", "A", status=TaskStatus.RUNNING), TaskNode("b", "B"),
               TaskNode("c", "C")),
        dependencies=(TaskDependency("b", "a"), TaskDependency("c", "b")),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.RUNNING),),
    ))
    recovered = TaskGraphStore(path).recover_interrupted("g1")
    assert recovered is not None
    states = derived_states(recovered)
    assert states["b"]["derived"] == "blocked_by_interrupted"
    assert states["c"]["derived"] == "blocked_by_interrupted"
    assert GraphScheduler().is_finished(recovered) is True


def test_recover_all_interrupted_covers_every_graph(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    first = build_graph("s1", [{"id": "a", "title": "A"}], graph_id="g1")
    first = TaskGraph.from_dict({
        **first.to_dict(),
        "tasks": [{"taskId": "a", "title": "A", "status": "running"}],
    })
    second = build_graph("s1", [{"id": "b", "title": "B"}], graph_id="g2")
    second = TaskGraph.from_dict({
        **second.to_dict(),
        "tasks": [{"taskId": "b", "title": "B", "status": "running"}],
    })
    store.save_graph(first)
    store.save_graph(second)
    recovered = store.recover_all_interrupted()
    assert {graph.graph_id for graph in recovered} == {"g1", "g2"}
    assert all(graph.tasks[0].status is TaskStatus.INTERRUPTED for graph in recovered)


def test_phase9_migration_adds_backoff_columns_and_resume_ledger(tmp_path: Path) -> None:
    """T028/T029: schema v2 is additive and keeps v1 rows readable."""
    import sqlite3 as _sqlite3

    path = tmp_path / "s.jsonl.tasks"
    # Simulate a v1 sidecar with an existing graph.
    conn = _sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)")
        conn.execute("CREATE TABLE graph_runs (graph_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, title TEXT NOT NULL, revision INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        conn.execute("CREATE TABLE tasks (graph_id TEXT NOT NULL, task_id TEXT NOT NULL, title TEXT NOT NULL, description TEXT NOT NULL, status TEXT NOT NULL, priority INTEGER NOT NULL, max_attempts INTEGER NOT NULL, preset TEXT, model TEXT, tools_json TEXT, mcp_servers_json TEXT, timeout_sec INTEGER, created_at REAL NOT NULL, updated_at REAL NOT NULL, result_summary TEXT NOT NULL, error_summary TEXT NOT NULL, external_state TEXT NOT NULL, task_order INTEGER NOT NULL, PRIMARY KEY (graph_id, task_id))")
        conn.execute("CREATE TABLE dependencies (graph_id TEXT NOT NULL, task_id TEXT NOT NULL, depends_on TEXT NOT NULL, condition TEXT NOT NULL, PRIMARY KEY (graph_id, task_id, depends_on))")
        conn.execute("CREATE TABLE attempts (graph_id TEXT NOT NULL, attempt_id TEXT NOT NULL, task_id TEXT NOT NULL, number INTEGER NOT NULL, status TEXT NOT NULL, started_at REAL, ended_at REAL, run_node_id TEXT, session_id TEXT, summary TEXT NOT NULL, error_summary TEXT NOT NULL, error_type TEXT, external_state TEXT NOT NULL, timed_out INTEGER NOT NULL, PRIMARY KEY (graph_id, attempt_id))")
        conn.execute("CREATE TABLE artifacts (graph_id TEXT NOT NULL, attempt_id TEXT NOT NULL, ordinal INTEGER NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL, label TEXT NOT NULL, media_type TEXT NOT NULL, size_bytes INTEGER, PRIMARY KEY (graph_id, attempt_id, ordinal))")
        conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (1, 1.0)")
        conn.execute("INSERT INTO graph_runs(graph_id, session_id, title, revision, created_at, updated_at) VALUES ('g1','s1','Old',1,1.0,1.0)")
        conn.execute("INSERT INTO tasks(graph_id, task_id, title, description, status, priority, max_attempts, created_at, updated_at, result_summary, error_summary, external_state, task_order) VALUES ('g1','a','A','','pending',0,1,1.0,1.0,'','','none',0)")
        conn.commit()
    finally:
        conn.close()
    os.chmod(path, 0o600)
    store = TaskGraphStore(path)
    assert store.schema_version() == 12
    loaded = store.load_graph("g1")
    assert loaded is not None and loaded.task("a").title == "A"
    assert loaded.task("a").retry_backoff_sec == 0 and loaded.task("a").retry_not_before is None
    # Backoff fields round-trip.
    graph = TaskGraph.from_dict({
        **loaded.to_dict(),
        "tasks": [{**loaded.tasks[0].to_dict(), "retryBackoffSec": 30,
                   "retryNotBefore": 1234.5, "maxAttempts": 3, "status": "pending"}],
    })
    store.save_graph(graph)
    again = store.load_graph("g1")
    assert again is not None
    assert again.task("a").retry_backoff_sec == 30
    assert again.task("a").retry_not_before == 1234.5
    # Resume ledger: same key+task is idempotent; a different task is rejected.
    first = store.record_resume("g1", "res-1", "a", "at-1", now=50.0)
    assert first["idempotent"] is False
    duplicate = store.record_resume("g1", "res-1", "a", "at-1", now=60.0)
    assert duplicate["idempotent"] is True and duplicate["requestedAt"] == 50.0
    with pytest.raises(ValueError, match="already bound"):
        store.record_resume("g1", "res-1", "b", "at-2")
    assert store.get_resume("g1", "res-1")["taskId"] == "a"
    assert store.get_resume("g1", "missing") is None


def test_resume_and_save_is_atomic_on_graph_write_failure(tmp_path: Path) -> None:
    """T043 / P9-003: reserve resumeId + snapshot graph in ONE transaction.

    Today record_resume() commits alone, then save_graph() is a second
    transaction: if the graph write fails, a resumeId record survives without
    a resumed graph, and a retry reports idempotent=true for a failed task.
    """
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    graph = _graph()
    store.save_graph(graph)
    stored = store.load_graph(graph.graph_id)
    assert stored is not None
    failed_task = TaskGraph.from_dict({
        **stored.to_dict(),
        "tasks": [{**stored.tasks[0].to_dict(), "status": "failed", "externalState": "known"},
                  stored.tasks[1].to_dict()],
    })
    store.save_graph(failed_task)
    resumed_task = TaskGraph.from_dict({
        **failed_task.to_dict(),
        "revision": failed_task.revision + 1,
        "tasks": [{**failed_task.tasks[0].to_dict(), "status": "pending"}, failed_task.tasks[1].to_dict()],
    })

    original_write = TaskGraphStore._write_graph

    def failing_write(conn, snapshot):  # noqa: ANN001
        raise RuntimeError("disk full")

    TaskGraphStore._write_graph = staticmethod(failing_write)
    try:
        with pytest.raises(RuntimeError, match="disk full"):
            store.resume_and_save("res-1", graph.graph_id, "a", "at-old", resumed_task)
    finally:
        TaskGraphStore._write_graph = staticmethod(original_write)

    # Nothing partially committed: no idempotency key, graph still failed.
    assert store.get_resume(graph.graph_id, "res-1") is None
    still_failed = store.load_graph(graph.graph_id)
    assert still_failed is not None
    assert still_failed.task("a").status is TaskStatus.FAILED

    # Retry with the same key succeeds and moves the graph to pending atomically.
    outcome = store.resume_and_save("res-1", graph.graph_id, "a", "at-old", resumed_task)
    assert outcome["idempotent"] is False
    recorded = store.get_resume(graph.graph_id, "res-1")
    assert recorded is not None and recorded["taskId"] == "a"
    final = store.load_graph(graph.graph_id)
    assert final is not None
    assert final.task("a").status is TaskStatus.PENDING
    assert final.revision == resumed_task.revision

    # Same key for a different task is rejected and changes nothing.
    with pytest.raises(ValueError, match="already bound"):
        store.resume_and_save("res-1", graph.graph_id, "b", "at-old", resumed_task)


def test_store_refuses_stale_revision_snapshot(tmp_path: Path) -> None:
    """T080 / L1: an in-flight executor cannot overwrite a newer replan."""
    from one.core.task_graph_store import TaskGraphStoreError

    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    graph = _graph()
    store.save_graph(graph)
    newer = TaskGraph.from_dict({**graph.to_dict(), "revision": graph.revision + 1})
    store.save_graph(newer)
    stale = TaskGraph.from_dict({**graph.to_dict(), "revision": graph.revision})
    with pytest.raises(TaskGraphStoreError, match="stale revision"):
        store.save_graph(stale)
    kept = store.load_graph(graph.graph_id)
    assert kept is not None and kept.revision == newer.revision
    # resume_and_save applies the same guard.
    with pytest.raises(TaskGraphStoreError, match="stale revision"):
        store.resume_and_save("r-stale", graph.graph_id, "a", "at-old", stale)
    assert store.get_resume(graph.graph_id, "r-stale") is None


def test_artifact_manifest_survives_store_round_trip_and_keeps_old_attempt(tmp_path: Path) -> None:
    from one.core.task_graph import ArtifactRef

    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    first = TaskGraph(
        "g1", "s1", revision=1,
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.COMPLETED, artifacts=(
            ArtifactRef("file", "out/first.txt", size_bytes=5, sha256="b" * 64,
                        mtime=1.0, observed_at=2.0, task_id="a", attempt_id="at1"),
        )),),
    )
    store.save_graph(first)
    second = TaskGraph.from_dict({
        **first.to_dict(), "revision": 2,
        "attempts": [*[a.to_dict() for a in first.attempts],
                     {"attemptId": "at2", "taskId": "a", "number": 2, "status": "completed",
                      "artifacts": [{"kind": "file", "ref": "out/second.txt", "label": "second",
                                     "sha256": "c" * 64, "taskId": "a", "attemptId": "at2"}]}],
    })
    store.save_graph(second)
    loaded = store.load_graph("g1")
    assert loaded is not None
    assert [a.attempt_id for a in loaded.attempts_for("a")] == ["at1", "at2"]
    assert loaded.attempt("at1").artifacts[0].sha256 == "b" * 64
    assert loaded.attempt("at1").artifacts[0].task_id == "a"
    assert loaded.attempt("at2").artifacts[0].sha256 == "c" * 64


def test_attempt_report_round_trip_preserves_status_and_errors(tmp_path: Path) -> None:
    store = TaskGraphStore(tmp_path / "s.jsonl.tasks")
    attempt = TaskAttempt(
        "at1", "a", 1, status=TaskStatus.COMPLETED,
        report={"findings": ["x"], "findingsCount": 5},
    )
    graph = TaskGraph(
        "g1", "s1",
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),),
        dependencies=(),
        attempts=(attempt,),
    )
    store.save_graph(graph)
    loaded = store.load_graph("g1")
    assert loaded is not None
    got = loaded.attempt("at1")
    assert got.report == {"findings": ["x"], "findingsCount": 5}
    assert got.report_status == "invalid"
    assert got.report_errors and "findingsCount=5" in got.report_errors[0]
    assert loaded.to_dict() == graph.to_dict()
