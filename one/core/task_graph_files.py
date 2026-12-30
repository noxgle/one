"""File-ownership ledger for Task DAG attempts: stale reads and write conflicts.

Issue #109: the scheduler orders *nodes*, not *files*.  Two nodes that touch the
same path may run concurrently, and a node with no dependency on the writer can
read (and report about) a version that a sibling is still replacing.  The live
run behind the issue produced an audit full of "critical bugs" in a file that no
longer existed, and the fan-in node reproduced those findings verbatim.

Everything here is derived from the runtime-recorded artifact manifest of
persisted attempts (``ArtifactRef``: ref, sha256, mtime, observedAt, task/attempt
ids) and from attempt windows - never from a child's prose.  Reads are recorded
with the content hash captured *at read time*, so "the version I reviewed" is a
verifiable fact instead of a claim.

Pure and additive: no task status, derived state, retry budget, concurrency
limit or dispatch decision changes here.  The ledger tells the Main Agent, the
fan-in prompt and the diagnostics which file views are still current.
"""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

from typing import Any

from one.core.task_graph import TaskAttempt, TaskGraph
from one.tools.read import MAX_READ_SNAPSHOT_BYTES

#: The read-time byte bound lives with the reader that applies it (#119) and is
#: re-exported here, so the registered `read` body and this ledger cannot drift
#: onto two different bounds.

#: Artifact kind for a runtime-observed file *read* (hashed when the read ran).
READ_ARTIFACT_KIND = "read"

#: Bounded output: diagnostics are model-visible, so a pathological graph must
#: not flood the status payload or a child prompt.
MAX_FILE_CONFLICTS = 8
MAX_CONFLICT_PARTIES = 4

#: How many distinct read paths one attempt may carry, and the size bound for
#: hashing a read.  Reads are cheap facts, not an archive of the workspace.
MAX_READ_SNAPSHOT_PATHS = 16
#: MAX_READ_SNAPSHOT_BYTES is imported above from the reader that applies it
#: (#119), so the registered `read` body and this ledger share one bound.

CONFLICT_STALE_READ = "staleArtifactRead"
CONFLICT_CONCURRENT_WRITE = "concurrentFileWrite"
CONFLICT_SUPERSEDED_WRITE = "supersededArtifactWrite"


def normalize_file_ref(ref: Any) -> str:
    """Comparable path key for a runtime-recorded artifact ref.

    Artifact refs are already resolved relative to the session cwd, so this only
    unifies spelling (posix separators, no ``./``, no duplicate slashes).  It
    never invents a path and never resolves a model-written path.
    """
    if not isinstance(ref, str):
        return ""
    value = ref.strip().replace("\\", "/")
    while "//" in value:
        value = value.replace("//", "/")
    while value.startswith("./"):
        value = value[2:]
    if len(value) > 1:
        value = value.rstrip("/")
    return value


def _timestamp(*values: float | None) -> float | None:
    for value in values:
        if value is not None and not isinstance(value, bool):
            return float(value)
    return None


def _windows(graph: TaskGraph) -> dict[str, tuple[float | None, float | None]]:
    windows: dict[str, tuple[float | None, float | None]] = {}
    for attempt in graph.attempts:
        windows[attempt.attempt_id] = (
            _timestamp(attempt.started_at), _timestamp(attempt.ended_at),
        )
    return windows


def _overlap(left: TaskAttempt, right: TaskAttempt,
             windows: dict[str, tuple[float | None, float | None]]) -> bool:
    """True when both attempt windows are known and intersect (issue #109 case)."""
    left_start, left_end = windows.get(left.attempt_id, (None, None))
    right_start, right_end = windows.get(right.attempt_id, (None, None))
    if None in (left_start, left_end, right_start, right_end):
        return False
    return left_start <= right_end and right_start <= left_end


def dependency_closure(graph: TaskGraph, task_id: str) -> set[str]:
    """Transitive predecessors of *task_id* through declared dependency edges."""
    incoming: dict[str, list[str]] = {}
    for dep in graph.dependencies:
        incoming.setdefault(dep.task_id, []).append(dep.depends_on)
    closure: set[str] = set()
    stack = list(incoming.get(task_id, []))
    while stack:
        current = stack.pop()
        if current in closure:
            continue
        closure.add(current)
        stack.extend(incoming.get(current, []))
    return closure


def _file_events(graph: TaskGraph) -> dict[str, list[dict[str, Any]]]:
    """Group recorded artifact rows by normalized path key: who touched what."""
    attempts = {attempt.attempt_id: attempt for attempt in graph.attempts}
    events: dict[str, list[dict[str, Any]]] = {}
    for attempt in graph.attempts:
        for artifact in attempt.artifacts:
            key = normalize_file_ref(artifact.ref)
            if not key:
                continue
            is_read = artifact.kind == READ_ARTIFACT_KIND
            events.setdefault(key, []).append({
                "taskId": attempt.task_id,
                "attemptId": attempt.attempt_id,
                "taskStatus": attempt.status.value,
                "kind": "read" if is_read else "write",
                "ref": artifact.ref,
                "sha256": artifact.sha256,
                # A read is anchored to the moment it ran; a write to the file's
                # own mtime (the content-change time, not the finalize time).
                "at": _timestamp(artifact.observed_at) if is_read
                else _timestamp(artifact.mtime, artifact.observed_at),
                "attemptStartedAt": _timestamp(attempt.started_at),
                "attemptEndedAt": _timestamp(attempt.ended_at),
                "attempt": attempts[attempt.attempt_id],
            })
    return events


def _party(event: dict[str, Any]) -> dict[str, Any]:
    return {
        "taskId": event["taskId"],
        "attemptId": event["attemptId"],
        "taskStatus": event["taskStatus"],
        "sha256": event["sha256"],
        "at": event["at"],
    }


def _conflicts_for_key(key: str, events: list[dict[str, Any]],
                       graph: TaskGraph,
                       windows: dict[str, tuple[float | None, float | None]]) -> list[dict[str, Any]]:
    reads = [item for item in events if item["kind"] == "read"]
    writes = [item for item in events if item["kind"] == "write"]
    conflicts: list[dict[str, Any]] = []

    for read in reads:
        read_at = read["at"]
        for write in writes:
            if write["attemptId"] == read["attemptId"]:
                continue
            written_at = write["at"]
            if read_at is None or written_at is None or written_at <= read_at:
                continue
            writer_task = write["taskId"]
            reader_task = read["taskId"]
            conflicts.append({
                "kind": CONFLICT_STALE_READ,
                "ref": key,
                "reason": f"stale_artifact:{key}",
                "readerTaskId": reader_task,
                "readerAttemptId": read["attemptId"],
                "readSha256": read["sha256"],
                "readAt": read_at,
                "writerTaskId": writer_task,
                "writerAttemptId": write["attemptId"],
                "writtenSha256": write["sha256"],
                "writtenAt": written_at,
                "contentChanged": bool(read["sha256"] and write["sha256"]
                                       and read["sha256"] != write["sha256"]),
                # A writer outside the declared dependency closure had no
                # ordering guarantee with the reader: this is the #109 shape.
                "unlinkedWriter": writer_task not in dependency_closure(graph, reader_task),
                "concurrent": _overlap(read["attempt"], write["attempt"], windows),
            })

    if len(writes) >= 2:
        for index, left in enumerate(writes):
            for right in writes[index + 1:]:
                if not _overlap(left["attempt"], right["attempt"], windows):
                    continue
                conflicts.append({
                    "kind": CONFLICT_CONCURRENT_WRITE,
                    "ref": key,
                    "reason": f"file_conflict:{key}",
                    "parties": [_party(left), _party(right)],
                    "contentChanged": bool(left["sha256"] and right["sha256"]
                                           and left["sha256"] != right["sha256"]),
                    "unclosedWriter": left["taskStatus"] != "completed"
                    or right["taskStatus"] != "completed",
                    "concurrent": True,
                })

    for left in writes:
        left_end = left["attemptEndedAt"]
        for right in writes:
            if right["attemptId"] == left["attemptId"] or left_end is None:
                continue
            if right["at"] is None or right["at"] <= left_end:
                continue
            conflicts.append({
                "kind": CONFLICT_SUPERSEDED_WRITE,
                "ref": key,
                "reason": f"superseded_artifact:{key}",
                "taskId": left["taskId"],
                "attemptId": left["attemptId"],
                "recordedSha256": left["sha256"],
                "writerTaskId": right["taskId"],
                "writerAttemptId": right["attemptId"],
                "writtenSha256": right["sha256"],
                "writtenAt": right["at"],
                "contentChanged": bool(left["sha256"] and right["sha256"]
                                       and left["sha256"] != right["sha256"]),
                "concurrent": _overlap(left["attempt"], right["attempt"], windows),
            })

    return conflicts


def file_conflicts(graph: TaskGraph) -> list[dict[str, Any]]:
    """Bounded, deterministic list of file-ownership conflicts in one graph."""
    windows = _windows(graph)
    conflicts: list[dict[str, Any]] = []
    for key, events in _file_events(graph).items():
        conflicts.extend(_conflicts_for_key(key, events, graph, windows))
    conflicts.sort(key=lambda item: (
        item["ref"], item["kind"],
        str(item.get("readerAttemptId") or item.get("attemptId") or ""),
        str(item.get("writerAttemptId") or ""),
    ))
    return conflicts


def file_conflict_count(graph: TaskGraph) -> int:
    return len(file_conflicts(graph))


def conflicts_for_task(graph: TaskGraph, task_id: str,
                       *, conflicts: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Conflicts a dispatch of *task_id* must be told about.

    These are the conflicts inside the task's own dependency closure (a reader
    or writer the task inherits results from) plus conflicts on the task itself:
    exactly the findings an aggregating node would otherwise copy forward.
    *conflicts* may carry a precomputed ``file_conflicts(graph)`` list so a caller
    that inspects many tasks never recomputes the ledger per task.
    """
    relevant = dependency_closure(graph, task_id) | {task_id}
    rows: list[dict[str, Any]] = []
    for conflict in (file_conflicts(graph) if conflicts is None else conflicts):
        actors = {
            conflict.get("readerTaskId"), conflict.get("writerTaskId"),
            conflict.get("taskId"),
        }
        actors.update(str(item.get("taskId")) for item in conflict.get("parties") or [])
        if actors & relevant:
            rows.append(conflict)
    return rows


def conflict_warning_lines(graph: TaskGraph, task_id: str, *, limit: int = 4,
                           conflicts: list[dict[str, Any]] | None = None) -> list[str]:
    """Model-visible warning lines for one child prompt (issue #109 guard).

    Lines are runtime-derived facts (paths, hashes, timestamps, attempt ids) and
    say explicitly which upstream prose must not be trusted verbatim.
    """
    lines: list[str] = []
    for conflict in conflicts_for_task(graph, task_id, conflicts=conflicts)[:limit]:
        kind = conflict["kind"]
        if kind == CONFLICT_STALE_READ:
            lines.append(
                f"staleArtifactRead: {conflict['readerAttemptId']} read {conflict['ref']} "
                f"(sha256 {str(conflict['readSha256'])[:16]}) at {conflict['readAt']}, then "
                f"{conflict['writerAttemptId']} wrote the same path "
                f"(sha256 {str(conflict['writtenSha256'])[:16]}). "
                + ("Content differs: " if conflict["contentChanged"] else "Content may differ: ")
                + f"that upstream summary about {conflict['ref']} is UNVERIFIED and may describe "
                "a superseded version; re-read the current file before repeating its findings."
            )
        elif kind == CONFLICT_CONCURRENT_WRITE:
            parties = ", ".join(
                f"{item['attemptId']} ({item['taskId']})" for item in conflict["parties"][:MAX_CONFLICT_PARTIES]
            )
            lines.append(
                f"file_conflict: {conflict['ref']} was written by concurrent attempts {parties}; "
                "results that describe this path have no ordering guarantee between them."
            )
        else:
            lines.append(
                f"supersededArtifactWrite: {conflict['attemptId']} produced {conflict['ref']} "
                f"(sha256 {str(conflict['recordedSha256'])[:16]}) but {conflict['writerAttemptId']} "
                "rewrote that path afterwards; the recorded manifest hash is no longer the current file."
            )
    return lines


__all__ = [
    "CONFLICT_CONCURRENT_WRITE",
    "CONFLICT_STALE_READ",
    "CONFLICT_SUPERSEDED_WRITE",
    "MAX_CONFLICT_PARTIES",
    "MAX_FILE_CONFLICTS",
    "MAX_READ_SNAPSHOT_BYTES",
    "MAX_READ_SNAPSHOT_PATHS",
    "READ_ARTIFACT_KIND",
    "conflict_warning_lines",
    "conflicts_for_task",
    "dependency_closure",
    "file_conflict_count",
    "file_conflicts",
    "normalize_file_ref",
]
