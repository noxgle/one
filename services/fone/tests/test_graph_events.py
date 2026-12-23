"""T020/T023: job -> run/graph refs and live graph events without worker lock."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fone.jobs import InMemoryJobStore, Job, JobManager, JobStatus
from fone.sessions import SessionRegistry


def test_job_references_come_from_explicit_events_not_session_id() -> None:
    job = Job(session_id="a" * 32, message="plan")
    JobManager._capture_references(job, {"type": "agent_start", "runId": "run-123", "sessionId": "x"})
    assert job.one_run_id == "run-123"
    # Duplicate/conflicting event cannot overwrite the established mapping.
    JobManager._capture_references(job, {"type": "agent_end", "runId": "run-other"})
    assert job.one_run_id == "run-123"
    assert job.job_id != job.one_run_id and job.session_id != job.one_run_id
    JobManager._capture_references(job, {"type": "task_started", "graphId": "graph-9"})
    assert job.graph_id == "graph-9"
    JobManager._capture_references(job, {"type": "task_completed", "graphId": "graph-other"})
    assert job.graph_id == "graph-9"
    # Missing explicit reference never guesses from session_id.
    fresh = Job(session_id="b" * 32, message="p")
    JobManager._capture_references(fresh, {"type": "message_end"})
    assert fresh.one_run_id is None and fresh.graph_id is None


def test_graph_events_are_recorded_in_job_events_and_mapping(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="events")
    store = InMemoryJobStore()
    manager = JobManager(registry, store, one_home_dir=tmp_path / "one-home")
    job = Job(session_id=info.session_id, message="plan")
    store.save(job)
    for event in (
        {"type": "agent_start", "runId": "run-1", "sessionId": "ses-1"},
        {"type": "task_ready", "graphId": "graph-1", "taskId": "t1", "revision": 1},
        {"type": "task_started", "graphId": "graph-1", "taskId": "t1", "attemptId": "a1", "revision": 2},
        {"type": "task_failed", "graphId": "graph-1", "taskId": "t1", "attemptId": "a1",
         "error": "boom", "revision": 3},
        {"type": "agent_end", "runId": "run-1"},
    ):
        manager._record_event(job, event)
    store.flush_events(job.job_id)
    saved = store.get(job.job_id)
    assert saved.one_run_id == "run-1"
    assert saved.graph_id == "graph-1"
    assert saved.session_id == info.session_id
    assert saved.graph_id != saved.one_run_id != saved.session_id
    events = store.get_events(job.job_id)
    assert [event["type"] for event in events] == [
        "agent_start", "task_ready", "task_started", "task_failed", "agent_end",
    ]


def test_graph_events_stream_during_active_prompt_without_send_command(tmp_path: Path) -> None:
    """T023: active run_prompt pushes graph events; no unreachable send_command polling."""
    asyncio.run(_graph_events_stream(tmp_path))


async def _graph_events_stream(tmp_path: Path) -> None:
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="live")
    store = InMemoryJobStore()
    sent_commands: list[str] = []

    class LiveWorker:
        state = None
        session_path = None

        async def ensure_ready(self) -> None:
            return None

        async def run_prompt(self, request_id, message, attachments=None, *, on_event=None, on_ready=None):
            assert on_event is not None
            on_event({"type": "agent_start", "runId": "run-live", "requestId": request_id})
            on_event({"type": "task_ready", "graphId": "graph-live", "taskId": "a", "revision": 1,
                      "requestId": request_id})
            on_event({"type": "task_completed", "graphId": "graph-live", "taskId": "a",
                      "revision": 2, "requestId": request_id})
            on_event({"type": "turn_end", "ok": True, "aborted": False,
                      "reason": "completed", "requestId": request_id})
            on_event({"type": "agent_end", "requestId": request_id})
            return {"status": "completed", "result_text": "done", "events": [], "event_count": 0}

        async def send_command(self, command):
            sent_commands.append(command.type)
            raise AssertionError("worker lock must not be used for graph polling during prompt")

        async def get_pending_questions(self):
            return []

    worker = LiveWorker()
    manager = JobManager(
        registry, store, one_home_dir=tmp_path / "one-home",
        worker_factory=lambda info: worker,
    )
    job = manager.submit(info.session_id, "plan")
    for _ in range(20):
        queued = manager._queues[info.session_id]
        if queued.empty():
            break
        await asyncio.sleep(0.01)
    for _ in range(100):
        current = store.get(job.job_id)
        if current.status in (JobStatus.SUCCEEDED, JobStatus.FAILED):
            break
        await asyncio.sleep(0.01)
    current = store.get(job.job_id)
    assert current.status is JobStatus.SUCCEEDED
    assert current.one_run_id == "run-live"
    assert current.graph_id == "graph-live"
    assert sent_commands == []
    events = store.get_events(job.job_id)
    assert [event["type"] for event in events] == [
        "agent_start", "task_ready", "task_completed", "turn_end", "agent_end",
    ]
    await manager.shutdown()


def test_rpc_bridge_sends_graph_arguments_end_to_end(tmp_path: Path) -> None:
    """C1: real OneRPCBridge -> fake_one subprocess carries graph command fields."""
    import sys

    from fone.models import RpcCommand
    from fone.rpc_bridge import OneRPCBridge

    fake_one = Path(__file__).resolve().parent / "fake_one.py"

    async def run() -> None:
        bridge = OneRPCBridge(
            command_timeout=10.0,
            accept_timeout=5.0,
            text_fetch_timeout=5.0,
            rpc_command=[sys.executable, str(fake_one), "--scenario", "happy"],
            cwd=tmp_path,
            env={"ONE_CODING_AGENT_DIR": str(tmp_path / "one-home")},
            log_tag="graph-e2e",
        )
        await bridge.start()
        try:
            page = await bridge.send_command(RpcCommand(
                id="p1", type="get_task_graph_page", graphId="g1", offset=2, limit=5, revision=4,
            ))
            assert page["success"] is True
            assert page["data"]["graphId"] == "g1"
            assert page["data"]["offset"] == 2
            assert page["data"]["limit"] == 5
            assert page["data"]["revision"] == 4
            cancelled = await bridge.send_command(
                RpcCommand(id="c1", type="cancel_task", graphId="g1", taskId="t1")
            )
            assert cancelled["data"] == {"accepted": True, "graphId": "g1", "taskId": "t1"}
            history = await bridge.send_command(
                RpcCommand(id="h1", type="run_history_page", runId="r1", offset=0, limit=10)
            )
            assert history["data"]["runId"] == "r1"
        finally:
            await bridge.stop()

    asyncio.run(run())


def test_cancel_task_bypasses_worker_lock_during_active_prompt(tmp_path: Path) -> None:
    """Cancel must reach ONE while run_prompt holds the worker lock."""
    from fone.models import RpcCommand
    from fone.protocol_handshake import (
        FONE_OPTIONAL_GRAPH_COMMANDS,
        FONE_REQUIRED_COMMANDS,
        record_protocol_handshake,
    )
    from fone.worker import SessionWorker, WorkerState

    record_protocol_handshake({
        "success": True,
        "data": {
            "protocolVersion": 1, "minProtocolVersion": 1, "maxProtocolVersion": 1,
            "oneVersion": "0.1.200",
            "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}
                                    | FONE_OPTIONAL_GRAPH_COMMANDS),
        },
    })
    sent: list[RpcCommand] = []

    class _Bridge:
        _running = True

        async def send_command(self, command: RpcCommand, *args, **kwargs) -> dict[str, Any]:
            sent.append(command)
            return {"success": True, "data": {"accepted": True, "graphId": "g1", "taskId": "t1"},
                    "id": command.id, "type": "response", "command": command.type}

    async def run() -> None:
        worker = SessionWorker("s1", tmp_path / "ws", tmp_path / "home")
        worker._bridge = _Bridge()  # type: ignore[assignment]
        worker._state = WorkerState.BUSY
        async with worker._lock:  # lock held for the whole active prompt
            result = await asyncio.wait_for(worker.cancel_task("g1", "t1"), timeout=2.0)
            assert result["accepted"] is True
        assert len(sent) == 1
        raw = json.loads(sent[0].to_json_line())
        assert raw["graphId"] == "g1" and raw["taskId"] == "t1"

    asyncio.run(run())


def test_policy_mediation_and_approval_commands_cross_real_bridge(tmp_path: Path) -> None:
    """C1/T037: real OneRPCBridge -> fake_one carries policy/mediation/approval args."""
    import sys

    from fone.models import RpcCommand
    from fone.rpc_bridge import OneRPCBridge

    fake_one = Path(__file__).resolve().parent / "fake_one.py"

    async def run() -> None:
        bridge = OneRPCBridge(
            command_timeout=10.0,
            accept_timeout=5.0,
            text_fetch_timeout=5.0,
            rpc_command=[sys.executable, str(fake_one), "--scenario", "happy"],
            cwd=tmp_path,
            env={"ONE_CODING_AGENT_DIR": str(tmp_path / "one-home")},
            log_tag="subagent-e2e",
        )
        await bridge.start()
        try:
            policy = await bridge.send_command(
                RpcCommand(id="p1", type="get_subagent_policy")
            )
            assert policy["success"] is True
            assert policy["data"]["effectiveEnabled"] is True
            assert "settingsEnabled" in policy["data"]
            assert "globalEnabled" not in policy["data"]
            updated = await bridge.send_command(
                RpcCommand(id="p2", type="set_subagent_policy", enabled=False, scope="run")
            )
            assert updated["success"] is True and updated["data"]["enabled"] is False
            pending = await bridge.send_command(
                RpcCommand(id="l1", type="get_pending_parent_inputs")
            )
            assert pending["data"]["requests"][0]["requestId"] == "req-1"
            answered = await bridge.send_command(
                RpcCommand(id="a1", type="answer_parent_input", requestId="req-1",
                           answer="keep", resolution="answered")
            )
            assert answered["data"]["accepted"] is True
            approvals = await bridge.send_command(
                RpcCommand(id="ap1", type="get_pending_approvals")
            )
            assert approvals["data"]["approvals"] == []
            resolved = await bridge.send_command(
                RpcCommand(id="ap2", type="approval_resolve", approvalId="a-1",
                           approved=True, reason="", epoch=1)
            )
            assert resolved["data"]["accepted"] is True
            resumed = await bridge.send_command(
                RpcCommand(id="rt1", type="resume_task", graphId="g1", taskId="t1",
                           resumeId="r-1")
            )
            assert resumed["success"] is True
            assert resumed["data"]["accepted"] is True
            assert resumed["data"]["resumeId"] == "r-1"
        finally:
            await bridge.stop()

    asyncio.run(run())


# ── T044 / P9-004: event injected during the initial SSE replay ─────────────


def test_job_event_stream_does_not_lose_event_injected_during_replay(tmp_path: Path) -> None:
    """T044: an event recorded while replay is in flight is delivered exactly once.

    The stream must register its subscriber BEFORE reading history (or
    otherwise close the gap); today the subscriber is added only after replay,
    so an event recorded between the history read and subscription is lost.
    """
    import asyncio

    from fone.jobs import InMemoryJobStore, Job, JobManager, JobStatus, SessionRegistry

    registry = SessionRegistry(tmp_path)
    info = registry.create(name="sse-race")
    store = InMemoryJobStore()
    job = Job(session_id=info.session_id, message="plan", status=JobStatus.RUNNING,
              graph_id="graph-1")
    store.save(job)
    manager = JobManager(registry, store, one_home_dir=tmp_path / "one-home")
    # Record the first event through the manager so the durable sequence is
    # consistent with events_count (as in production).
    manager._record_event(job, {"type": "task_started", "graphId": "graph-1",
                                "taskId": "a", "attemptId": "at-1"})

    # Inject an event at the exact moment the generator reads the history.
    original_get_events = store.get_events
    injected = {"injected": False}

    def get_events_and_inject(job_id: str):
        events = original_get_events(job_id)
        if not injected["injected"]:
            injected["injected"] = True
            manager._record_event(job, {"type": "task_completed", "graphId": "graph-1",
                                        "taskId": "a", "attemptId": "at-1"})
        return events

    store.get_events = get_events_and_inject  # type: ignore[method-assign]

    async def collect() -> list[str]:
        received: list[str] = []
        stream = manager.job_event_stream(job.job_id, after_seq=0, max_seconds=0.3,
                                          poll_interval=0.01)
        async for seq, event in stream:
            if seq == "__stream_meta__":
                continue
            received.append(f"{seq}:{event['type']}")
            if len(received) >= 2:
                break
        job.status = JobStatus.SUCCEEDED
        return received

    received = asyncio.run(asyncio.wait_for(collect(), 3))
    assert received == ["1:task_started", "2:task_completed"]
