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
    assert store.schema_version() == 1
    graph = TaskGraph(
        "g1", "s1", title="Plan", revision=4,
        tasks=(TaskNode("a", "A", description="alpha", status=TaskStatus.RUNNING), TaskNode("b", "B")),
        dependencies=(TaskDependency("b", "a"),),
        attempts=(TaskAttempt("at1", "a", 1, status=TaskStatus.RUNNING, run_node_id="n1",
                              session_id="child-1",
                              artifacts=(ArtifactRef("file", "reports/out.txt", label="out"),)),),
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


def test_recovery_chain_is_finished_with_derived_blocked_by_failure(tmp_path: Path) -> None:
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
    assert states["b"]["derived"] == "blocked_by_failure"
    assert states["c"]["derived"] == "blocked_by_failure"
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
