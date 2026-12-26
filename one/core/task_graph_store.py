"""SQLite sidecar ``<session>.jsonl.tasks`` for durable Task DAG state.

The sidecar is the single source of truth for logical graph state in ONE.
Schema versions are tracked in ``schema_version`` and applied atomically.
Every save is one SQLite transaction, so a crash cannot leave a partially
written graph.  Paths are validated against symlinks, the file must be a
private regular file owned by the current user, and all text is bounded and
credential-redacted on write (no prompts, tool output or secrets in tables).
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

from one.core.persistence import ensure_private_dir, ensure_private_file
from one.core.task_graph import (
    ArtifactRef,
    TaskAttempt,
    TaskDependency,
    TaskGraph,
    TaskNode,
    TaskResolution,
    TaskStatus,
)

TASK_GRAPH_SCHEMA_VERSION = 12

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            applied_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS graph_runs (
            graph_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            title TEXT NOT NULL,
            revision INTEGER NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS tasks (
            graph_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            status TEXT NOT NULL,
            priority INTEGER NOT NULL,
            max_attempts INTEGER NOT NULL,
            preset TEXT,
            model TEXT,
            tools_json TEXT,
            mcp_servers_json TEXT,
            timeout_sec INTEGER,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            result_summary TEXT NOT NULL,
            error_summary TEXT NOT NULL,
            external_state TEXT NOT NULL,
            task_order INTEGER NOT NULL,
            PRIMARY KEY (graph_id, task_id)
        )""",
        """CREATE TABLE IF NOT EXISTS dependencies (
            graph_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            depends_on TEXT NOT NULL,
            condition TEXT NOT NULL,
            PRIMARY KEY (graph_id, task_id, depends_on)
        )""",
        """CREATE TABLE IF NOT EXISTS attempts (
            graph_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            number INTEGER NOT NULL,
            status TEXT NOT NULL,
            started_at REAL,
            ended_at REAL,
            run_node_id TEXT,
            session_id TEXT,
            summary TEXT NOT NULL,
            error_summary TEXT NOT NULL,
            error_type TEXT,
            external_state TEXT NOT NULL,
            timed_out INTEGER NOT NULL,
            PRIMARY KEY (graph_id, attempt_id)
        )""",
        """CREATE TABLE IF NOT EXISTS artifacts (
            graph_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            kind TEXT NOT NULL,
            ref TEXT NOT NULL,
            label TEXT NOT NULL,
            media_type TEXT NOT NULL,
            size_bytes INTEGER,
            PRIMARY KEY (graph_id, attempt_id, ordinal)
        )""",
    ),
    # Phase 9 (T028/T029): retry backoff fields on tasks and a resume ledger
    # for explicit, idempotent attempt resumption.  Additive only.
    2: (
        """ALTER TABLE tasks ADD COLUMN retry_backoff_sec INTEGER NOT NULL DEFAULT 0""",
        """ALTER TABLE tasks ADD COLUMN retry_not_before REAL""",
        """CREATE TABLE IF NOT EXISTS resume_requests (
            graph_id TEXT NOT NULL,
            resume_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            requested_at REAL NOT NULL,
            PRIMARY KEY (graph_id, resume_id)
        )""",
    ),
    # Fala 2 (T085): verifiable artifact manifest fields (filesystem-derived).
    3: (
        """ALTER TABLE artifacts ADD COLUMN task_id TEXT""",
        """ALTER TABLE artifacts ADD COLUMN sha256 TEXT""",
        """ALTER TABLE artifacts ADD COLUMN mtime REAL""",
        """ALTER TABLE artifacts ADD COLUMN observed_at REAL""",
        """ALTER TABLE attempts ADD COLUMN report_json TEXT""",
        """ALTER TABLE attempts ADD COLUMN report_errors_json TEXT""",
        """ALTER TABLE attempts ADD COLUMN report_verified INTEGER""",
    ),
    # Fala 2 (T094): runtime retry disposition on each attempt.
    4: (
        """ALTER TABLE attempts ADD COLUMN retry_disposition TEXT""",
    ),
    # T109: durable parent-input requests bound to graph_id/task_id/attempt_id
    # so a DAG node waiting for the parent has a discoverable, auditable record
    # even when the process restarts.
    12: (
        """ALTER TABLE attempts ADD COLUMN retry_after REAL""",
    ),
    11: (
        """ALTER TABLE graph_runs ADD COLUMN base_commit TEXT""",
        """ALTER TABLE graph_runs ADD COLUMN worktree_path TEXT""",
        """ALTER TABLE graph_runs ADD COLUMN worktree_id TEXT""",
        """ALTER TABLE graph_runs ADD COLUMN start_dirty_json TEXT""",
    ),
    10: (
        """ALTER TABLE graph_runs ADD COLUMN max_concurrent INTEGER""",
    ),
    9: (
        """ALTER TABLE attempts ADD COLUMN requested_model TEXT""",
        """ALTER TABLE attempts ADD COLUMN effective_model TEXT""",
        """ALTER TABLE attempts ADD COLUMN model_source TEXT""",
    ),
    8: (
        """ALTER TABLE attempts ADD COLUMN external_effects_json TEXT""",
    ),
    7: (
        """ALTER TABLE graph_runs ADD COLUMN auto_execute INTEGER""",
    ),
    6: (
        """CREATE TABLE IF NOT EXISTS task_resolutions (
            graph_id TEXT NOT NULL,
            resolution_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_id TEXT NOT NULL,
            decision TEXT NOT NULL,
            author TEXT NOT NULL,
            evidence TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (graph_id, resolution_id)
        )""",
    ),
    5: (
        """CREATE TABLE IF NOT EXISTS parent_input_requests (
            graph_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            attempt_id TEXT,
            question TEXT NOT NULL,
            reason TEXT NOT NULL,
            recommendation TEXT NOT NULL,
            status TEXT NOT NULL,
            answer TEXT NOT NULL,
            resolution TEXT NOT NULL,
            created_at REAL NOT NULL,
            resolved_at REAL,
            PRIMARY KEY (graph_id, request_id)
        )""",
    ),
}


class TaskGraphStoreError(Exception):
    """The task graph sidecar is unsafe, unreadable or invalid."""


class TaskGraphStore:
    """Transactional SQLite store beside a persistent session JSONL."""

    def __init__(self, path: str | Path) -> None:
        candidate = Path(path)
        if str(candidate).endswith("/") or candidate.name in ("", ".", ".."):
            raise TaskGraphStoreError("Invalid task graph sidecar path")
        self.path = candidate
        self._prepare_path()
        self._init_schema()

    def _prepare_path(self) -> None:
        parent = self.path.parent
        if parent.is_symlink():
            raise TaskGraphStoreError("Task graph sidecar directory must not be a symlink")
        ensure_private_dir(parent)
        if self.path.is_symlink():
            raise TaskGraphStoreError("Task graph sidecar must not be a symlink")
        if self.path.exists():
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise TaskGraphStoreError("Task graph sidecar must be a regular file")
            if info.st_uid != os.getuid():
                raise TaskGraphStoreError("Task graph sidecar must be owned by the current user")
            if info.st_mode & 0o077:
                raise TaskGraphStoreError(
                    f"Task graph sidecar must not be group/world accessible: {self.path}"
                )
        else:
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            fd = os.open(str(self.path), flags, 0o600)
            os.close(fd)
            ensure_private_file(self.path, 0o600)

    def _connect(self, *, write: bool = True) -> sqlite3.Connection:
        if self.path.is_symlink():
            raise TaskGraphStoreError("Task graph sidecar must not be a symlink")
        try:
            conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=5.0)
        except sqlite3.Error as exc:
            raise TaskGraphStoreError(f"Cannot open task graph sidecar: {exc}") from exc
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        if write:
            # WAL is a write-side journal; read-only connections must not create
            # -wal/-shm companion files on a never-written sidecar.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS schema_version (
                        version INTEGER PRIMARY KEY,
                        applied_at REAL NOT NULL
                    )"""
                )
                row = conn.execute("SELECT COALESCE(MAX(version), 0) AS version FROM schema_version").fetchone()
                current = int(row["version"]) if row is not None else 0
                if current > TASK_GRAPH_SCHEMA_VERSION:
                    raise TaskGraphStoreError(
                        f"Task graph schema version {current} is newer than supported {TASK_GRAPH_SCHEMA_VERSION}"
                    )
                self._apply_migrations(conn, current)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def _apply_migrations(conn: sqlite3.Connection, current: int) -> None:
        for version in sorted(_MIGRATIONS):
            if version <= current:
                continue
            for statement in _MIGRATIONS[version]:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_version(version, applied_at) VALUES (?, ?)",
                (version, time.time()),
            )

    def schema_version(self) -> int:
        conn = self._connect(write=False)
        try:
            row = conn.execute("SELECT COALESCE(MAX(version), 0) AS version FROM schema_version").fetchone()
            return int(row["version"]) if row is not None else 0
        finally:
            conn.close()

    def save_graph(self, graph: TaskGraph) -> None:
        """Atomically replace one graph snapshot and all its rows.

        Revision guard (L1/T080): a snapshot older than the stored one is never
        written over it.  An in-flight executor that still holds an outdated
        graph object cannot erase a replan; the caller gets a readable error
        instead of a silent rollback of the graph.
        """
        if not isinstance(graph, TaskGraph):
            raise ValueError("save_graph requires a TaskGraph")
        from one.core.task_graph_validator import validate_graph

        validate_graph(graph)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._guard_revision(conn, graph)
                self._write_graph(conn, graph)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @staticmethod
    def _guard_revision(conn: sqlite3.Connection, graph: TaskGraph) -> None:
        row = conn.execute(
            "SELECT revision FROM graph_runs WHERE graph_id = ?", (graph.graph_id,)
        ).fetchone()
        if row is not None and int(row["revision"]) > graph.revision:
            raise TaskGraphStoreError(
                f"Refusing to overwrite revision {int(row['revision'])} of graph "
                f"{graph.graph_id} with stale revision {graph.revision}"
            )

    @staticmethod
    def _write_graph(conn: sqlite3.Connection, graph: TaskGraph) -> None:
        import json as _json

        conn.execute(
            """INSERT INTO graph_runs(graph_id, session_id, title, revision, created_at, updated_at, auto_execute, max_concurrent, base_commit, worktree_path, worktree_id, start_dirty_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(graph_id) DO UPDATE SET
                   session_id = excluded.session_id, title = excluded.title,
                   revision = excluded.revision, updated_at = excluded.updated_at,
                   auto_execute = excluded.auto_execute,
                   max_concurrent = excluded.max_concurrent,
                   base_commit = excluded.base_commit,
                   worktree_path = excluded.worktree_path,
                   worktree_id = excluded.worktree_id,
                   start_dirty_json = excluded.start_dirty_json""",
            (graph.graph_id, graph.session_id, graph.title, graph.revision,
             graph.created_at, graph.updated_at,
             None if graph.auto_execute is None else int(graph.auto_execute),
             graph.max_concurrent,
             graph.base_commit, graph.worktree_path, graph.worktree_id,
             _json.dumps(list(graph.start_dirty), ensure_ascii=False) if graph.start_dirty else None),
        )
        for table in ("artifacts", "attempts", "dependencies", "tasks", "task_resolutions"):
            conn.execute(f"DELETE FROM {table} WHERE graph_id = ?", (graph.graph_id,))
        for resolution in graph.resolutions:
            conn.execute(
                """INSERT INTO task_resolutions(
                    graph_id, resolution_id, task_id, attempt_id, decision, author,
                    evidence, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (graph.graph_id, resolution.resolution_id, resolution.task_id,
                 resolution.attempt_id, resolution.decision, resolution.author,
                 resolution.evidence, resolution.created_at),
            )
        for task in graph.tasks:
            conn.execute(
                """INSERT INTO tasks(
                    graph_id, task_id, title, description, status, priority, max_attempts,
                    preset, model, tools_json, mcp_servers_json, timeout_sec, created_at,
                    updated_at, result_summary, error_summary, external_state, task_order,
                    retry_backoff_sec, retry_not_before
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    graph.graph_id, task.task_id, task.title, task.description, task.status.value,
                    task.priority, task.max_attempts, task.preset, task.model,
                    _json.dumps(list(task.tools), ensure_ascii=False) if task.tools is not None else None,
                    _json.dumps(list(task.mcp_servers), ensure_ascii=False)
                    if task.mcp_servers is not None else None,
                    task.timeout_sec, task.created_at, task.updated_at, task.result_summary,
                    task.error_summary, task.external_state, task.order,
                    task.retry_backoff_sec, task.retry_not_before,
                ),
            )
        for dep in graph.dependencies:
            conn.execute(
                "INSERT INTO dependencies(graph_id, task_id, depends_on, condition) VALUES (?, ?, ?, ?)",
                (graph.graph_id, dep.task_id, dep.depends_on, dep.condition),
            )
        for attempt in graph.attempts:
            conn.execute(
                """INSERT INTO attempts(
                    graph_id, attempt_id, task_id, number, status, started_at, ended_at,
                    run_node_id, session_id, summary, error_summary, error_type,
                    external_state, timed_out, report_json, report_errors_json,
                    report_verified, retry_disposition, external_effects_json,
                    requested_model, effective_model, model_source, retry_after
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    graph.graph_id, attempt.attempt_id, attempt.task_id, attempt.number,
                    attempt.status.value, attempt.started_at, attempt.ended_at,
                    attempt.run_node_id, attempt.session_id, attempt.summary,
                    attempt.error_summary, attempt.error_type, attempt.external_state,
                    int(attempt.timed_out),
                    _json.dumps(attempt.report, ensure_ascii=False, sort_keys=True)
                    if attempt.report is not None else None,
                    _json.dumps(list(attempt.report_errors), ensure_ascii=False)
                    if attempt.report_errors else None,
                    None if attempt.report_verified is None else int(attempt.report_verified),
                    attempt.retry_disposition,
                    _json.dumps([dict(item) for item in attempt.external_effects], ensure_ascii=False)
                    if attempt.external_effects else None,
                    attempt.requested_model, attempt.effective_model, attempt.model_source,
                    attempt.retry_after,
                ),
            )
            for ordinal, artifact in enumerate(attempt.artifacts):
                conn.execute(
                    """INSERT INTO artifacts(
                        graph_id, attempt_id, ordinal, kind, ref, label, media_type, size_bytes,
                        task_id, sha256, mtime, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (graph.graph_id, attempt.attempt_id, ordinal, artifact.kind, artifact.ref,
                     artifact.label, artifact.media_type, artifact.size_bytes,
                     artifact.task_id, artifact.sha256,
                     artifact.mtime, artifact.observed_at),
                )

    def load_graph(self, graph_id: str | None = None) -> TaskGraph | None:
        """Return the latest complete graph snapshot (or one by graph_id)."""
        if graph_id is not None and (not isinstance(graph_id, str) or not graph_id):
            raise ValueError("graph_id must be a non-empty string or None")
        conn = self._connect(write=False)
        try:
            if graph_id is None:
                row = conn.execute(
                    "SELECT * FROM graph_runs ORDER BY updated_at DESC, revision DESC, rowid DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM graph_runs WHERE graph_id = ?", (graph_id,)).fetchone()
            if row is None:
                return None
            graph = self._read_graph(conn, row)
        finally:
            conn.close()
        from one.core.task_graph_validator import GraphValidationError, validate_graph

        try:
            validate_graph(graph)
        except GraphValidationError as exc:
            raise TaskGraphStoreError(f"Corrupt task graph sidecar row: {exc}") from exc
        return graph

    # ── T109: durable parent-input requests ─────────────────────────────
    def save_parent_input(self, record: dict[str, Any]) -> None:
        """Persist one parent-input request bound to its graph/task/attempt.

        Never raises on a missing graph id; the caller decides whether the
        request is also stored in the session JSONL (the authoritative broker).
        """
        graph_id = str(record.get("graphId") or "")
        request_id = str(record.get("requestId") or "")
        if not graph_id or not request_id:
            return
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """INSERT INTO parent_input_requests(
                        graph_id, request_id, task_id, attempt_id, question, reason,
                        recommendation, status, answer, resolution, created_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(graph_id, request_id) DO UPDATE SET
                        task_id=excluded.task_id, attempt_id=excluded.attempt_id,
                        question=excluded.question, reason=excluded.reason,
                        recommendation=excluded.recommendation, status=excluded.status,
                        answer=excluded.answer, resolution=excluded.resolution,
                        resolved_at=excluded.resolved_at""",
                    (
                        graph_id, request_id, str(record.get("taskId") or ""),
                        record.get("attemptId"), str(record.get("question") or ""),
                        str(record.get("reason") or ""), str(record.get("recommendation") or ""),
                        str(record.get("status") or "pending"), str(record.get("answer") or ""),
                        str(record.get("resolution") or ""), float(record.get("createdAt") or 0.0),
                        float(record["resolvedAt"]) if record.get("resolvedAt") is not None else None,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def list_parent_inputs(self, graph_id: str) -> list[dict[str, Any]]:
        """Return parent-input requests recorded for one graph (ordered)."""
        conn = self._connect(write=False)
        try:
            rows = conn.execute(
                """SELECT * FROM parent_input_requests WHERE graph_id = ?
                   ORDER BY created_at, request_id""",
                (graph_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "graphId": row["graph_id"], "requestId": row["request_id"],
                "taskId": row["task_id"], "attemptId": row["attempt_id"],
                "question": row["question"], "reason": row["reason"],
                "recommendation": row["recommendation"], "status": row["status"],
                "answer": row["answer"], "resolution": row["resolution"],
                "createdAt": row["created_at"], "resolvedAt": row["resolved_at"],
            }
            for row in rows
        ]

    def list_graphs(self) -> list[dict[str, Any]]:
        conn = self._connect(write=False)
        try:
            rows = conn.execute(
                "SELECT graph_id, session_id, title, revision, created_at, updated_at "
                "FROM graph_runs ORDER BY updated_at DESC, rowid DESC"
            ).fetchall()
            grouped = conn.execute(
                "SELECT graph_id, status, COUNT(*) AS n FROM tasks GROUP BY graph_id, status"
            ).fetchall()
            counts_by_graph: dict[str, dict[str, int]] = {}
            for item in grouped:
                counts_by_graph.setdefault(item["graph_id"], {})[item["status"]] = int(item["n"])
            return [
                {
                    "graphId": row["graph_id"], "sessionId": row["session_id"],
                    "title": row["title"], "revision": int(row["revision"]),
                    "createdAt": row["created_at"], "updatedAt": row["updated_at"],
                    "statusCounts": dict(counts_by_graph.get(row["graph_id"], {})),
                }
                for row in rows
            ]
        finally:
            conn.close()

    @staticmethod
    def _read_graph(conn: sqlite3.Connection, row: sqlite3.Row) -> TaskGraph:
        import json as _json

        graph_id = row["graph_id"]
        task_rows = conn.execute(
            "SELECT * FROM tasks WHERE graph_id = ? ORDER BY task_order, task_id", (graph_id,)
        ).fetchall()
        tasks: list[TaskNode] = []
        for item in task_rows:
            tools = _json.loads(item["tools_json"]) if item["tools_json"] else None
            servers = _json.loads(item["mcp_servers_json"]) if item["mcp_servers_json"] else None
            tasks.append(TaskNode(
                task_id=item["task_id"], title=item["title"], description=item["description"],
                status=TaskStatus(item["status"]), priority=item["priority"],
                max_attempts=item["max_attempts"], preset=item["preset"], model=item["model"],
                tools=tools, mcp_servers=servers, timeout_sec=item["timeout_sec"],
                created_at=item["created_at"], updated_at=item["updated_at"],
                result_summary=item["result_summary"], error_summary=item["error_summary"],
                external_state=item["external_state"], order=item["task_order"],
                retry_backoff_sec=item["retry_backoff_sec"] if "retry_backoff_sec" in item.keys() else 0,
                retry_not_before=item["retry_not_before"] if "retry_not_before" in item.keys() else None,
            ))
        dep_rows = conn.execute(
            "SELECT * FROM dependencies WHERE graph_id = ? ORDER BY task_id, depends_on", (graph_id,)
        ).fetchall()
        deps = [TaskDependency(item["task_id"], item["depends_on"], item["condition"]) for item in dep_rows]
        attempt_rows = conn.execute(
            "SELECT * FROM attempts WHERE graph_id = ? ORDER BY task_id, number", (graph_id,)
        ).fetchall()
        attempts: list[TaskAttempt] = []
        for item in attempt_rows:
            artifact_rows = conn.execute(
                "SELECT * FROM artifacts WHERE graph_id = ? AND attempt_id = ? ORDER BY ordinal",
                (graph_id, item["attempt_id"]),
            ).fetchall()
            artifacts = tuple(
                ArtifactRef(kind=art["kind"], ref=art["ref"], label=art["label"],
                            media_type=art["media_type"], size_bytes=art["size_bytes"],
                            sha256=art["sha256"] if "sha256" in art.keys() else None,
                            mtime=art["mtime"] if "mtime" in art.keys() else None,
                            observed_at=art["observed_at"] if "observed_at" in art.keys() else None,
                            task_id=art["task_id"] if "task_id" in art.keys() else None,
                            attempt_id=item["attempt_id"])
                for art in artifact_rows
            )
            attempts.append(TaskAttempt(
                attempt_id=item["attempt_id"], task_id=item["task_id"], number=item["number"],
                status=TaskStatus(item["status"]), started_at=item["started_at"],
                ended_at=item["ended_at"], run_node_id=item["run_node_id"],
                session_id=item["session_id"], summary=item["summary"],
                error_summary=item["error_summary"], error_type=item["error_type"],
                artifacts=artifacts, external_state=item["external_state"],
                timed_out=bool(item["timed_out"]),
                report=(json.loads(item["report_json"])
                        if "report_json" in item.keys() and item["report_json"] else None),
                report_errors=tuple(json.loads(item["report_errors_json"]))
                if "report_errors_json" in item.keys() and item["report_errors_json"] else (),
                report_verified=(None if "report_verified" not in item.keys()
                                 or item["report_verified"] is None
                                 else bool(item["report_verified"])),
                retry_disposition=(item["retry_disposition"]
                                   if "retry_disposition" in item.keys() else None),
                external_effects=tuple(
                    json.loads(item["external_effects_json"])
                    if "external_effects_json" in item.keys() and item["external_effects_json"]
                    else ()
                ),
                requested_model=(item["requested_model"]
                                 if "requested_model" in item.keys() else None),
                effective_model=(item["effective_model"]
                                 if "effective_model" in item.keys() else None),
                model_source=(item["model_source"]
                              if "model_source" in item.keys() and item["model_source"]
                              else "session_default"),
                retry_after=(item["retry_after"]
                             if "retry_after" in item.keys() else None),
            ))
        resolution_rows = conn.execute(
            "SELECT * FROM task_resolutions WHERE graph_id = ? ORDER BY created_at, resolution_id",
            (graph_id,),
        ).fetchall() if conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='task_resolutions'"
        ).fetchone() else []
        resolutions = tuple(
            TaskResolution(
                resolution_id=item["resolution_id"], graph_id=graph_id,
                task_id=item["task_id"], attempt_id=item["attempt_id"],
                decision=item["decision"], author=item["author"],
                evidence=item["evidence"], created_at=item["created_at"],
            )
            for item in resolution_rows
        )
        return TaskGraph(
            graph_id=graph_id, session_id=row["session_id"], title=row["title"],
            revision=int(row["revision"]), created_at=row["created_at"],
            updated_at=row["updated_at"], tasks=tuple(tasks),
            dependencies=tuple(deps), attempts=tuple(attempts),
            resolutions=resolutions,
            auto_execute=(None if "auto_execute" not in row.keys() or row["auto_execute"] is None
                          else bool(row["auto_execute"])),
            max_concurrent=(row["max_concurrent"]
                            if "max_concurrent" in row.keys() and row["max_concurrent"] is not None
                            else None),
            base_commit=(row["base_commit"]
                         if "base_commit" in row.keys() else None),
            worktree_path=(row["worktree_path"]
                           if "worktree_path" in row.keys() else None),
            worktree_id=(row["worktree_id"]
                         if "worktree_id" in row.keys() else None),
            start_dirty=tuple(
                json.loads(row["start_dirty_json"])
                if "start_dirty_json" in row.keys() and row["start_dirty_json"] else ()
            ),
        )

    def get_resume(self, graph_id: str, resume_id: str) -> dict[str, Any] | None:
        """Return a recorded explicit resume request, if any."""
        conn = self._connect(write=False)
        try:
            row = conn.execute(
                "SELECT * FROM resume_requests WHERE graph_id = ? AND resume_id = ?",
                (graph_id, resume_id),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return {
            "graphId": row["graph_id"], "resumeId": row["resume_id"],
            "taskId": row["task_id"], "attemptId": row["attempt_id"],
            "requestedAt": row["requested_at"],
        }

    def record_resume(self, graph_id: str, resume_id: str, task_id: str,
                      attempt_id: str, *, now: float | None = None) -> dict[str, Any]:
        """Persist an idempotency key for an explicit resume request.

        A duplicate key for the same task is a no-op (returns the existing
        record with ``idempotent: true``); reusing a key for a different task
        is rejected rather than silently resuming the wrong task.
        """
        existing = self.get_resume(graph_id, resume_id)
        if existing is not None:
            if existing["taskId"] != task_id:
                raise ValueError(
                    f"resumeId {resume_id} is already bound to task {existing['taskId']}"
                )
            return {**existing, "idempotent": True}
        requested_at = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO resume_requests(graph_id, resume_id, task_id, attempt_id, requested_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (graph_id, resume_id, task_id, attempt_id, requested_at),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                existing = self.get_resume(graph_id, resume_id)
                if existing is None or existing["taskId"] != task_id:
                    raise ValueError(f"resumeId {resume_id} is already bound to another task") from None
                return {**existing, "idempotent": True}
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return {
            "graphId": graph_id, "resumeId": resume_id, "taskId": task_id,
            "attemptId": attempt_id, "requestedAt": requested_at, "idempotent": False,
        }

    def resume_and_save(
        self,
        resume_id: str,
        graph_id: str,
        task_id: str,
        attempt_id: str,
        graph: TaskGraph,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Reserve ``resume_id`` and persist the resumed graph in ONE transaction.

        Either both the idempotency key and the graph snapshot are committed,
        or neither is: a failure while writing the graph rolls back the
        ``resume_requests`` row, so a retry with the same ``resume_id`` finishes
        the operation instead of reporting a false idempotent success.
        """
        from one.core.task_graph_validator import validate_graph

        if not isinstance(graph, TaskGraph):
            raise ValueError("resume_and_save requires a TaskGraph")
        if not isinstance(resume_id, str) or not resume_id:
            raise ValueError("resume_id must be a non-empty string")
        if not isinstance(graph_id, str) or not graph_id:
            raise ValueError("graph_id must be a non-empty string")
        if not isinstance(task_id, str) or not task_id:
            raise ValueError("task_id must be a non-empty string")
        if graph.graph_id != graph_id:
            raise ValueError("graph snapshot does not match graph_id")
        if task_id not in graph.task_map:
            raise ValueError(f"Unknown task_id: {task_id}")
        validate_graph(graph)
        requested_at = time.time() if now is None else float(now)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._guard_revision(conn, graph)
                existing = conn.execute(
                    "SELECT * FROM resume_requests WHERE graph_id = ? AND resume_id = ?",
                    (graph_id, resume_id),
                ).fetchone()
                if existing is not None:
                    if existing["task_id"] != task_id:
                        raise ValueError(
                            f"resumeId {resume_id} is already bound to task {existing['task_id']}"
                        )
                    stored_row = conn.execute(
                        "SELECT * FROM graph_runs WHERE graph_id = ?", (graph_id,)
                    ).fetchone()
                    applied = False
                    if stored_row is not None:
                        stored_graph = self._read_graph(conn, stored_row)
                        stored_task = stored_graph.task(task_id)
                        applied = stored_task.status not in (
                            TaskStatus.FAILED, TaskStatus.INTERRUPTED,
                        )
                    if not applied:
                        # The key exists but the snapshot never reflected the
                        # resume (for example a crash between transactions in an
                        # older build): finish the operation atomically now.
                        self._write_graph(conn, graph)
                    conn.execute("COMMIT")
                    return {
                        "graphId": graph_id, "resumeId": resume_id, "taskId": task_id,
                        "attemptId": existing["attempt_id"],
                        "requestedAt": existing["requested_at"],
                        "idempotent": True, "repaired": not applied,
                    }
                self._write_graph(conn, graph)
                conn.execute(
                    "INSERT INTO resume_requests(graph_id, resume_id, task_id, attempt_id, requested_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (graph_id, resume_id, task_id, attempt_id, requested_at),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                existing = self.get_resume(graph_id, resume_id)
                if existing is None or existing["taskId"] != task_id:
                    raise ValueError(f"resumeId {resume_id} is already bound to another task") from None
                return {**existing, "idempotent": True, "repaired": False}
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
        return {
            "graphId": graph_id, "resumeId": resume_id, "taskId": task_id,
            "attemptId": attempt_id, "requestedAt": requested_at,
            "idempotent": False, "repaired": False,
        }

    def recover_interrupted(self, graph_id: str | None = None) -> TaskGraph | None:
        """Mark leftover running tasks/attempts as interrupted after a restart.

        Never promotes an unfinished attempt to completed.  External state is
        recorded as unknown so it is not automatically retried.  The operation
        is idempotent: a second call on a clean graph makes no changes.
        """
        graph = self.load_graph(graph_id)
        if graph is None:
            return None
        now = time.time()
        changed = False
        updated_tasks: list[TaskNode] = []
        for task in graph.tasks:
            if task.status is TaskStatus.RUNNING:
                changed = True
                updated_tasks.append(TaskNode.from_dict({
                    **task.to_dict(), "status": TaskStatus.INTERRUPTED.value,
                    "updatedAt": now, "externalState": "unknown",
                    "errorSummary": task.error_summary or "interrupted by restart",
                }))
            else:
                # WAITING_FOR_PARENT_INPUT is deliberately preserved: a pending
                # parent request survives restart and is not auto-finalized.
                updated_tasks.append(task)
        updated_attempts: list[TaskAttempt] = []
        for attempt in graph.attempts:
            if attempt.status is TaskStatus.RUNNING:
                changed = True
                updated_attempts.append(TaskAttempt.from_dict({
                    **attempt.to_dict(), "status": TaskStatus.INTERRUPTED.value,
                    "endedAt": now, "externalState": "unknown",
                    "errorSummary": attempt.error_summary or "interrupted by restart",
                }))
            else:
                updated_attempts.append(attempt)
        if not changed:
            return graph
        recovered = TaskGraph(
            graph_id=graph.graph_id, session_id=graph.session_id, title=graph.title,
            revision=graph.revision + 1, created_at=graph.created_at, updated_at=now,
            tasks=tuple(updated_tasks), dependencies=graph.dependencies,
            attempts=tuple(updated_attempts),
        )
        self.save_graph(recovered)
        return recovered

    def recover_all_interrupted(self) -> list[TaskGraph]:
        """Recover every persisted graph that has leftover running work."""
        recovered: list[TaskGraph] = []
        for item in self.list_graphs():
            graph = self.recover_interrupted(item["graphId"])
            if graph is not None:
                recovered.append(graph)
        return recovered

    def delete(self) -> None:
        """Remove the sidecar (including WAL/SHM companions) safely."""
        for suffix in ("-wal", "-shm", "-journal"):
            companion = Path(str(self.path) + suffix)
            if companion.is_symlink():
                raise TaskGraphStoreError("Task graph sidecar companion must not be a symlink")
        if self.path.is_symlink():
            raise TaskGraphStoreError("Task graph sidecar must not be a symlink")
        for suffix in ("", "-wal", "-shm", "-journal"):
            target = Path(str(self.path) + suffix)
            if target.exists():
                target.unlink()
