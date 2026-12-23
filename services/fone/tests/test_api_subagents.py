"""Subagent policy, parent-input mediation and approval REST adapter tests.

FONE is only a REST adapter: these endpoints must delegate to ONE RPC
capabilities, never keep a local policy copy or queue, and return controlled
``feature_unavailable`` when an older ONE does not advertise them.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from fone.api_subagents import build_subagents_router
from fone.errors import install_error_handlers
from fone.jobs import InMemoryJobStore, JobManager
from fone.sessions import SessionRegistry
from fone.worker import GraphFeatureUnavailable


class StubWorker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.unavailable: set[str] = set()


class PolicyWorker(StubWorker):
    """Stub RPC adapteru: zwraca politykę, pytania i approval bez lokalnego stanu."""

    def __init__(self) -> None:
        super().__init__()
        self.policy_calls: list[tuple[str, Any]] = []
        self.policy = {
            "enabled": True, "effectiveEnabled": True, "processCapabilityEnabled": True,
            "settingsEnabled": True, "runEnabled": True, "hardDisabled": False,
            "pausedReason": None, "dispatchPaused": None, "source": "enabled",
        }

    async def get_subagent_policy(self) -> dict[str, Any]:
        self.calls.append(("get_subagent_policy", ()))
        if "get_subagent_policy" in self.unavailable:
            raise GraphFeatureUnavailable("get_subagent_policy")
        return dict(self.policy)

    async def set_subagent_policy(self, enabled: bool, *, scope: str = "global") -> dict[str, Any]:
        self.policy_calls.append(("set_subagent_policy", (enabled, scope)))
        if "set_subagent_policy" in self.unavailable:
            raise GraphFeatureUnavailable("set_subagent_policy")
        data = dict(self.policy)
        data.update({
            "enabled": bool(enabled), "effectiveEnabled": bool(enabled),
            "source": "enabled" if enabled else ("run" if scope == "run" else "settings"),
            "runEnabled": bool(enabled) if scope == "run" else True,
            "settingsEnabled": bool(enabled) if scope == "global" else True,
            "pausedReason": None if enabled else "subagents_disabled",
            "dispatchPaused": None if enabled else "subagents_disabled",
        })
        return data

    async def get_pending_parent_inputs(self) -> dict[str, Any]:
        self.calls.append(("get_pending_parent_inputs", ()))
        if "get_pending_parent_inputs" in self.unavailable:
            raise GraphFeatureUnavailable("get_pending_parent_inputs")
        return {"requests": [
            {"requestId": "req-1", "taskId": "t1", "attemptId": "a1",
             "graphId": "g1", "question": "Which?", "blocking": True,
             "status": "pending", "sourceSessionId": "child-1"},
        ]}

    async def answer_parent_input(self, request_id: str, answer: str = "", *,
                                  cancelled: bool = False,
                                  resolution: str = "answered") -> dict[str, Any]:
        self.calls.append(("answer_parent_input", (request_id, answer, cancelled, resolution)))
        if "answer_parent_input" in self.unavailable:
            raise GraphFeatureUnavailable("answer_parent_input")
        return {"accepted": True, "requestId": request_id, "idempotent": False,
                "status": "cancelled" if cancelled else "resolved",
                "resolution": "cancelled" if cancelled else resolution,
                "answeredBy": "human"}

    async def get_pending_approvals(self) -> dict[str, Any]:
        self.calls.append(("get_pending_approvals", ()))
        if "get_pending_approvals" in self.unavailable:
            raise GraphFeatureUnavailable("get_pending_approvals")
        return {"approvals": [
            {"approvalId": "a-1", "tool": "bash", "origin": "child-1",
             "epoch": 1, "taskId": "t1", "attemptId": "a1", "subagent": True},
        ]}

    async def resolve_approval(self, approval_id: str, approved: bool,
                               reason: str, epoch: int) -> dict[str, Any]:
        self.calls.append(("resolve_approval", (approval_id, approved, reason, epoch)))
        if "resolve_approval" in self.unavailable:
            raise GraphFeatureUnavailable("resolve_approval")
        return {"accepted": True}


def _policy_client(tmp_path: Path, worker: StubWorker | None = None):
    registry = SessionRegistry(tmp_path)
    info = registry.create(name="policy-test")
    job_store = InMemoryJobStore()
    manager = JobManager(registry, job_store, one_home_dir=tmp_path / "one-home")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager.start()
        yield
        await manager.shutdown()

    app = FastAPI(lifespan=lifespan)
    install_error_handlers(app)
    app.include_router(build_subagents_router(
        registry, job_manager=manager, get_worker=lambda session_id: worker,
    ))
    return TestClient(app), info.session_id, worker


def test_policy_endpoints_delegate_to_one_rpc_and_keep_no_local_state(tmp_path: Path) -> None:
    worker = PolicyWorker()
    client, session_id, _ = _policy_client(tmp_path, worker)
    with client:
        get_resp = client.get(f"/v1/sessions/{session_id}/subagent-policy")
        assert get_resp.status_code == 200
        assert get_resp.json()["effectiveEnabled"] is True
        put_resp = client.put(
            f"/v1/sessions/{session_id}/subagent-policy",
            json={"enabled": False, "scope": "run"},
        )
        assert put_resp.status_code == 200
        body = put_resp.json()
        assert body["effectiveEnabled"] is False and body["source"] == "run"
        # A fresh read still comes from the worker (no FONE-side policy copy).
        worker.policy = {**worker.policy, "source": "settings", "effectiveEnabled": False}
        assert client.get(f"/v1/sessions/{session_id}/subagent-policy").json()["source"] == "settings"
    assert ("set_subagent_policy", (False, "run")) in worker.policy_calls
    assert ("get_subagent_policy", ()) in worker.calls


def test_parent_input_and_approval_endpoints_are_adapter_only(tmp_path: Path) -> None:
    worker = PolicyWorker()
    client, session_id, _ = _policy_client(tmp_path, worker)
    with client:
        pending = client.get(f"/v1/sessions/{session_id}/pending-parent-inputs")
        assert pending.status_code == 200
        requests = pending.json()["requests"]
        assert [item["requestId"] for item in requests] == ["req-1"]
        assert requests[0]["attemptId"] == "a1"
        answered = client.post(
            f"/v1/sessions/{session_id}/parent-inputs/req-1/answer",
            json={"answer": "keep", "resolution": "answered"},
        )
        assert answered.status_code == 200
        assert answered.json()["accepted"] is True
        assert answered.json()["requestId"] == "req-1"
        blocked = client.post(
            f"/v1/sessions/{session_id}/parent-inputs/req-1/answer",
            json={"resolution": "blocked"},
        )
        assert blocked.status_code == 200
        invalid = client.post(
            f"/v1/sessions/{session_id}/parent-inputs/req-1/answer",
            json={"resolution": "maybe"},
        )
        assert invalid.status_code == 422
        approvals = client.get(f"/v1/sessions/{session_id}/pending-approvals")
        assert approvals.status_code == 200
        assert approvals.json()["approvals"][0]["taskId"] == "t1"
        assert approvals.json()["approvals"][0]["subagent"] is True
        resolved = client.post(
            f"/v1/sessions/{session_id}/approvals/a-1/resolve",
            json={"approved": True, "reason": "", "epoch": 1},
        )
        assert resolved.status_code == 200 and resolved.json()["accepted"] is True
    assert ("answer_parent_input", ("req-1", "keep", False, "answered")) in worker.calls
    assert ("resolve_approval", ("a-1", True, "", 1)) in worker.calls


def test_missing_policy_or_approval_capability_returns_feature_unavailable(tmp_path: Path) -> None:
    worker = PolicyWorker()
    worker.unavailable = {
        "get_subagent_policy", "set_subagent_policy", "get_pending_parent_inputs",
        "answer_parent_input", "get_pending_approvals", "resolve_approval",
    }
    client, session_id, _ = _policy_client(tmp_path, worker)
    with client:
        assert client.get(f"/v1/sessions/{session_id}/subagent-policy").status_code == 503
        assert client.put(
            f"/v1/sessions/{session_id}/subagent-policy", json={"enabled": True},
        ).status_code == 503
        assert client.get(f"/v1/sessions/{session_id}/pending-parent-inputs").status_code == 503
        assert client.post(
            f"/v1/sessions/{session_id}/parent-inputs/req-1/answer", json={"answer": "x"},
        ).status_code == 503
        assert client.get(f"/v1/sessions/{session_id}/pending-approvals").status_code == 503
        assert client.post(
            f"/v1/sessions/{session_id}/approvals/a-1/resolve",
            json={"approved": False, "reason": "no", "epoch": 1},
        ).status_code == 503


def test_optional_policy_and_approval_capabilities_are_detected_not_required() -> None:
    from fone.protocol_handshake import (
        FONE_OPTIONAL_APPROVAL_COMMANDS,
        FONE_OPTIONAL_GRAPH_COMMANDS,
        FONE_OPTIONAL_POLICY_COMMANDS,
        FONE_REQUIRED_COMMANDS,
        evaluate_protocol_info,
    )

    optional = (FONE_OPTIONAL_GRAPH_COMMANDS | FONE_OPTIONAL_POLICY_COMMANDS
                | FONE_OPTIONAL_APPROVAL_COMMANDS)
    assert not (optional & FONE_REQUIRED_COMMANDS)
    older = evaluate_protocol_info({"success": True, "data": {
        "protocolVersion": 1, "minProtocolVersion": 1, "maxProtocolVersion": 1,
        "oneVersion": "0.1.201",
        "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}),
    }})
    assert older.state == "ok"
    assert older.graph_capabilities == () and older.policy_capabilities == ()
    assert older.approval_capabilities == ()
    assert older.as_dict()["policyAvailable"] is False
    assert older.as_dict()["approvalAvailable"] is False
    newer = evaluate_protocol_info({"success": True, "data": {
        "protocolVersion": 1, "minProtocolVersion": 1, "maxProtocolVersion": 1,
        "oneVersion": "0.1.201",
        "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"} | optional),
    }})
    assert set(newer.policy_capabilities) == set(FONE_OPTIONAL_POLICY_COMMANDS)
    assert set(newer.approval_capabilities) == set(FONE_OPTIONAL_APPROVAL_COMMANDS)
    assert newer.as_dict()["policyAvailable"] is True
    assert newer.as_dict()["approvalAvailable"] is True


def test_worker_capability_and_bypass_lock_for_parent_input_and_approval(tmp_path: Path) -> None:
    import asyncio
    import json

    from fone.models import RpcCommand
    from fone.protocol_handshake import (
        FONE_OPTIONAL_APPROVAL_COMMANDS,
        FONE_OPTIONAL_POLICY_COMMANDS,
        FONE_REQUIRED_COMMANDS,
        record_protocol_handshake,
    )
    from fone.worker import SessionWorker, WorkerState

    record_protocol_handshake({"success": True, "data": {
        "protocolVersion": 1, "minProtocolVersion": 1, "maxProtocolVersion": 1,
        "oneVersion": "0.1.201",
        "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}
                                | FONE_OPTIONAL_POLICY_COMMANDS | FONE_OPTIONAL_APPROVAL_COMMANDS),
    }})
    sent: list[RpcCommand] = []

    class _Bridge:
        _running = True

        async def send_command(self, command: RpcCommand, *args: Any, **kwargs: Any) -> dict[str, Any]:
            sent.append(command)
            return {"success": True, "data": {"accepted": True, "requestId": "req-1"},
                    "id": command.id, "type": "response", "command": command.type}

    async def run() -> None:
        worker = SessionWorker("s1", tmp_path / "ws", tmp_path / "home")
        worker._bridge = _Bridge()  # type: ignore[assignment]
        worker._state = WorkerState.BUSY
        # The worker lock is held by an active prompt; all three commands must
        # still reach ONE through the bridge bypass path.
        async with worker._lock:
            await asyncio.wait_for(worker.answer_parent_input("req-1", "keep"), timeout=2)
            await asyncio.wait_for(worker.resolve_approval("a-1", False, "no", 1), timeout=2)
            await asyncio.wait_for(worker.get_subagent_policy(), timeout=2)

    asyncio.run(run())
    assert [command.type for command in sent] == [
        "answer_parent_input", "approval_resolve", "get_subagent_policy",
    ]
    raw_approval = json.loads(sent[1].to_json_line())
    assert raw_approval["approvalId"] == "a-1" and raw_approval["approved"] is False
    assert raw_approval["reason"] == "no" and raw_approval["epoch"] == 1
    raw_answer = json.loads(sent[0].to_json_line())
    assert raw_answer["requestId"] == "req-1" and raw_answer["answer"] == "keep"

    # Older ONE without policy/approval capabilities: explicit controlled refusal.
    record_protocol_handshake({"success": True, "data": {
        "protocolVersion": 1, "minProtocolVersion": 1, "maxProtocolVersion": 1,
        "oneVersion": "0.1.200",
        "capabilities": sorted(FONE_REQUIRED_COMMANDS | {"get_protocol_info"}),
    }})
    worker = SessionWorker("s2", tmp_path / "ws2", tmp_path / "home2")
    worker._state = WorkerState.READY
    worker._bridge = _Bridge()  # type: ignore[assignment]
    async def older_commands() -> None:
        for method in (
            worker.get_subagent_policy(),
            worker.get_pending_parent_inputs(),
            worker.get_pending_approvals(),
        ):
            try:
                await method
            except GraphFeatureUnavailable:
                pass
            else:
                raise AssertionError("older ONE must return feature_unavailable")

    asyncio.run(older_commands())
