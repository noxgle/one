"""Task DAG file ownership: stale reads, concurrent writes, fan-in warnings (issue #109)."""
# Copyright (c) 2026 picon
# SPDX-License-Identifier: MIT
# Source: https://github.com/noxgle/one
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from one.core.task_graph import (
    ArtifactRef,
    TaskAttempt,
    TaskDependency,
    TaskGraph,
    TaskNode,
    TaskResult,
    TaskStatus,
)
from one.core.task_graph_files import (
    CONFLICT_CONCURRENT_WRITE,
    CONFLICT_STALE_READ,
    CONFLICT_SUPERSEDED_WRITE,
    MAX_FILE_CONFLICTS,
    MAX_READ_SNAPSHOT_BYTES,
    READ_ARTIFACT_KIND,
    conflicts_for_task,
    dependency_closure,
    file_conflicts,
    normalize_file_ref,
)
from one.core.task_graph_metrics import graph_diagnostics
from one.tools.index import all_tools

STALE_SHA = hashlib.sha256(b"spec wrote this out of scope").hexdigest()
FINAL_SHA = hashlib.sha256(b"impl-seg produced this").hexdigest()
SIMPLE_SHA = hashlib.sha256(b"impl-sieve produced this").hexdigest()


def test_the_registered_read_body_is_the_snapshot_capable_one() -> None:
    """Issue #119: `read` has one body, and it is the one dispatch executes.

    Before this fix `AgentSession` imported a snapshot-capable helper directly
    while `one/tools/index.py` advertised a different function, so the
    registered `ToolDef.fn` was dead code for `read` and the worker-thread /
    progress-summary contracts could not intercept it.
    """
    from one.tools.read import MAX_READ_SNAPSHOT_BYTES as READ_BOUND
    from one.tools.read import read_tool

    assert all_tools["read"].fn is read_tool
    # One byte bound shared by the reader and this ledger, not two copies.
    assert MAX_READ_SNAPSHOT_BYTES is READ_BOUND


# Same shape as the issue timeline: impl-seg runs 1300-1650, audit runs 1350-1570
# (entirely inside impl-seg's window) and reads the file impl-seg is replacing.
SPEC_START, SPEC_END, SPEC_WRITE = 1000.0, 1100.0, 1090.0
SIEVE_START, SIEVE_END, SIEVE_WRITE = 1300.0, 1350.0, 1340.0
SEG_START, SEG_END, SEG_WRITE = 1300.0, 1650.0, 1610.0
AUDIT_START, AUDIT_END, AUDIT_READ = 1350.0, 1570.0, 1450.0


def _attempt(attempt_id: str, task_id: str, *, status: TaskStatus, start: float, end: float,
             artifacts: tuple[ArtifactRef, ...] = ()) -> TaskAttempt:
    return TaskAttempt(
        attempt_id, task_id, 1, status=status, started_at=start, ended_at=end,
        artifacts=artifacts,
    )


def _ref(kind: str, ref: str, *, sha256: str, at: float, task_id: str, attempt_id: str) -> ArtifactRef:
    return ArtifactRef(
        kind=kind, ref=ref, size_bytes=64, sha256=sha256,
        # A write is anchored to the file mtime; a read to its observation time.
        mtime=at if kind != READ_ARTIFACT_KIND else at - 5.0,
        observed_at=at, task_id=task_id, attempt_id=attempt_id,
    )


def _issue109_graph(*, audit_read_at: float = AUDIT_READ, audit_sha: str = STALE_SHA,
                    audit_depends_on_seg: bool = False) -> TaskGraph:
    """The reported graph: audit depends only on impl-sieve and races impl-seg."""
    tasks = (
        TaskNode("spec", "Spec", status=TaskStatus.FAILED),
        TaskNode("impl-sieve", "Impl sieve", status=TaskStatus.COMPLETED),
        TaskNode("impl-seg", "Impl seg", status=TaskStatus.COMPLETED),
        TaskNode("audit", "Audit", status=TaskStatus.COMPLETED),
        TaskNode("tests", "Tests", status=TaskStatus.COMPLETED),
        TaskNode("report", "Report", status=TaskStatus.PENDING),
    )
    dependencies = [TaskDependency("tests", "impl-sieve"), TaskDependency("tests", "impl-seg"),
                    TaskDependency("audit", "impl-sieve")]
    if audit_depends_on_seg:
        dependencies.append(TaskDependency("audit", "impl-seg"))
    dependencies += [TaskDependency("report", "tests"), TaskDependency("report", "audit")]
    attempts = (
        _attempt("at-spec", "spec", status=TaskStatus.FAILED, start=SPEC_START, end=SPEC_END,
                 artifacts=(_ref("file", "repo/sieve_segmented.py", sha256=STALE_SHA,
                                 at=SPEC_WRITE, task_id="spec", attempt_id="at-spec"),)),
        _attempt("at-sieve", "impl-sieve", status=TaskStatus.COMPLETED, start=SIEVE_START, end=SIEVE_END,
                 artifacts=(_ref("file", "repo/sieve_simple.py", sha256=SIMPLE_SHA,
                                 at=SIEVE_WRITE, task_id="impl-sieve", attempt_id="at-sieve"),)),
        _attempt("at-seg", "impl-seg", status=TaskStatus.COMPLETED, start=SEG_START, end=SEG_END,
                 artifacts=(_ref("file", "repo/sieve_segmented.py", sha256=FINAL_SHA,
                                 at=SEG_WRITE, task_id="impl-seg", attempt_id="at-seg"),)),
        _attempt("at-audit", "audit", status=TaskStatus.COMPLETED, start=AUDIT_START, end=AUDIT_END,
                 artifacts=(_ref(READ_ARTIFACT_KIND, "repo/sieve_segmented.py", sha256=audit_sha,
                                 at=audit_read_at, task_id="audit", attempt_id="at-audit"),)),
    )
    return TaskGraph("graph-109", "session-109", tasks=tasks,
                     dependencies=tuple(dependencies), attempts=attempts)


def _stale(conflicts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in conflicts if item["kind"] == CONFLICT_STALE_READ]


def test_normalize_file_ref_unifies_spelling_without_inventing_paths() -> None:
    assert normalize_file_ref("./repo/x.py") == "repo/x.py"
    assert normalize_file_ref("repo//x.py") == "repo/x.py"
    assert normalize_file_ref("repo\\x.py") == "repo/x.py"
    assert normalize_file_ref(" repo/x.py ") == "repo/x.py"
    assert normalize_file_ref("repo/dir/") == "repo/dir"
    assert normalize_file_ref(None) == ""
    assert normalize_file_ref("") == ""


def test_dependency_closure_is_transitive_and_declared_only() -> None:
    graph = _issue109_graph()
    assert dependency_closure(graph, "report") == {"tests", "audit", "impl-sieve", "impl-seg"}
    # audit's own closure never contained impl-seg: the DAG gave no ordering here.
    assert dependency_closure(graph, "audit") == {"impl-sieve"}
    assert dependency_closure(graph, "spec") == set()


def test_stale_read_of_a_path_a_concurrent_sibling_replaced_is_detected() -> None:
    conflicts = file_conflicts(_issue109_graph())
    stale = _stale(conflicts)
    assert len(stale) == 1
    row = stale[0]
    assert row["ref"] == "repo/sieve_segmented.py"
    assert row["readerTaskId"] == "audit" and row["readerAttemptId"] == "at-audit"
    assert row["writerTaskId"] == "impl-seg" and row["writerAttemptId"] == "at-seg"
    assert row["readSha256"] == STALE_SHA and row["writtenSha256"] == FINAL_SHA
    assert row["contentChanged"] is True
    # The writer was outside the reader's declared closure, and both ran at the
    # same time: exactly the phantom "critical bugs" trigger from the issue.
    assert row["unlinkedWriter"] is True
    assert row["concurrent"] is True
    assert row["reason"] == "stale_artifact:repo/sieve_segmented.py"


def test_read_after_the_write_is_not_a_stale_view() -> None:
    graph = _issue109_graph(audit_read_at=SEG_WRITE + 10.0, audit_sha=FINAL_SHA)
    assert _stale(file_conflicts(graph)) == []


def test_same_content_read_and_write_is_not_reported_as_changed() -> None:
    conflicts = _stale(file_conflicts(_issue109_graph(audit_read_at=AUDIT_READ, audit_sha=FINAL_SHA)))
    assert len(conflicts) == 1
    # The read still predates the write, but the bytes match: no phantom change.
    assert conflicts[0]["contentChanged"] is False


def test_writer_inside_the_declared_dependency_closure_is_flagged_as_linked() -> None:
    conflicts = _stale(file_conflicts(_issue109_graph(audit_depends_on_seg=True)))
    assert len(conflicts) == 1
    assert conflicts[0]["unlinkedWriter"] is False


def test_concurrent_writes_of_the_same_path_are_reported_once_per_pair() -> None:
    graph = TaskGraph(
        "graph-race", "s",
        tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),
               TaskNode("b", "B", status=TaskStatus.COMPLETED),
               TaskNode("join", "Join")),
        dependencies=(TaskDependency("join", "a"), TaskDependency("join", "b")),
        attempts=(
            _attempt("at-a", "a", status=TaskStatus.COMPLETED, start=100.0, end=200.0,
                     artifacts=(_ref("file", "out/shared.md", sha256="a" * 64,
                                     at=150.0, task_id="a", attempt_id="at-a"),)),
            _attempt("at-b", "b", status=TaskStatus.COMPLETED, start=120.0, end=220.0,
                     artifacts=(_ref("file", "out/shared.md", sha256="b" * 64,
                                     at=180.0, task_id="b", attempt_id="at-b"),)),
        ),
    )
    conflicts = file_conflicts(graph)
    races = [item for item in conflicts if item["kind"] == CONFLICT_CONCURRENT_WRITE]
    assert len(races) == 1
    assert races[0]["ref"] == "out/shared.md"
    assert {item["attemptId"] for item in races[0]["parties"]} == {"at-a", "at-b"}
    assert races[0]["contentChanged"] is True
    assert races[0]["reason"] == "file_conflict:out/shared.md"


def test_sequential_rewrite_is_a_superseded_artifact_not_a_race() -> None:
    graph = TaskGraph(
        "graph-seq", "s",
        tasks=(TaskNode("first", "First", status=TaskStatus.COMPLETED),
               TaskNode("second", "Second", status=TaskStatus.COMPLETED),
               TaskNode("join", "Join")),
        dependencies=(TaskDependency("second", "first"), TaskDependency("join", "second")),
        attempts=(
            _attempt("at-1", "first", status=TaskStatus.COMPLETED, start=100.0, end=150.0,
                     artifacts=(_ref("file", "out/x.md", sha256="a" * 64,
                                     at=140.0, task_id="first", attempt_id="at-1"),)),
            _attempt("at-2", "second", status=TaskStatus.COMPLETED, start=200.0, end=250.0,
                     artifacts=(_ref("file", "out/x.md", sha256="b" * 64,
                                     at=240.0, task_id="second", attempt_id="at-2"),)),
        ),
    )
    conflicts = file_conflicts(graph)
    assert [item for item in conflicts if item["kind"] == CONFLICT_CONCURRENT_WRITE] == []
    superseded = [item for item in conflicts if item["kind"] == CONFLICT_SUPERSEDED_WRITE]
    assert len(superseded) == 1
    assert superseded[0]["attemptId"] == "at-1" and superseded[0]["writerAttemptId"] == "at-2"
    assert superseded[0]["recordedSha256"] == "a" * 64
    assert superseded[0]["contentChanged"] is True
    assert superseded[0]["concurrent"] is False


def test_out_of_scope_write_by_a_failed_attempt_is_visible_as_superseded() -> None:
    """The issue trigger: `spec` (failed) wrote a file another node later produced."""
    conflicts = file_conflicts(_issue109_graph())
    rows = [item for item in conflicts
            if item["kind"] == CONFLICT_SUPERSEDED_WRITE and item["attemptId"] == "at-spec"]
    assert len(rows) == 1
    assert rows[0]["ref"] == "repo/sieve_segmented.py"
    assert rows[0]["writerTaskId"] == "impl-seg"
    assert rows[0]["contentChanged"] is True


def test_conflicts_without_artifacts_are_absent_and_additive_keys_stay_empty() -> None:
    graph = TaskGraph("graph-clean", "s", tasks=(TaskNode("a", "A", status=TaskStatus.COMPLETED),),
                      attempts=(_attempt("at-a", "a", status=TaskStatus.COMPLETED,
                                         start=1.0, end=2.0),))
    assert file_conflicts(graph) == []
    metrics = graph_diagnostics(graph)
    assert metrics["fileConflicts"] == []
    assert metrics["fileConflictCount"] == 0
    assert metrics["staleArtifactReadCount"] == 0
    assert metrics["fileConflictHint"] is None
    assert metrics["tasksAwaitingStaleArtifactWarning"] == []


def test_diagnostics_report_the_issue_case_with_bounded_rows() -> None:
    metrics = graph_diagnostics(_issue109_graph())
    assert metrics["fileConflictCount"] == len(file_conflicts(_issue109_graph()))
    assert metrics["fileConflictCount"] > 0
    assert metrics["staleArtifactReadCount"] == 1
    assert metrics["fileConflictKindCounts"][CONFLICT_STALE_READ] == 1
    assert metrics["fileConflictHint"] and "UNVERIFIED" in metrics["fileConflictHint"]
    assert len(metrics["fileConflicts"]) <= MAX_FILE_CONFLICTS
    row = next(item for item in metrics["fileConflicts"] if item["kind"] == CONFLICT_STALE_READ)
    assert row["readerTaskId"] == "audit"
    # Full digests are shortened for the model-visible diagnostics.
    assert len(row["readSha256"]) == 64


def test_pending_fanin_tasks_are_listed_as_awaiting_the_stale_artifact_warning() -> None:
    metrics = graph_diagnostics(_issue109_graph())
    assert metrics["tasksAwaitingStaleArtifactWarning"] == ["report"]
    # A node that already ran cannot be warned; only the not-yet-dispatched ones are.
    assert "audit" not in metrics["tasksAwaitingStaleArtifactWarning"]
    assert "impl-seg" not in metrics["tasksAwaitingStaleArtifactWarning"]


def test_conflicts_for_task_follows_the_declared_closure() -> None:
    graph = _issue109_graph()
    # report inherits audit's stale view through the declared dependency edge.
    rows = conflicts_for_task(graph, "report")
    assert any(item["kind"] == CONFLICT_STALE_READ and item["readerTaskId"] == "audit" for item in rows)
    # impl-sieve's own closure never touched the contested path: no warning there.
    assert conflicts_for_task(graph, "impl-sieve") == []
    # A precomputed ledger gives identical rows without recomputing per task.
    assert conflicts_for_task(graph, "report", conflicts=file_conflicts(graph)) == rows


def test_fanin_prompt_warns_before_the_child_can_copy_a_phantom_finding() -> None:
    from one.core.task_dispatcher import fanin_context

    context = fanin_context(_issue109_graph(), "report")
    assert "File conflicts on your upstream closure" in context
    assert "staleArtifactRead" in context
    assert "repo/sieve_segmented.py" in context
    assert "UNVERIFIED" in context
    # The review target is pinned to a content hash, not just a path on disk.
    assert f"pinned artifact: repo/sieve_segmented.py kind=read size=64 sha256={STALE_SHA[:16]}" in context
    assert f"(sha256 {FINAL_SHA[:16]})" in context


def test_fanin_prompt_keeps_its_shape_when_there_is_no_conflict() -> None:
    from one.core.task_dispatcher import fanin_context

    graph = TaskGraph(
        "graph-quiet", "s",
        tasks=(TaskNode("impl", "Impl", status=TaskStatus.COMPLETED, result_summary="done"),
               TaskNode("report", "Report")),
        dependencies=(TaskDependency("report", "impl"),),
        attempts=(_attempt("at-impl", "impl", status=TaskStatus.COMPLETED, start=10.0, end=20.0,
                           artifacts=(_ref("file", "out/x.py", sha256="d" * 64,
                                           at=15.0, task_id="impl", attempt_id="at-impl"),)),),
    )
    context = fanin_context(graph, "report")
    assert "File conflicts" not in context
    assert "pinned artifact: out/x.py" in context


def test_conflict_detection_is_deterministic_regardless_of_record_order() -> None:
    graph = _issue109_graph()
    forward = file_conflicts(graph)
    reversed_graph = TaskGraph(
        graph.graph_id, graph.session_id,
        tasks=tuple(reversed(graph.tasks)),
        dependencies=tuple(reversed(graph.dependencies)),
        attempts=tuple(reversed(graph.attempts)),
    )
    assert file_conflicts(reversed_graph) == forward


def test_conflict_rows_are_bounded_in_diagnostics_but_counts_stay_true(tmp_path: Path) -> None:
    attempts = []
    for index in range(MAX_FILE_CONFLICTS + 3):
        attempts.append(_attempt(f"at-w{index}", f"w{index}", status=TaskStatus.COMPLETED,
                                 start=100.0, end=200.0,
                                 artifacts=(_ref("file", f"out/f{index}.md", sha256="a" * 64,
                                                 at=150.0, task_id=f"w{index}", attempt_id=f"at-w{index}"),)))
        attempts.append(_attempt(f"at-r{index}", f"r{index}", status=TaskStatus.COMPLETED,
                                 start=120.0, end=160.0,
                                 artifacts=(_ref("file", f"out/f{index}.md", sha256="b" * 64,
                                                 at=180.0, task_id=f"r{index}", attempt_id=f"at-r{index}"),)))
    tasks = tuple(
        TaskNode(f"{kind}{index}", "node", status=TaskStatus.COMPLETED)
        for index in range(MAX_FILE_CONFLICTS + 3) for kind in ("w", "r")
    )
    graph = TaskGraph("graph-many", "s", tasks=tasks, attempts=tuple(attempts))
    conflicts = file_conflicts(graph)
    assert len(conflicts) > MAX_FILE_CONFLICTS
    metrics = graph_diagnostics(graph)
    assert metrics["fileConflictCount"] == len(conflicts)
    assert len(metrics["fileConflicts"]) == MAX_FILE_CONFLICTS


def test_read_kind_artifacts_round_trip_through_the_durable_graph(tmp_path: Path) -> None:
    from one.core.task_graph_store import TaskGraphStore

    store = TaskGraphStore(tmp_path / "graph.tasks")
    graph = _issue109_graph()
    store.save_graph(graph)
    restored = store.load_graph(graph.graph_id)
    assert restored is not None
    audit_attempt = restored.attempt("at-audit")
    assert audit_attempt.artifacts[0].kind == READ_ARTIFACT_KIND
    assert audit_attempt.artifacts[0].sha256 == STALE_SHA
    assert audit_attempt.artifacts[0].observed_at == AUDIT_READ
    # The conflict survives persistence: status is read from the sidecar, not memory.
    assert _stale(file_conflicts(restored))


def test_read_views_are_evidence_but_never_count_as_files_the_attempt_produced() -> None:
    """`artifactCount` stayed the produced-file signal; read views get their own count."""
    metrics = graph_diagnostics(_issue109_graph())
    rows = {item["attemptId"]: item for item in metrics["completedAttemptsWithoutArtifacts"]}
    assert rows["at-audit"]["artifactCount"] == 0
    assert rows["at-audit"]["readArtifactCount"] == 1
    # A read leaves nothing behind: only the failed node that wrote a file is an
    # unclosed side effect.
    assert "at-audit" not in [item["attemptId"] for item in metrics["attemptsWithSideEffects"]]
    assert metrics["failedAttemptsWithSideEffects"] == ["at-spec"]
    assert metrics["attemptsWithSideEffects"][0]["readArtifactCount"] == 0


def test_status_row_text_separates_read_views_from_captured_files() -> None:
    from one.core.agent_session import _graph_task_row_text

    row = _graph_task_row_text({
        "taskId": "audit", "status": "completed",
        "attempts": [{"number": 1, "status": "completed", "externalEffects": [], "artifacts": [
            {"kind": "read", "ref": "repo/seg.py", "sha256": "a" * 64},
            {"kind": "file", "ref": "out/audit.md", "sha256": "b" * 64},
        ]}],
    })
    digest = row["lastAttempt"]
    assert digest["artifactCount"] == 1 and digest["readArtifactCount"] == 1
    assert "noCapturedArtifacts" not in digest

    read_only = _graph_task_row_text({
        "taskId": "audit", "status": "failed",
        "attempts": [{"number": 1, "status": "failed", "externalEffects": [], "artifacts": [
            {"kind": "read", "ref": "repo/seg.py"},
        ]}],
    })
    read_digest = read_only["lastAttempt"]
    # A failed attempt states read views but never claims a produced file it did not write.
    assert read_digest.get("artifactCount") is None and read_digest["readArtifactCount"] == 1
    # Reading is not a side effect, so a failed read-only attempt is not listed
    # as an attempt that left effects behind.
    assert "sideEffects" not in read_digest and "unclosed" not in read_digest


@pytest.mark.asyncio
async def test_executor_emits_task_file_conflict_when_an_attempt_proves_one() -> None:
    """The Main Agent sees the conflict as soon as the manifest makes it provable."""
    from one.core.task_graph_executor import TaskGraphExecutor

    class _Dispatcher:
        def __init__(self) -> None:
            self.started: list[str] = []

        def dispatch_paused_reason(self) -> None:
            return None

        def capacity_limit(self) -> int:
            return 4

        def budget_blocks_dispatch(self) -> bool:
            return False

        async def execute_task(self, task, **kwargs):  # noqa: ANN001, ANN003
            self.started.append(task.task_id)
            if task.task_id == "audit":
                return TaskResult(ok=True, summary="critical bugs found", artifacts=(
                    _ref(READ_ARTIFACT_KIND, "repo/seg.py", sha256=STALE_SHA,
                         at=1450.0, task_id="audit", attempt_id="at-audit"),))
            return TaskResult(ok=True, summary="wrote the file", artifacts=(
                _ref("file", "repo/seg.py", sha256=FINAL_SHA,
                     at=1610.0, task_id="impl-seg", attempt_id="at-seg"),))

    graph = TaskGraph(
        "graph-events", "s",
        tasks=(TaskNode("impl-seg", "Impl seg"), TaskNode("audit", "Audit"),
               TaskNode("report", "Report")),
        dependencies=(TaskDependency("audit", "impl-seg"), TaskDependency("report", "audit")),
    )
    events: list[dict[str, Any]] = []
    await TaskGraphExecutor(object(), dispatcher=_Dispatcher(), emit=events.append).run_graph(graph)  # type: ignore[arg-type]
    conflicts = [event for event in events if event.get("type") == "task_file_conflict"]
    assert conflicts
    assert all(event["graphId"] == "graph-events" for event in conflicts)
    kinds = {event["conflictKind"] for event in conflicts}
    assert CONFLICT_STALE_READ in kinds
    assert all(event["ref"] == "repo/seg.py" for event in conflicts)
    row = next(event for event in conflicts if event["conflictKind"] == CONFLICT_STALE_READ)
    assert row["contentChanged"] is True and row["reason"] == "stale_artifact:repo/seg.py"


@pytest.mark.asyncio
async def test_read_tool_records_the_content_identity_it_actually_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    import one.tools.read as read_module
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["read", "write", "finish"])
    target = tmp_path / "repo" / "seg.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("version one")

    # Atomically replace the path just after the read descriptor is opened.
    # The read must continue from that descriptor and hash the same old bytes.
    original_open = Path.open
    replaced = False

    def replace_after_open(path: Path, *args: Any, **kwargs: Any):
        nonlocal replaced
        handle = original_open(path, *args, **kwargs)
        if path == target and not replaced and args and args[0] == "rb":
            replacement = tmp_path / "replacement.py"
            replacement.write_text("version two")
            replacement.replace(target)
            replaced = True
        return handle

    worker_threads: list[int] = []
    # Issue #119: patch the registered dispatch seam itself.  `AgentSession`
    # executes `all_tools["read"].fn`, so intercepting there is what proves the
    # read runs off the caller's thread and still records its own fingerprint.
    original_read = all_tools["read"].fn

    def track_worker(*args: Any, **kwargs: Any):
        worker_threads.append(threading.get_ident())
        return original_read(*args, **kwargs)

    monkeypatch.setattr(Path, "open", replace_after_open)
    monkeypatch.setattr(all_tools["read"], "fn", track_worker)
    caller_thread = threading.get_ident()
    result = await agent._execute_tool_by_name("read", {"path": "repo/seg.py"})

    assert replaced is True
    assert worker_threads and worker_threads[0] != caller_thread
    assert "version one" in result["content"][0]["text"]
    assert target.read_text() == "version two"
    # The internal fingerprint channel never reaches the tool result (#119).
    assert read_module.READ_SNAPSHOT_RESULT_KEY not in result

    snapshots = agent.read_snapshots()
    assert len(snapshots) == 1
    assert snapshots[0]["kind"] == READ_ARTIFACT_KIND
    assert snapshots[0]["ref"] == "repo/seg.py"
    assert snapshots[0]["sha256"] == hashlib.sha256(b"version one").hexdigest()
    assert snapshots[0]["observedAt"] is not None

    # A sibling rewrite cannot retroactively change what this session reviewed.
    artifacts = agent._observed_artifacts()
    assert [item["sha256"] for item in artifacts if item["kind"] == READ_ARTIFACT_KIND] == [
        hashlib.sha256(b"version one").hexdigest()
    ]
    assert agent._observed_artifacts()[0]["kind"] == READ_ARTIFACT_KIND


@pytest.mark.asyncio
async def test_write_of_the_same_path_outweighs_the_read_in_the_manifest(tmp_path: Path) -> None:
    from tests.test_subagents import _mk_agent

    agent = _mk_agent(tmp_path, tools=["read", "write", "finish"])
    target = tmp_path / "out.md"
    target.write_text("read first")
    await agent._execute_tool_by_name("read", {"path": "out.md"})
    await agent._execute_tool_by_name("write", {"path": "out.md", "content": "then written"})
    entries = agent._observed_artifacts()
    refs = {item["ref"]: item["kind"] for item in entries}
    assert refs == {"out.md": "file"}
